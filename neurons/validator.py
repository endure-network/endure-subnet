"""Endure validator entrypoint for schema-routed risk assessment.

Alpha Risk (``risk.v1.subnet_alpha``) is the served vertical. Forge lending
remains a dormant reference vertical
selectable with ``--endure.active_schema``. The validator serves the
commit/reveal axon, drives the selected round service every tick (open → embargo
→ resolve → score → close), and replaces the score vector with blended miner
EMAs whenever scoring happens.
"""

import asyncio
import contextlib
import copy
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import (
    TYPE_CHECKING,
    ClassVar,
    Final,
    Literal,
    Protocol,
    Tuple,
    runtime_checkable,
)

import bittensor as bt

if TYPE_CHECKING:
    import uvicorn
from alembic import command as alembic_command
from alembic.config import Config as AlembicConfig
from fastapi import Request

from endure.api.app import ArchiveCheck, PublicationIdentity, RuntimeHealth
from endure.assessment.registry import default_registry
from endure.assessment.schemas.forge_lending import FORGE_LENDING_SCHEMA_ID
from endure.assessment.schemas.subnet_alpha_risk import (
    HORIZON_5D_SECONDS,
    HORIZON_30D_SECONDS,
    RISK_HORIZONS,
    RISK_SCHEMA_ID,
)
from endure.assessment.subnet_alpha_universe import StaticAlphaRiskUniverseProvider
from endure.base.axon import authenticated_hotkey
from endure.base.rate_gate import (
    ChainRpcRestartRequired,
    ChainRpcStalled,
    RateLimited,
)
from endure.base.shutdown import (
    STARTUP_SHUTDOWN_GRACE_SECONDS,
    WATCHDOG_TEARDOWN_GRACE_SECONDS,
    NeuronLifecycle,
    install_shutdown_handlers,
    join_thread_or_raise,
    run_entrypoint,
    schedule_forced_exit_after_grace,
    terminate_process,
)
from endure.base.validator import (
    WEIGHT_EMISSION_FINALITY_MARGIN_BLOCKS,
    WEIGHT_EMISSION_PERIOD_BLOCKS,
    BaseValidatorNeuron,
    WeightEmissionAttempt,
    normalize_commitment_hash,
)
from endure.live.alpha_market_data import (
    LIVE_MARKET_DATA_ARCHIVE_PROBE_TIMEOUT_SECONDS,
    LIVE_TIE_SEED_TIMEOUT_SECONDS,
    ArchiveReadinessUnverified,
    BittensorSubnetInfoFetcher,
    LiveAlphaPriceProvider,
    LiveAlphaPriceProviderConfig,
    read_chain_genesis,
    validate_mainnet_archive,
)
from endure.protocol.admission import miner_admission
from endure.protocol.consensus_policy import OwnerVoteNetwork, reads_live_mainnet
from endure.protocol.handlers import SubmissionHandlers
from endure.protocol.risk_runtime import (
    RECORDED_FIXTURE_WINDOW_START_BLOCK,
    build_risk_devnet_runtime,
    compression_enabled,
)
from endure.protocol.schedulers import scheduler_for_schema
from endure.protocol.synapses import SubmitCommit, SubmitReveal
from endure.protocol.validator_service import ValidatorRoundService
from endure.protocol.version_contract import CURRENT_VERSION_KEY
from endure.protocol.vertical import AssessmentRoundProgram, VerticalRuntime
from endure.runtime.identity import runtime_identity
from endure.runtime.resolve import resolve_runtime_provider
from endure.runtime.treasury_config import (
    TreasurySnapshotError,
    read_treasury_record,
)
from endure.runtime.treasury_emission import (
    TreasuryAllocationReport,
    TreasuryBlockReason,
    TreasuryEmissionBlocked,
    TreasuryEmissionPlan,
    TreasuryVoteInputs,
    allocate_treasury_vote,
    recheck_treasury_vote,
)
from endure.runtime.treasury_release import (
    TreasuryDeployment,
    treasury_deployment_enabled,
)
from endure.scoring.assessment_orchestrator import (
    ResolutionBudget,
    TieSeedReads,
    TieSeedUnavailable,
)
from endure.scoring.duplicates import OrderedPools, pool_sizes_of
from endure.scoring.eligibility import DeregistrationTracker, scoring_set
from endure.scoring.emission_policy import (
    CHAIN_SNAPSHOT_METAGRAPH_INDICES,
    FULL_BURN_BPS,
    OWNER_STATE_METAGRAPH_INDICES,
    ChainSnapshot,
    EmissionBlocked,
    EmissionBlockReason,
    EmissionPlan,
    OwnerCommitment,
    OwnerState,
    OwnerVoteRecipient,
    plan_emission,
    recheck_owner_state,
    recheck_owner_vote,
    select_emission_mode,
)
from endure.scoring.market_data import (
    AlphaMarketDataUnavailable,
    recorded_mainnet_fixture_provider,
)
from endure.scoring.policy import DEFAULT_PAYOUT_HALF_LIFE_ROUNDS
from endure.scoring.risk.orchestrator import RiskScoringOrchestrator
from endure.scoring.weights import Payout
from endure.storage.repository import (
    CR4_REVEAL_SCAN_BATCH_BLOCKS,
    OPEN_WEIGHT_EMISSION_CONFIRMATION_STATES,
    Storage,
    WeightCommitEvidence,
    WeightEmissionChainSnapshot,
    WeightEmissionConfirmationHealth,
    WeightEmissionRow,
    WeightRevealEvidence,
    ensure_sqlite_parent_dir,
)
from endure.utils.config import (
    DevOnlyConfigError,
    active_runtime_schema_id,
    apply_consensus_settings,
    chain_class,
    devnet_owner_vote_enabled,
    devnet_treasury_enabled,
    owner_vote_network,
    require_compression_runtime_allowed,
    require_devnet_owner_vote_allowed,
    require_explicit_netuid,
    require_mainnet_validator_policy,
    require_serving_stage_allowed,
    resolve_chain_identity,
    uses_mainnet_consensus_policy,
)
from endure.utils.log_shipping import configure_log_shipping
from endure.utils.logging import safe_endpoint_label, safe_error

_RECORDED_FIXTURE_NETUIDS: Final = (8, 44)
ZERO = Decimal("0")
# Owner-state failures that no retry fixes on its own degrade /health at once;
# snapshot/identity glitches only after they persist for a couple of epochs.
# Blocked emission lets weights age toward activity_cutoff (5000 blocks on SN30).
_IMMEDIATE_EMISSION_BLOCKS: Final = frozenset(
    {"owner_hotkey_mismatch", "owner_unregistered", "owner_vote_chain_mismatch"}
)
_TRANSIENT_EMISSION_BLOCK_EPOCHS: Final = 2
# An owner read that fails with a read error is retried in place at once: the
# emission path runs at ESSENTIAL priority, so only the wire-level message
# limiter spaces the attempts. The vote waits for the next epoch only after the
# last attempt.
_OWNER_READ_ATTEMPTS: Final = 3
# /health reuses the durable confirmation summary this long, so public polling
# cannot turn into one database query per request; emission events drop it.
_CONFIRMATION_SUMMARY_TTL_SECONDS: Final = 5.0
# The archive check reads this known active mainnet Alpha subnet. A validator
# that started with its archive unverified re-runs the check this often, inside
# a tick; a re-check outlasts its deadline by the requests in flight.
_ARCHIVE_PROBE_NETUID: Final = 30
_ARCHIVE_RECHECK_SECONDS: Final = 3600.0
_ARCHIVE_RECHECK_MAX_SECONDS: Final = (
    LIVE_MARKET_DATA_ARCHIVE_PROBE_TIMEOUT_SECONDS + 60.0
)


def _check_archive(
    endpoint: str, *, fetcher: BittensorSubnetInfoFetcher | None = None
) -> ArchiveCheck:
    """Run the archive check; only a definitive failure raises."""
    try:
        validate_mainnet_archive(
            endpoint, netuid=_ARCHIVE_PROBE_NETUID, fetcher=fetcher
        )
    except ArchiveReadinessUnverified as error:
        bt.logging.warning(f"{safe_error(error)}; continuing unverified")
        return "unverified"
    return "passed"


def _read_owner_fact[T](read: Callable[[], T], *, what: str) -> T:
    """Retry a transient owner read in place; RPC gate control flow propagates."""
    attempt = 1
    while True:
        try:
            return read()
        except (
            RateLimited,
            ChainRpcStalled,
            ChainRpcRestartRequired,
            TreasurySnapshotError,
        ):
            raise
        except Exception as error:  # noqa: BLE001 — RPC error types vary by backend
            if attempt >= _OWNER_READ_ATTEMPTS:
                raise
            bt.logging.warning(
                f"{what} unreadable (attempt {attempt} of {_OWNER_READ_ATTEMPTS}), "
                f"retrying: {safe_error(error)}"
            )
            attempt += 1


def _treasury_config_unavailable(error: Exception) -> TreasuryEmissionBlocked:
    return TreasuryEmissionBlocked(
        "treasury_config_unavailable",
        f"treasury configuration unreadable: {safe_error(error)}",
    )


def _cr4_reveal_scan_batch_budget(epoch_length: int) -> int:
    normal_catchup = (
        epoch_length + 1 + CR4_REVEAL_SCAN_BATCH_BLOCKS - 1
    ) // CR4_REVEAL_SCAN_BATCH_BLOCKS
    return normal_catchup + 1


@runtime_checkable
class _ScalarBlock(Protocol):
    def item(self) -> object: ...


def _cached_block_number(value: object) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if not isinstance(value, _ScalarBlock):
        return None
    try:
        scalar = value.item()
    except (TypeError, ValueError):
        return None
    return scalar if isinstance(scalar, int) and not isinstance(scalar, bool) else None


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _run_migrations(database_url: str) -> None:
    repo_root = Path(__file__).resolve().parents[1]
    config = AlembicConfig(str(repo_root / "alembic.ini"))
    config.set_main_option(
        "script_location", str(repo_root / "endure/storage/migrations")
    )
    config.set_main_option("sqlalchemy.url", database_url)
    ensure_sqlite_parent_dir(database_url)
    alembic_command.upgrade(config, "head")


def _require_hotkey(config: bt.Config) -> None:
    hotkey = bt.Wallet(config=config).hotkey.ss58_address
    if not hotkey:
        raise RuntimeError("the configured validator hotkey has no address")


@dataclass(frozen=True, slots=True)
class _ConfirmationSummaryCache:
    read_at: float
    block: int | None
    generation: int
    summary: WeightEmissionConfirmationHealth


class Validator(BaseValidatorNeuron):
    """Schema-routed validator round loop."""

    # Emission health bookkeeping is shared by the run loop and the API thread.
    _emission_state_lock: ClassVar[threading.RLock] = threading.RLock()

    def __init__(self, config: bt.Config | None = None) -> None:
        resolved_config = copy.deepcopy(config or type(self).build_config())
        # Endpoint names cannot identify an operator's own Finney node behind
        # loopback or a tunnel; genesis does, before any policy gate runs.
        resolve_chain_identity(resolved_config, read_genesis=read_chain_genesis)
        require_serving_stage_allowed(resolved_config)
        require_explicit_netuid(resolved_config)
        apply_consensus_settings(resolved_config)
        require_mainnet_validator_policy(resolved_config)
        if compression_enabled(resolved_config):
            # Refuse offline before the network-bound archive probe below.
            require_compression_runtime_allowed(resolved_config)
        if devnet_owner_vote_enabled(resolved_config):
            # Genesis may have shown a loopback endpoint to be a live chain.
            require_devnet_owner_vote_allowed(resolved_config)
        if (
            active_runtime_schema_id(resolved_config) == RISK_SCHEMA_ID
            and int(resolved_config.neuron.num_concurrent_forwards) != 1
        ):
            raise RuntimeError(
                "risk.v1.subnet_alpha requires "
                "--neuron.num_concurrent_forwards 1; concurrent forwards "
                "bypass round-tick storage serialization"
            )
        if int(resolved_config.endure.health_tick_max_age_seconds) <= int(
            resolved_config.endure.tick_seconds
        ):
            raise RuntimeError(
                "endure.health_tick_max_age_seconds must be greater than "
                "endure.tick_seconds"
            )
        if int(resolved_config.endure.health_startup_grace_seconds) <= int(
            resolved_config.endure.tick_seconds
        ):
            raise RuntimeError(
                "endure.health_startup_grace_seconds must be greater than "
                "endure.tick_seconds"
            )
        if int(resolved_config.endure.health_tick_max_duration_seconds) <= int(
            resolved_config.endure.health_tick_max_age_seconds
        ):
            raise RuntimeError(
                "endure.health_tick_max_duration_seconds must be greater than "
                "endure.health_tick_max_age_seconds"
            )
        if int(resolved_config.endure.resolution_budget_seconds) >= int(
            resolved_config.endure.health_tick_max_duration_seconds
        ):
            raise RuntimeError(
                "endure.resolution_budget_seconds must be less than "
                "endure.health_tick_max_duration_seconds; a budget at or above "
                "the watchdog window cannot prevent stale-tick restarts"
            )
        # A live tick that scores, and every live vote, may also read two pool
        # tie seeds, each under its own deadline, after an archive re-check.
        if _uses_live_mainnet_data(resolved_config) and int(
            resolved_config.endure.resolution_budget_seconds
        ) + 2 * LIVE_TIE_SEED_TIMEOUT_SECONDS + _ARCHIVE_RECHECK_MAX_SECONDS >= int(
            resolved_config.endure.health_tick_max_duration_seconds
        ):
            raise RuntimeError(
                "endure.health_tick_max_duration_seconds must exceed "
                "endure.resolution_budget_seconds plus two "
                f"{LIVE_TIE_SEED_TIMEOUT_SECONDS:.0f}-second tie seed reads and "
                f"a {_ARCHIVE_RECHECK_MAX_SECONDS:.0f}-second archive re-check; "
                "a live tick waiting on a slow archive would otherwise outlive "
                "the watchdog window"
            )
        # Local inputs fail offline, before the network-bound archive probe:
        # the SQLite URL/path (and schema), then the mainnet hotkey file.
        _run_migrations(resolved_config.endure.database_url)
        if uses_mainnet_consensus_policy(resolved_config):
            _require_hotkey(resolved_config)
        archive_check: ArchiveCheck | None = None
        if _uses_live_mainnet_data(resolved_config):
            # Scoring and pool tie seeds read this archive on testnet too, so
            # every validator that reads one must read mainnet. Only a
            # definitive failure refuses startup; throttling starts unverified.
            archive_check = _check_archive(
                str(resolved_config.endure.market_data_endpoint)
            )
        super().__init__(
            config=resolved_config,
            runtime_provider=resolve_runtime_provider(resolved_config),
        )
        self._schema_id = active_runtime_schema_id(self.config)
        self._storage = Storage.from_url(self.config.endure.database_url)
        # Before the API thread starts: afterwards only the run loop updates it.
        self._load_startup_fence()
        self._weight_emission_startup_fence_block: int | None = None
        self._owner_vote_recipient: OwnerVoteRecipient | None = None
        self._treasury_plan: TreasuryEmissionPlan | None = None
        self._emission_allocation: TreasuryAllocationReport | None = None
        self._emission_block: EmissionBlockReason | TreasuryBlockReason | None = None
        self._emission_block_since_block: int | None = None
        self._emission_block_seen_block: int | None = None
        self._emission_block_underlying: (
            EmissionBlockReason | TreasuryBlockReason | None
        ) = None
        self._emission_mode = (
            "disabled" if self.config.neuron.disable_set_weights else "abstain"
        )
        self._emission_reason = "initializing"
        self._emission_expected_since: float | None = None
        self._emission_deadline: float | None = None
        self._emission_next_eligible_block: int | None = None
        self._emission_chain_due_block: int | None = None
        self._emission_blocked_reason: str | None = None
        self._emission_burn_bps: int | None = None
        self._handlers = SubmissionHandlers(
            storage=self._storage,
            schema_id=self._schema_id,
            now_fn=_utc_now,
            max_commits_per_round=int(self.config.endure.max_commits_per_round),
            max_reveals_per_round=int(self.config.endure.max_reveals_per_round),
        )
        self._blended_snapshot: dict[str, Decimal] = {}
        self._payout: Payout | None = None
        self._pools: OrderedPools = ()
        self._vertical_runtime: VerticalRuntime
        self._archive_fetcher: BittensorSubnetInfoFetcher | None = None
        self._service = self._build_service()
        self._seed_deregistration_tracker()
        self._tick_failures = 0
        self._last_tick_ok: str | None = None
        self._last_tick_monotonic: float | None = None
        self._last_tick_error: str | None = None
        # Anchors the watchdog's generous window while a long tick/sync is in
        # flight; None when the loop is between operations. See _tick_stale.
        self._long_op_started_monotonic: float | None = None
        self._started_monotonic = time.monotonic()
        self._current_tick_budget = ResolutionBudget.unlimited()
        self._process_started_at = _utc_now().isoformat()
        self._archive_check = archive_check
        self._archive_recheck_at: float | None = (
            time.monotonic() + _ARCHIVE_RECHECK_SECONDS
            if archive_check == "unverified"
            else None
        )
        self._api_server: uvicorn.Server | None = None
        self._api_thread: threading.Thread | None = None
        self._attach_handlers()
        self._start_api()
        self._load_durable_scores()

    def _load_durable_scores(self) -> None:
        """Rebuild scores from durable EMAs once ``/live`` answers.

        A live runtime reads pool tie seeds from its archive here, so the load
        runs as a long operation and a slow archive cannot hold off ``/live``.
        A seed the archive cannot give yet leaves the validator abstaining
        until a later vote reads it; any other failure still stops startup.
        """
        self._begin_long_op()
        try:
            self._reconstruct_scores()
        except TieSeedUnavailable as error:
            self._block_emission(
                EmissionBlocked(
                    "score_state_unavailable",
                    f"durable score state unavailable: {safe_error(error)}",
                ),
                self._chain_block_hint(),
            )
        finally:
            self._end_long_op()
        self._durable_scores_loaded = True

    def runtime_health(self) -> RuntimeHealth:
        """Stuck-loop observability, merged into /health. Tick fields are the
        validator's; universe-fetch fields come from the round service (a
        failed open is swallowed there but must still surface as degraded).

        The API thread and the run loop both touch emission bookkeeping; one
        lock gives every response a consistent emission snapshot. Durable
        reads happen before the lock is taken, so a stalled database delays
        only this response, never the run loop's emission checks.
        """
        current_block = _cached_block_number(vars(self.metagraph).get("block"))
        confirmation = self._confirmation_summary(current_block)
        startup_fence = self._startup_fence()
        with self._emission_state():
            return self._runtime_health_snapshot(
                confirmation, current_block, startup_fence
            )

    def _confirmation_summary(
        self, current_block: int | None
    ) -> WeightEmissionConfirmationHealth | None:
        """Durable confirmation counters, cached briefly to bound /health load."""
        storage = getattr(self, "_storage", None)
        if storage is None:
            return None
        now = time.monotonic()
        cached: _ConfirmationSummaryCache | None = getattr(
            self, "_confirmation_summary_cache", None
        )
        # A cached read is served only if no emission event has happened since
        # it began: the generation it started under travels with it, so an
        # invalidation is honoured however it interleaves with the store.
        if (
            cached is not None
            and cached.generation == getattr(self, "_confirmation_generation", 0)
            and cached.block == current_block
            and 0 <= now - cached.read_at < _CONFIRMATION_SUMMARY_TTL_SECONDS
        ):
            return cached.summary
        generation = getattr(self, "_confirmation_generation", 0)
        summary = storage.weight_emission_confirmation_health(
            schema_id=self._schema_id, current_block=current_block
        )
        self._confirmation_summary_cache = _ConfirmationSummaryCache(
            read_at=now, block=current_block, generation=generation, summary=summary
        )
        return summary

    def _load_startup_fence(self) -> None:
        """Read the key's startup fence once, before any other thread runs.

        The fence is immutable once written, and only the run loop writes it
        (in ``_weight_emission_ready``, which updates this cached value).
        """
        storage = getattr(self, "_storage", None)
        self._startup_fence_block: int | None = (
            None
            if storage is None
            else storage.weight_emission_startup_fence(
                schema_id=self._schema_id, protocol_version_key=CURRENT_VERSION_KEY
            )
        )
        self._startup_fence_loaded = storage is not None

    def _startup_fence(self) -> int | None:
        """The cached startup fence; a read that finds no fence is never cached.

        A read racing the run loop's first write can see no fence yet;
        caching that would overwrite the recorded fence and re-fence emission.
        """
        if getattr(self, "_startup_fence_loaded", False):
            return self._startup_fence_block
        storage = getattr(self, "_storage", None)
        if storage is None:
            return None
        fence = storage.weight_emission_startup_fence(
            schema_id=self._schema_id, protocol_version_key=CURRENT_VERSION_KEY
        )
        if fence is not None:
            self._startup_fence_block = fence
            self._startup_fence_loaded = True
        return fence

    def _open_confirmation(self) -> bool:
        """In-memory single-flight state; the database is read at first use and
        again at every reconciliation, and events update it in between."""
        known: bool | None = getattr(self, "_open_confirmation_known", None)
        if known is None:
            known = self._reload_open_confirmation()
        return known

    def _reload_open_confirmation(self) -> bool:
        storage = getattr(self, "_storage", None)
        is_open = storage is not None and storage.has_open_weight_emission_confirmation(
            schema_id=self._schema_id
        )
        self._note_confirmation_state(is_open)
        return is_open

    def _note_confirmation_state(self, is_open: bool) -> None:
        self._open_confirmation_known = is_open
        self._invalidate_confirmation_summary()

    def _invalidate_confirmation_summary(self) -> None:
        self._confirmation_generation = getattr(self, "_confirmation_generation", 0) + 1
        self._confirmation_summary_cache = None

    def _runtime_health_snapshot(
        self,
        confirmation: WeightEmissionConfirmationHealth | None,
        current_block: int | None,
        startup_fence: int | None,
    ) -> RuntimeHealth:
        gate = self.rpc_gate.snapshot()
        latest_unconfirmed = (
            None
            if confirmation is None
            else confirmation.latest_unconfirmed_submission_block
        )
        latest_confirmed = (
            None
            if confirmation is None
            else confirmation.latest_confirmed_submission_block
        )
        unresolved_unconfirmed = latest_unconfirmed is not None and (
            latest_confirmed is None or latest_unconfirmed > latest_confirmed
        )
        deadline_overdue = (
            confirmation is not None
            and current_block is not None
            and confirmation.oldest_open_deadline_block is not None
            and current_block > confirmation.oldest_open_deadline_block
        )
        fallback_overdue = (
            confirmation is not None
            and confirmation.oldest_open_deadline_block is None
            and confirmation.oldest_open_age_blocks is not None
            and confirmation.oldest_open_age_blocks
            > WEIGHT_EMISSION_PERIOD_BLOCKS + WEIGHT_EMISSION_FINALITY_MARGIN_BLOCKS
        )
        unknown_block_open = (
            confirmation is not None
            and confirmation.open_submissions > 0
            and current_block is None
            and time.monotonic() - self._started_monotonic
            > int(self.config.endure.health_startup_grace_seconds)
        )
        if getattr(self, "_durable_scores_loaded", False):
            # While startup loads scores, the zero vector describes no mode.
            self._refresh_emission_health(
                current_block,
                open_confirmation=(
                    confirmation is not None and confirmation.open_submissions > 0
                ),
                startup_fence=startup_fence,
            )
        submission_overdue = (
            self._emission_deadline is not None
            and time.monotonic() > self._emission_deadline
        )
        weight_emission_degraded = (
            gate.degraded
            or gate.abandoned_generations > 0
            or self._consecutive_set_weights_failures > 0
            or unresolved_unconfirmed
            or deadline_overdue
            or fallback_overdue
            or unknown_block_open
            or submission_overdue
            or self._emission_block_degraded()
        )
        long_op_started = getattr(self, "_long_op_started_monotonic", None)
        health: RuntimeHealth = {
            "process_started_at": self._process_started_at,
            "process_uptime_seconds": int(time.monotonic() - self._started_monotonic),
            "validator_loop_alive": self._validator_loop_alive(),
            "tick_stale": self._tick_stale(),
            "seconds_since_last_tick": self._seconds_since_last_tick(),
            "long_op_in_flight": long_op_started is not None,
            "seconds_since_long_op_start": (
                None if long_op_started is None else time.monotonic() - long_op_started
            ),
            "consecutive_tick_failures": self._tick_failures,
            "last_tick_ok": self._last_tick_ok,
            "last_tick_error": self._last_tick_error,
            "consecutive_universe_failures": self._service.consecutive_universe_failures,
            "last_universe_error": self._service.last_universe_error,
            "consecutive_resolution_failures": (
                self._service.consecutive_resolution_failures
            ),
            "last_resolution_error": self._service.last_resolution_error,
            "archive_check": getattr(self, "_archive_check", None),
            "consecutive_empty_scored_rounds": (
                self._service.consecutive_empty_scored_rounds
            ),
            "last_empty_scored_round": self._service.last_empty_scored_round,
            "assessment_due_seconds": (
                {
                    HORIZON_5D_SECONDS: int(
                        self.config.endure.devnet_horizon_5d_seconds
                    ),
                    HORIZON_30D_SECONDS: int(
                        self.config.endure.devnet_horizon_30d_seconds
                    ),
                }
                if compression_enabled(self.config)
                else {}
            ),
            "overdue_grace_seconds": int(
                self.config.endure.health_tick_max_duration_seconds
            ),
            "last_set_weights_ok": self._last_set_weights_ok,
            "consecutive_set_weights_failures": self._consecutive_set_weights_failures,
            "weight_emission_degraded": weight_emission_degraded,
            "emission_mode": self._emission_mode,
            "emission_reason": self._emission_reason,
            "emission_blocked_reason": (
                getattr(self, "_emission_blocked_reason", None)
                or getattr(self, "_emission_block", None)
            ),
            "emission_expected": self._emission_expected_since is not None,
            "emission_burn_bps": getattr(self, "_emission_burn_bps", None),
            "emission_next_eligible_block": self._emission_next_eligible_block,
            "emission_expected_seconds": (
                None
                if self._emission_expected_since is None
                else max(0.0, time.monotonic() - self._emission_expected_since)
            ),
            "emission_deadline_in_seconds": (
                None
                if self._emission_deadline is None
                else self._emission_deadline - time.monotonic()
            ),
            "emission_submission_overdue": submission_overdue,
            "emission_confirmation_deadline_block": (
                None
                if confirmation is None
                else confirmation.oldest_open_deadline_block
            ),
            "last_confirmed_weights_at": (
                None if confirmation is None else confirmation.last_confirmed_at
            ),
            "open_weight_submissions": (
                0 if confirmation is None else confirmation.open_submissions
            ),
            "oldest_open_weight_submission_age_blocks": (
                None if confirmation is None else confirmation.oldest_open_age_blocks
            ),
            "latest_unconfirmed_weight_submission_block": (
                None
                if confirmation is None
                else confirmation.latest_unconfirmed_submission_block
            ),
            "failed_weight_submissions_total": (
                0 if confirmation is None else confirmation.failed_submissions_total
            ),
            "rpc_gate": {
                "adaptive_rate": gate.adaptive_rate,
                "degraded": gate.degraded,
                "rate_limited_total": gate.rate_limited_total,
                "deferred_total": gate.deferred_total,
                "abandoned_generations": gate.abandoned_generations,
            },
        }
        allocation = getattr(self, "_emission_allocation", None)
        if allocation is not None:
            health["emission_allocation"] = allocation
        return health

    def _validator_loop_alive(self) -> bool:
        thread = getattr(self, "thread", None)
        return thread is not None and bool(thread.is_alive())

    def _seconds_since_last_tick(self) -> float | None:
        if self._last_tick_monotonic is None:
            return None
        return time.monotonic() - self._last_tick_monotonic

    def _new_tick_budget(self) -> ResolutionBudget:
        self._current_tick_budget = ResolutionBudget.starting_now(
            int(self.config.endure.resolution_budget_seconds)
        )
        return self._current_tick_budget

    def _tick_budget_exhausted(self) -> bool:
        return self._current_tick_budget.exhausted()

    def _mark_tick_progress(self) -> None:
        """Refresh tick liveness from bounded in-tick work, so a long catch-up
        tick survives the watchdog while a wedged thread still trips it."""
        self._last_tick_monotonic = time.monotonic()

    def _begin_long_op(self) -> None:
        # Keep the earliest anchor if a long operation is already in flight, so
        # the generous window measures the whole run, not the latest bracket.
        # getattr tolerates the base constructor's first sync(), which runs
        # before Validator.__init__ finishes declaring its state fields.
        if getattr(self, "_long_op_started_monotonic", None) is None:
            self._long_op_started_monotonic = time.monotonic()

    def _end_long_op(self) -> None:
        # Heartbeat before clearing the marker: a watchdog read between the
        # two writes must see a fresh tick, not the pre-long-op age with the
        # generous-window marker already gone.
        self._mark_tick_progress()
        self._long_op_started_monotonic = None

    def sync(self):
        # Every chain RPC inside sync() is deadline-bounded by the rpc gate, so
        # bracketing it with liveness marks is honest: a wedged gate operation
        # still raises within its deadline instead of marking forever, while a
        # slow-but-bounded sync no longer stacks its silence onto the tail of a
        # long forward pass.
        self._mark_tick_progress()
        self._begin_long_op()
        try:
            super().sync()
        finally:
            self._end_long_op()
            self._mark_tick_progress()

    def _tick_stale(self) -> bool:
        now = time.monotonic()
        long_op_started = getattr(self, "_long_op_started_monotonic", None)
        if long_op_started is not None:
            return now - long_op_started > int(
                self.config.endure.health_tick_max_duration_seconds
            )
        if self._last_tick_monotonic is None:
            return now - self._started_monotonic > int(
                self.config.endure.health_startup_grace_seconds
            )
        return now - self._last_tick_monotonic > int(
            self.config.endure.health_tick_max_age_seconds
        )

    def watchdog_exit_reason(self) -> str | None:
        if getattr(self, "_archive_check", None) == "failed":
            return "archive check failed"
        if not self._validator_loop_alive():
            return "validator loop thread exited"
        if self._tick_stale():
            return "validator tick stale"
        return None

    def _archive_recheck_due(self) -> bool:
        due_at: float | None = getattr(self, "_archive_recheck_at", None)
        return due_at is not None and time.monotonic() >= due_at

    def _recheck_archive(self) -> None:
        """Re-run the archive check of a validator that started unverified.

        A definitive failure, a wrong chain or missing history, stops the
        validator through the watchdog, as at startup: scoring must never
        resolve or void a target from that archive.
        """
        try:
            # The scoring fetcher, so a check shares its cooldown and its bound
            # on hung requests.
            self._archive_check = _check_archive(
                str(self.config.endure.market_data_endpoint),
                fetcher=getattr(self, "_archive_fetcher", None),
            )
        except AlphaMarketDataUnavailable as error:
            bt.logging.error(f"archive check failed: {safe_error(error)}")
            self._archive_check = "failed"
        if self._archive_check == "unverified":
            self._archive_recheck_at = time.monotonic() + _ARCHIVE_RECHECK_SECONDS
        else:
            self._archive_recheck_at = None

    def _start_api(self) -> None:
        port = int(self.config.endure.api_port)
        if port <= 0:
            return
        import threading

        import uvicorn

        from endure.api.app import build_app

        app = build_app(
            storage=self._storage,
            schema_id=self._schema_id,
            publisher=self._vertical_runtime.publisher,
            active_coordinates=self._vertical_runtime.active_coordinates,
            runtime_health=self.runtime_health,
            payout=lambda: getattr(self, "_payout", None),
            publication_identity=PublicationIdentity(
                signer=lambda payload: self.wallet.hotkey.sign(data=payload),
                hotkey=str(self.wallet.hotkey.ss58_address),
            ),
        )
        server = uvicorn.Server(
            uvicorn.Config(
                app,
                host=str(self.config.endure.api_host),
                port=port,
                log_level="warning",
            )
        )
        self._api_server = server
        self._api_thread = threading.Thread(target=server.run, daemon=True)
        self._api_thread.start()
        bt.logging.info(
            f"read API serving on "
            f"{safe_endpoint_label(f'{self.config.endure.api_host}:{port}')}"
        )

    def stop_run_thread(self) -> None:
        """Signal the read-API server to exit alongside the round loop, so a
        shutdown doesn't leave the uvicorn thread bound to the port."""
        self.should_exit = True
        self._shutdown_event.set()
        if self._api_server is not None:
            self._api_server.should_exit = True
        failures: list[Exception] = []
        try:
            super().stop_run_thread()
        except Exception as error:  # noqa: BLE001 - every worker still gets joined.
            failures.append(error)
        api_thread = self._api_thread
        if api_thread is not None:
            try:
                join_thread_or_raise(api_thread, name="validator read API")
            except RuntimeError as error:
                failures.append(error)
            else:
                self._api_thread = None
                self._api_server = None
        if failures:
            raise RuntimeError("validator shutdown incomplete") from failures[0]

    def close_transport_resources(self) -> None:
        failures: list[Exception] = []
        try:
            self._storage.close()
        except Exception as error:  # noqa: BLE001 - close every resource.
            failures.append(error)
        try:
            super().close_transport_resources()
        except Exception as error:  # noqa: BLE001 - preserve every cleanup failure.
            failures.append(error)
        if failures:
            raise RuntimeError("validator resource cleanup incomplete") from failures[0]

    def _build_service(self) -> ValidatorRoundService:
        if self._schema_id == RISK_SCHEMA_ID:
            runtime = _build_risk_vertical_runtime(self)
        elif self._schema_id == FORGE_LENDING_SCHEMA_ID:
            runtime = _build_forge_vertical_runtime(self)
        else:
            raise RuntimeError(
                f"no vertical runtime builder registered for schema {self._schema_id!r}"
            )
        self._vertical_runtime = runtime
        round_program = runtime.round_program
        entry = default_registry().get(self._schema_id)
        if runtime.publisher == "risk" and compression_enabled(self.config):
            universe_provider = StaticAlphaRiskUniverseProvider(
                netuids=_RECORDED_FIXTURE_NETUIDS,
                max_targets=len(_RECORDED_FIXTURE_NETUIDS),
            )
        else:
            universe_provider = entry.universe_provider
            if universe_provider is None:
                raise RuntimeError(
                    f"schema {self._schema_id!r} registry entry is missing "
                    "universe_provider"
                )
        return ValidatorRoundService(
            storage=self._storage,
            scheduler=runtime.scheduler,
            universe_provider=universe_provider,
            schema_id=self._schema_id,
            horizons=round_program.horizons,
            now_fn=_utc_now,
            max_universe_targets=entry.max_universe_targets,
            round_program=round_program,
            budget_factory=self._new_tick_budget,
        )

    def _blacklist(self, synapse: bt.Synapse) -> Tuple[bool, str]:
        dendrite = synapse.dendrite
        # Cross the SDK boundary through str so Decimal comparisons do not
        # inherit binary-float artifacts at the floor.
        return miner_admission(
            None if dendrite is None else dendrite.hotkey,
            registered_hotkeys=self.metagraph.hotkeys,
            stake_weight=lambda uid: Decimal(str(self.metagraph.S[uid])),
            min_stake=self.config.endure.min_miner_stake,
        )

    def _observed_emission_mode(self) -> str:
        """Read local policy facts only; never consult RPC from the health route."""
        if self.config.neuron.disable_set_weights:
            return "disabled"
        mode = select_emission_mode(
            getattr(self, "scores", ()),
            owner_vote_network=owner_vote_network(self.config),
        )
        if mode != "abstain" and getattr(self, "_emission_block", None) is not None:
            return "abstain"
        return mode

    @contextlib.contextmanager
    def _emission_state(self) -> Iterator[None]:
        """Hold the emission-state lock; log transitions only after release.

        A stalled log sink must never hold off /health, so messages recorded
        under the lock are emitted once the outermost holder releases it.
        """
        self._emission_state_lock.acquire()
        self._emission_lock_depth = getattr(self, "_emission_lock_depth", 0) + 1
        backlog: list[str] = []
        try:
            yield
        finally:
            self._emission_lock_depth -= 1
            if self._emission_lock_depth == 0:
                backlog = getattr(self, "_emission_log_backlog", [])
                self._emission_log_backlog = []
            self._emission_state_lock.release()
        for message in backlog:
            bt.logging.info(message)

    def _set_emission_observation(self, mode: str, reason: str) -> None:
        with self._emission_state():
            if (mode, reason) != (
                getattr(self, "_emission_mode", None),
                getattr(self, "_emission_reason", None),
            ):
                backlog: list[str] = getattr(self, "_emission_log_backlog", [])
                backlog.append(f"weight emission mode={mode} reason={reason}")
                self._emission_log_backlog = backlog
            if mode != getattr(self, "_emission_mode", None):
                self._emission_allocation = None
            self._emission_mode = mode
            self._emission_reason = reason

    def _defer_emission(self, reason: str) -> None:
        with self._emission_state():
            self._emission_expected_since = None
            self._emission_deadline = None
            mode = self._observed_emission_mode()
            if mode == "disabled" or (
                mode == "abstain" and getattr(self, "_emission_block", None) is None
            ):
                self._emission_blocked_reason = None
            if mode in ("disabled", "abstain"):
                # No vote is planned, so no burn rate applies.
                self._emission_burn_bps = None
                self._emission_allocation = None
            self._set_emission_observation(mode, reason)

    def _emission_block_degraded(self) -> bool:
        """Blocked emission lets weights age toward activity_cutoff; page early."""
        block = getattr(self, "_emission_block", None)
        if block is None or self.config.neuron.disable_set_weights:
            return False
        underlying = getattr(self, "_emission_block_underlying", None)
        # A score-read failure can interrupt an immediate-severity fault; the
        # parked fault still pages at once.
        if (
            block in _IMMEDIATE_EMISSION_BLOCKS
            or underlying in _IMMEDIATE_EMISSION_BLOCKS
        ):
            return True
        # Transient reasons page only once the condition has been re-observed
        # for two epochs; a stale first observation alone never pages.
        since = getattr(self, "_emission_block_since_block", None)
        seen = getattr(self, "_emission_block_seen_block", None)
        return (
            since is not None
            and seen is not None
            and seen - since
            >= _TRANSIENT_EMISSION_BLOCK_EPOCHS * int(self.config.neuron.epoch_length)
        )

    def _note_head_block(self, block: int | None) -> None:
        """Remember the newest live head an emission decision was taken at."""
        if block is None:
            return
        with self._emission_state():
            known = getattr(self, "_emission_head_block", None)
            if known is None or block > known:
                self._emission_head_block = block

    def _refresh_emission_health(
        self,
        current_block: int | None,
        *,
        open_confirmation: bool,
        startup_fence: int | None,
    ) -> None:
        """Update in-memory emission health; callers read durable state first."""
        with self._emission_state():
            # The cached metagraph block can trail the live head the plan's
            # chain due block came from by up to an epoch; judging a due
            # attempt against it would report chain_rate_limit and reset the
            # overdue clock.
            head = getattr(self, "_emission_head_block", None)
            if head is not None and (current_block is None or head > current_block):
                current_block = head
            mode = self._observed_emission_mode()
            if mode != getattr(self, "_emission_mode", None):
                self._emission_blocked_reason = None
                self._emission_expected_since = None
                self._emission_deadline = None
                # The owner vote burns everything; a new scored mode's rate is
                # unknown until its next plan reads the commitment.
                self._emission_burn_bps = (
                    FULL_BURN_BPS if mode == "owner_vote" else None
                )
            self._emission_next_eligible_block = None
            reason = self._emission_wait_reason(
                mode, current_block, open_confirmation, startup_fence
            )
            if reason is not None:
                self._defer_emission(reason)
                return
            now = time.monotonic()
            if getattr(self, "_emission_expected_since", None) is None:
                self._emission_expected_since = now
                self._emission_deadline = max(
                    now + int(self.config.endure.health_tick_max_duration_seconds),
                    self._started_monotonic
                    + int(self.config.endure.health_startup_grace_seconds),
                )
            reason = getattr(self, "_emission_blocked_reason", None) or (
                "ready" if self.rpc_gate.ready() else "rpc_deferred"
            )
            if (
                reason == "ready"
                and self._emission_deadline is not None
                and now > self._emission_deadline
            ):
                reason = "submission_overdue"
            self._set_emission_observation(mode, reason)

    def _emission_wait_reason(  # noqa: PLR0911 — explicit, ordered eligibility gates.
        self,
        mode: str,
        block: int | None,
        open_confirmation: bool,
        fence: int | None,
    ) -> str | None:
        if mode == "disabled":
            return "disabled"
        if mode == "abstain":
            return getattr(self, "_emission_block", None) or "no_positive_scores"
        if open_confirmation:
            return "confirmation_pending"
        if block is None:
            return "chain_state_unavailable"
        if str(self.config.runtime.mode) != "mock":
            if fence is None or block <= fence:
                self._emission_next_eligible_block = (
                    None if fence is None else fence + 1
                )
                return "startup_fence"
        hotkeys = self.metagraph.hotkeys
        if not 0 <= int(self.uid) < len(hotkeys) or hotkeys[int(self.uid)] != str(
            self.wallet.hotkey.ss58_address
        ):
            return "validator_identity_invalid"
        uid = int(self.uid)
        permits = self.metagraph.validator_permit
        if uid < 0 or uid >= len(permits):
            return "chain_state_unavailable"
        permit = bool(permits[uid])
        if getattr(self, "_emission_snapshot_block", -1) >= block:
            permit = self._emission_snapshot_permit
        if not permit:
            return "no_validator_permit"
        chain_due = getattr(self, "_emission_chain_due_block", None)
        if chain_due is not None and block < chain_due:
            self._emission_next_eligible_block = chain_due
            return "chain_rate_limit"
        last_attempt = getattr(self, "_last_weights_attempt", None)
        if last_attempt is None:
            return "epoch_pacing"
        due = last_attempt + int(self.config.neuron.epoch_length) + 1
        # Once due, an unsuccessful attempt is not progress. Do not perpetually
        # renew its deadline simply because the scheduler paces another retry.
        if block < due and getattr(self, "_emission_expected_since", None) is None:
            self._emission_next_eligible_block = due
            return "epoch_pacing"
        return None

    def should_set_weights(self) -> bool:
        # The base constructor's first sync runs before durable scores exist;
        # planning or reporting a mode then would describe zero scores.
        if not getattr(self, "_durable_scores_loaded", False):
            return False
        due = super().should_set_weights()
        if due:
            # The base just paced this attempt on the live head (TTL-cached).
            self._note_head_block(self._safe_block())
        # Every loop pass runs this: it reads only in-memory state, so it makes
        # no database query and never waits behind a /health response.
        self._refresh_emission_health(
            _cached_block_number(vars(self.metagraph).get("block")),
            open_confirmation=self._open_confirmation(),
            startup_fence=self._startup_fence(),
        )
        return due

    def set_weights(self) -> None:
        """Emit earned weights less the owner's burn, or the owner vote when idle.

        The score vector is rebuilt from durable EMAs first, so a restart, a
        failed tick or a metagraph resync never reads as zero scores. The
        owner allocation never enters scores or EMAs.
        """
        if self.config.neuron.disable_set_weights:
            self._defer_emission("disabled")
            return
        if not self._refresh_scores_from_durable_state():
            return
        network = owner_vote_network(self.config)
        mode = select_emission_mode(self.scores, owner_vote_network=network)
        if mode == "abstain":
            self._clear_emission_block()
            self._defer_emission("no_positive_scores")
            return
        self._set_emission_observation(
            self._observed_emission_mode(),
            getattr(self, "_emission_reason", "initializing"),
        )
        storage = getattr(self, "_storage", None)
        if not self._weight_emission_ready(storage):
            return
        plan = self._plan_emission(mode, network)
        if plan is None:
            return
        with self._emission_state():
            self._emission_blocked_reason = None
        self._owner_vote_recipient = plan.recipient
        self._treasury_plan = plan if isinstance(plan, TreasuryEmissionPlan) else None
        try:
            self._emit_weight_candidate(plan.weights, groups=plan.groups)
        except (EmissionBlocked, TreasuryEmissionBlocked) as blocked:
            # The prepared-vector recheck refused before sending; the emitter
            # already counted the failed attempt. Returning lets sync() advance
            # the attempt block, so the retry waits for the next epoch.
            bt.logging.warning(f"weight emission refused: {blocked.reason}: {blocked}")
            with self._emission_state():
                self._emission_allocation = None
                self._emission_blocked_reason = blocked.reason
                self._set_emission_observation(
                    self._observed_emission_mode(), blocked.reason
                )
        finally:
            self._owner_vote_recipient = None
            self._treasury_plan = None

    def _refresh_scores_from_durable_state(self) -> bool:
        try:
            self._reconstruct_scores()
        except Exception as error:  # noqa: BLE001 — never emit from stale state
            # A zeroed or stale vector must not read as owner_vote or scored;
            # abstain visibly and escalate like any other persistent block.
            self._block_emission(
                EmissionBlocked(
                    "score_state_unavailable",
                    f"durable score state unavailable: {safe_error(error)}",
                ),
                self._chain_block_hint(),
            )
            return False
        if getattr(self, "_emission_block", None) == "score_state_unavailable":
            with self._emission_state():
                underlying = getattr(self, "_emission_block_underlying", None)
                if underlying is None:
                    self._clear_emission_block()
                else:
                    # Only the score-read component resolved; the interrupted
                    # fault's streak (and its escalation clock) continues.
                    self._emission_block = underlying
                    self._emission_blocked_reason = underlying
                    self._emission_block_underlying = None
        return True

    def _chain_block_hint(self) -> int | None:
        block = self._safe_block()
        if block is None:
            block = _cached_block_number(vars(self.metagraph).get("block"))
        return block

    def _block_emission(
        self, blocked: EmissionBlocked | TreasuryEmissionBlocked, block: int | None
    ) -> None:
        bt.logging.warning(f"weight emission abstains: {blocked.reason}: {blocked}")
        with self._emission_state():
            # One clock per continuous blocked streak, whatever the reason: a
            # reason flapping between snapshot faults must still page. Severity
            # is timed across observations, so a condition that clears before
            # the next attempt is never re-observed and never pages.
            if getattr(self, "_emission_block_since_block", None) is None:
                self._emission_block_since_block = block
            current = getattr(self, "_emission_block", None)
            if blocked.reason == "score_state_unavailable" and current not in {
                None,
                "score_state_unavailable",
            }:
                # Remember the fault the score-read failure interrupted.
                self._emission_block_underlying = current
            self._emission_block_seen_block = block
            self._emission_block = blocked.reason
            self._emission_blocked_reason = blocked.reason
            self._defer_emission(blocked.reason)

    def _clear_emission_block(self) -> None:
        """End the blocked streak: the condition resolved at an attempt/resync."""
        with self._emission_state():
            self._emission_block = None
            self._emission_block_since_block = None
            self._emission_block_seen_block = None
            self._emission_block_underlying = None

    def _weight_emission_ready(self, storage: Storage | None) -> bool:
        """Keep startup fencing and durable single-flight common to both modes."""
        if str(self.config.runtime.mode) != "mock":
            startup_fence = (
                self._startup_fence()
                if storage is not None
                else getattr(self, "_weight_emission_startup_fence_block", 0)
            )
            if startup_fence is None:
                current_block = self._safe_block()
                if current_block is None:
                    self._defer_emission("chain_state_unavailable")
                    return False
                netuid = int(self.config.netuid)
                startup_fence = (
                    self.gated_subtensor.cr4_reveal_deadline_at(
                        netuid=netuid,
                        block=current_block,
                        finality_margin_blocks=WEIGHT_EMISSION_FINALITY_MARGIN_BLOCKS,
                    )
                    if self.gated_subtensor.commit_reveal_enabled(netuid=netuid)
                    else current_block
                    + WEIGHT_EMISSION_PERIOD_BLOCKS
                    + WEIGHT_EMISSION_FINALITY_MARGIN_BLOCKS
                )
                self._weight_emission_startup_fence_block = startup_fence
                if storage is not None:
                    storage.record_weight_emission_startup_fence(
                        schema_id=self._schema_id,
                        protocol_version_key=CURRENT_VERSION_KEY,
                        fence_block=startup_fence,
                    )
                    self._startup_fence_block = startup_fence
                    self._startup_fence_loaded = True
                self._defer_emission("startup_fence")
                return False
            if startup_fence > 0:
                current_block = self._safe_block()
                if current_block is None or current_block <= startup_fence:
                    self._defer_emission("startup_fence")
                    return False
        # Single flight is decided on durable state right before a write.
        if storage is not None and self._reload_open_confirmation():
            self._defer_emission("confirmation_pending")
            return False
        return True

    def _plan_emission(
        self,
        mode: Literal["scored", "owner_vote"],
        network: OwnerVoteNetwork | None,
        *,
        finalized_head: tuple[int, str] | None = None,
    ) -> EmissionPlan | None:
        """Plan identity, permit, strict rate limit and recipient in one snapshot.

        A treasury read that finds finality past the planning head plans again
        at a refreshed head, passing the ``finalized_head`` it read.
        """
        refresh = finalized_head is not None
        netuid = int(self.config.netuid)
        block = int(self.subtensor.get_current_block())
        self._note_head_block(block)
        info = self.subtensor.get_metagraph_info(
            netuid=netuid,
            selected_indices=list(CHAIN_SNAPSHOT_METAGRAPH_INDICES),
            block=block,
        )
        snapshot = (
            None
            if info is None
            else ChainSnapshot(
                block=info.block,
                hotkeys=info.hotkeys,
                owner_hotkey=info.owner_hotkey,
                owner_coldkey=info.owner_coldkey,
                coldkeys=info.coldkeys,
                validator_permit=info.validator_permit,
                last_update=info.last_update,
                weights_rate_limit=info.weights_rate_limit,
            )
        )
        chain_identity = self.gated_subtensor.get_block_hash(0)

        def plan(commitment: OwnerCommitment | None) -> EmissionPlan:
            return plan_emission(
                mode=mode,
                network=network,
                snapshot=snapshot,
                block=block,
                chain_identity=chain_identity,
                netuid=netuid,
                validator_uid=int(self.uid),
                validator_hotkey=str(self.wallet.hotkey.ss58_address),
                local_hotkeys=self.metagraph.hotkeys,
                scores=self.scores,
                owner_commitment=commitment,
                pools=getattr(self, "_pools", ()),
            )

        try:
            if finalized_head is not None and finalized_head[0] > block:
                raise TreasurySnapshotError(
                    "finalized height remains ahead of the refreshed planning head"
                )
            plan_result = plan(None)
            # A due scored vote reads the owner's burn rate at the snapshot
            # block only after owner, permit and rate limit allow the attempt.
            if plan_result.commitment_owner is not None:
                plan_result = plan(
                    self._read_owner_commitment(
                        netuid, plan_result.commitment_owner, block
                    )
                )
            if (
                snapshot is not None
                and plan_result.due
                and treasury_deployment_enabled(
                    TreasuryDeployment(
                        chain=chain_class(self.config),
                        genesis=chain_identity,
                        netuid=netuid,
                        owner_vote_network=network,
                        serving_stage=str(self.config.endure.serving_stage),
                        local_rehearsal=devnet_treasury_enabled(self.config),
                        owner_hotkey=snapshot.owner_hotkey,
                    )
                )
            ):
                vote = TreasuryVoteInputs(
                    snapshot,
                    self.metagraph.hotkeys,
                    self.scores,
                    int(self.uid),
                    self._blended_snapshot,
                )
                record = None
                owner = plan_result.recipient
                if (
                    owner is not None
                    and mode == "scored"
                    and any(score > 0 for score in vote.eligible_scores(owner))
                ):
                    try:
                        finalized_head = finalized_head or self._read_treasury_fact(
                            self.gated_subtensor.finalized_head
                        )
                        if finalized_head[0] > block:
                            return self._plan_emission(
                                mode, network, finalized_head=finalized_head
                            )
                        record = self._read_treasury_fact(
                            lambda: read_treasury_record(
                                self.subtensor, netuid, finalized_head
                            )
                        )
                    except (
                        RateLimited,
                        ChainRpcStalled,
                        ChainRpcRestartRequired,
                    ) as signal:
                        # sync() still backs off or recovers the transport; until
                        # a treasury read succeeds, health must not keep the
                        # previous allocation. A refresh's signals, from its block
                        # and metagraph reads too, propagate to the attempt that
                        # asked for it, which records them once.
                        if not refresh:
                            self._block_emission(
                                _treasury_config_unavailable(signal), block
                            )
                        raise
                plan_result = allocate_treasury_vote(plan_result, vote, record)
        except TreasurySnapshotError as error:
            self._block_emission(
                TreasuryEmissionBlocked("treasury_snapshot_inconsistent", str(error)),
                block,
            )
            return None
        except (EmissionBlocked, TreasuryEmissionBlocked) as blocked:
            self._block_emission(blocked, block)
            return None
        with self._emission_state():
            self._clear_emission_block()
            self._emission_chain_due_block = plan_result.next_eligible_block
            self._emission_snapshot_permit = plan_result.permit
            self._emission_snapshot_block = block
            # A not-yet-due scored plan stops before reading the rate; keep the
            # last known one instead of reporting it as unknown.
            if plan_result.burn_bps is not None or network is None:
                self._emission_burn_bps = plan_result.burn_bps
        if not plan_result.due:
            self._defer_emission(
                "no_validator_permit" if not plan_result.permit else "chain_rate_limit"
            )
            return None
        return plan_result

    def _read_treasury_fact[T](self, read: Callable[[], T]) -> T:
        try:
            return _read_owner_fact(read, what="finalized treasury configuration")
        except (
            TreasurySnapshotError,
            RateLimited,
            ChainRpcStalled,
            ChainRpcRestartRequired,
        ):
            raise
        except Exception as error:  # noqa: BLE001 — SDK transport errors have several types
            raise _treasury_config_unavailable(error) from error

    def _read_owner_commitment(
        self, netuid: int, hotkey: str, block: int
    ) -> OwnerCommitment:
        """Read the owner's burn-rate commitment at the snapshot block.

        A read that still fails after its in-place retries blocks the attempt
        with its own reason until next epoch; RPC gate control flow propagates.
        """
        try:
            record = _read_owner_fact(
                lambda: self.subtensor.get_commitment_metadata(
                    netuid, hotkey, block=block
                ),
                what="owner commitment",
            )
        except (RateLimited, ChainRpcStalled, ChainRpcRestartRequired):
            raise
        except Exception as error:  # noqa: BLE001 — RPC error types vary by backend
            raise EmissionBlocked(
                "owner_commitment_unavailable",
                f"owner commitment unreadable: {safe_error(error)}",
            ) from error
        return OwnerCommitment(hotkey=hotkey, block=block, record=record)

    def _owner_state_at(self, block: int | None) -> OwnerState | None:
        """Re-read the subnet owner facts at the submission block.

        The recheck needs the chain as of this block, so a cached snapshot
        cannot stand in; a transient error is retried at the same block.
        """
        if block is None:
            return None
        try:
            info = _read_owner_fact(
                lambda: self.subtensor.get_metagraph_info(
                    netuid=int(self.config.netuid),
                    selected_indices=list(OWNER_STATE_METAGRAPH_INDICES),
                    block=block,
                ),
                what="owner state",
            )
        except (RateLimited, ChainRpcStalled, ChainRpcRestartRequired):
            raise
        except Exception as error:  # noqa: BLE001 — RPC error types vary by backend
            bt.logging.warning(f"owner state unreadable: {safe_error(error)}")
            return None
        if info is None:
            return None
        return OwnerState(
            block=info.block,
            owner_hotkey=info.owner_hotkey,
            owner_coldkey=info.owner_coldkey,
            hotkeys=info.hotkeys,
            coldkeys=info.coldkeys,
        )

    def _emission_blended_snapshot(self) -> dict[str, Decimal]:
        cached: dict[str, Decimal] = getattr(self, "_blended_snapshot", {})
        if cached:
            return cached
        service = getattr(self, "_service", None)
        if service is None:
            return {}
        try:
            return service.blended_snapshot()
        except Exception:  # noqa: BLE001 — missing provenance must not block the audit write
            return {}

    def _emission_rows(self, attempt: WeightEmissionAttempt) -> list[WeightEmissionRow]:
        storage = getattr(self, "_storage", None)
        if storage is None:
            return []
        recipient: OwnerVoteRecipient | None = getattr(
            self, "_owner_vote_recipient", None
        )
        # The owner's allocation is never earned: its row has no score
        # provenance, while miners sharing a burned vote keep theirs.
        blended = (
            {}
            if recipient is not None and recipient.burn_bps == FULL_BURN_BPS
            else self._emission_blended_snapshot()
        )
        owner_uid = None if recipient is None else recipient.uid
        plan = getattr(self, "_treasury_plan", None)
        treasury_uid = None if plan is None or plan.route is None else plan.route.uid
        u16_by_uid = dict(zip(attempt.uint_uids, attempt.uint_weights, strict=True))
        rows: list[WeightEmissionRow] = []
        for uid, processed in zip(
            attempt.processed_uids, attempt.processed_weights, strict=True
        ):
            hotkey = attempt.hotkeys[uid] if uid < len(attempt.hotkeys) else ""
            score = None if uid in (owner_uid, treasury_uid) else blended.get(hotkey)
            precap = (
                attempt.raw_weights[uid]
                if score is not None and uid < len(attempt.raw_weights)
                else None
            )
            u16 = u16_by_uid.get(uid)
            rows.append(
                WeightEmissionRow(
                    miner_hotkey=hotkey,
                    uid=uid,
                    blended_score=score,
                    weight_norm_precap=precap,
                    weight_processed=processed,
                    weight_u16=u16,
                    emitted=False,
                )
            )
        return rows

    def _on_weights_prepared(self, attempt: WeightEmissionAttempt) -> int | None:
        allocation: TreasuryAllocationReport | None = None
        recipient: OwnerVoteRecipient | None = getattr(
            self, "_owner_vote_recipient", None
        )
        if recipient is not None:
            # Pre-submission recheck against the exact metagraph, chain
            # identity and constraints that produced this prepared vector,
            # then against the owner facts re-read at the submission block.
            try:
                recheck_owner_vote(
                    recipient,
                    chain_identity=attempt.chain_identity or "",
                    netuid=attempt.netuid if attempt.netuid is not None else -1,
                    hotkeys=attempt.hotkeys,
                    uint_uids=attempt.uint_uids,
                    uint_weights=attempt.uint_weights,
                    min_allowed_weights=attempt.min_allowed_weights,
                    max_weight_limit=attempt.max_weight_limit,
                )
                owner_state = self._owner_state_at(attempt.submission_block)
                recheck_owner_state(
                    recipient,
                    owner_state,
                    block=attempt.submission_block,
                    prepared_hotkeys=attempt.hotkeys,
                    uint_uids=attempt.uint_uids,
                )
                plan = getattr(self, "_treasury_plan", None)
                if plan is not None:
                    allocation = recheck_treasury_vote(
                        plan,
                        owner_state,
                        tuple(
                            zip(attempt.uint_uids, attempt.uint_weights, strict=True)
                        ),
                        validator_uid=int(self.uid),
                    )
            except TreasurySnapshotError as error:
                self._record_refused_weight_attempt(attempt)
                raise TreasuryEmissionBlocked(
                    "treasury_snapshot_inconsistent", str(error)
                ) from error
            except EmissionBlocked:
                self._record_refused_weight_attempt(attempt)
                raise
        with self._emission_state():
            self._set_emission_observation(self._observed_emission_mode(), "prepared")
            self._emission_allocation = allocation
        storage = getattr(self, "_storage", None)
        if storage is None:
            return None
        batch_id = self._record_emission_batch(
            storage,
            attempt,
            status="error",
            confirmation_state="prepared",
            confirmation_deadline_block=attempt.confirmation_deadline_block,
        )
        self._note_confirmation_state(True)
        return batch_id

    def _record_refused_weight_attempt(self, attempt: WeightEmissionAttempt) -> None:
        """Leave a durable failed record of a vector the recheck refused to send.

        The refusal must survive a restart in the emission history and in
        ``failed_weight_submissions_total``; no submission exists, so no
        confirmation deadline does either.
        """
        storage = getattr(self, "_storage", None)
        if storage is None:
            return
        try:
            self._record_emission_batch(
                storage,
                attempt,
                status="failed",
                confirmation_state="failed",
                confirmation_deadline_block=None,
            )
        except Exception as error:  # noqa: BLE001 — the refusal itself must still surface
            bt.logging.error(
                "could not record the refused weight attempt: "
                f"{type(error).__name__}: {safe_error(error)}"
            )

    def _record_emission_batch(
        self,
        storage: Storage,
        attempt: WeightEmissionAttempt,
        *,
        status: str,
        confirmation_state: str | None,
        confirmation_deadline_block: int | None,
    ) -> int:
        return storage.record_weight_emission(
            schema_id=self._schema_id,
            round_id=None,
            emitted_at_iso=_utc_now().isoformat(),
            block=attempt.block,
            min_allowed_weights=attempt.min_allowed_weights,
            max_weight_limit=attempt.max_weight_limit,
            metagraph_size=len(attempt.hotkeys),
            status=status,
            rows=self._emission_rows(attempt),
            submission_block=attempt.submission_block,
            confirmation_state=confirmation_state,
            baseline_last_update_block=attempt.baseline_last_update_block,
            period_blocks=attempt.period_blocks,
            chain_identity=attempt.chain_identity,
            netuid=attempt.netuid,
            validator_uid=attempt.validator_uid,
            validator_hotkey=attempt.validator_hotkey,
            submission_mode=attempt.submission_mode,
            intent_hash=attempt.intent_hash,
            protocol_version_key=attempt.protocol_version_key,
            commitment_hash=attempt.commitment_hash,
            reveal_round=attempt.reveal_round,
            confirmation_deadline_block=confirmation_deadline_block,
            cr4_reveal_deadline_block=attempt.cr4_reveal_deadline_block,
        )

    def _on_weights_emitted(
        self, attempt: WeightEmissionAttempt, batch_id: int | None = None
    ) -> None:
        if attempt.status == "submitted":
            self._defer_emission("confirmation_pending")
        else:
            with self._emission_state():
                self._emission_allocation = None
                reason = (
                    getattr(self, "_emission_blocked_reason", None)
                    or "submission_failed"
                )
                self._emission_blocked_reason = reason
                self._set_emission_observation(self._observed_emission_mode(), reason)
        storage = getattr(self, "_storage", None)
        if storage is None:
            return
        if batch_id is not None:
            confirmation_state = attempt.confirmation_state
            if confirmation_state is None:
                raise RuntimeError("prepared emission completion has no state")
            storage.transition_weight_emission_attempt(
                batch_id=batch_id,
                status=attempt.status,
                confirmation_state=confirmation_state,
                submission_mode=attempt.submission_mode or "direct",
                commitment_hash=attempt.commitment_hash,
                reveal_round=attempt.reveal_round,
                confirmation_deadline_block=attempt.confirmation_deadline_block,
                cr4_reveal_deadline_block=attempt.cr4_reveal_deadline_block,
            )
            self._note_confirmation_state(
                confirmation_state in OPEN_WEIGHT_EMISSION_CONFIRMATION_STATES
            )
            return
        confirmation_state = attempt.confirmation_state
        if confirmation_state is None and attempt.status != "submitted":
            confirmation_state = "failed"
        self._record_emission_batch(
            storage,
            attempt,
            status=attempt.status,
            confirmation_state=confirmation_state,
            confirmation_deadline_block=attempt.confirmation_deadline_block,
        )
        if confirmation_state is None:
            self._reload_open_confirmation()
        else:
            self._note_confirmation_state(
                confirmation_state in OPEN_WEIGHT_EMISSION_CONFIRMATION_STATES
            )

    def _on_metagraph_synced(self) -> None:
        if getattr(self, "_durable_scores_loaded", False):
            # Resync alignment has just zeroed UIDs whose hotkey changed. Rebuild
            # from durable EMAs before any confirmation RPC, so /health never
            # reads the zeroed vector as owner_vote and a miner that
            # re-registered at a new UID keeps its earned weight.
            self._refresh_scores_from_durable_state()
        try:
            self._resolve_weight_confirmations()
        finally:
            # Reconciliation can confirm, expire or fail batches: the next
            # check re-reads open confirmations from the database.
            self._open_confirmation_known = None
            self._invalidate_confirmation_summary()

    def _resolve_weight_confirmations(self) -> None:
        """Resolve every restart-surviving submitted weight batch from chain state."""
        storage = getattr(self, "_storage", None)
        if storage is None:
            return
        finalized_block = self.gated_subtensor.finalized_block()
        finalized_hotkeys = self.gated_subtensor.hotkeys_at(
            netuid=int(self.config.netuid), block=finalized_block
        )
        hotkey_by_uid = dict(finalized_hotkeys)
        last_updates = self.gated_subtensor.last_updates_at(
            netuid=int(self.config.netuid), block=finalized_block
        )
        if not 0 <= self.uid < len(last_updates):
            bt.logging.error(f"validator uid {self.uid} is outside finalized state")
            return
        finalized_validator_hotkey = hotkey_by_uid.get(self.uid)
        if finalized_validator_hotkey != self.wallet.hotkey.ss58_address:
            bt.logging.error("finalized validator uid does not match the wallet hotkey")
            return
        all_weights = self.gated_subtensor.weights_at(
            netuid=int(self.config.netuid), block=finalized_block
        )
        validator_weights = next(
            (weights for uid, weights in all_weights if uid == self.uid), ()
        )
        commitments = tuple(
            WeightCommitEvidence(
                validator_hotkey=hotkey,
                commit_block=commit_block,
                commitment_hash=normalize_commitment_hash(commitment),
                reveal_round=reveal_round,
            )
            for hotkey, commit_block, commitment, reveal_round in (
                self.gated_subtensor.timelocked_weight_commits_at(
                    netuid=int(self.config.netuid), block=finalized_block
                )
            )
        )
        chain_identity = self.gated_subtensor.get_block_hash(0)
        confirmed = 0
        scanned_blocks = 0
        last_scanned_block: int | None = None
        scan_budget = _cr4_reveal_scan_batch_budget(
            int(self.config.neuron.epoch_length)
        )
        for _batch_number in range(scan_budget):
            scan_window = storage.cr4_reveal_scan_window(
                schema_id=self._schema_id, finalized_block=finalized_block
            )
            reveal_blocks = (
                self.gated_subtensor.timelocked_weight_reveals_between(
                    netuid=int(self.config.netuid),
                    validator_hotkey=str(finalized_validator_hotkey),
                    start_block=scan_window.start_block,
                    end_block=scan_window.end_block,
                )
                if scan_window is not None
                else ()
            )
            snapshot = WeightEmissionChainSnapshot(
                chain_identity=chain_identity,
                netuid=int(self.config.netuid),
                validator_uid=int(self.uid),
                validator_hotkey=str(finalized_validator_hotkey),
                block=finalized_block,
                last_update_block=last_updates[self.uid],
                weights=validator_weights,
                commitments=commitments,
                reveals=tuple(
                    WeightRevealEvidence(
                        validator_hotkey=str(finalized_validator_hotkey),
                        netuid=int(self.config.netuid),
                        reveal_block=block,
                    )
                    for block in reveal_blocks
                ),
                hotkeys=finalized_hotkeys,
                reveal_scan_complete=scan_window is None or scan_window.complete,
            )
            resolution = storage.resolve_weight_emission_confirmations(
                schema_id=self._schema_id,
                snapshot=snapshot,
                finality_margin_blocks=WEIGHT_EMISSION_FINALITY_MARGIN_BLOCKS,
                confirmed_at_iso=_utc_now().isoformat(),
            )
            confirmed += resolution.confirmed
            if scan_window is None:
                break
            storage.advance_cr4_reveal_scan_cursor(
                batch_id=scan_window.batch_id,
                scanned_through=scan_window.end_block,
            )
            scanned_blocks += scan_window.end_block - scan_window.start_block + 1
            last_scanned_block = scan_window.end_block
            if resolution.confirmed or resolution.unconfirmed:
                break
        if scanned_blocks and last_scanned_block is not None:
            bt.logging.info(
                f"CR4 reveal scan advanced {scanned_blocks} finalized block(s) "
                f"through block {last_scanned_block}"
            )
        if confirmed == 0:
            return
        self._consecutive_set_weights_failures = 0
        self._last_set_weights_ok = _utc_now().isoformat()
        with self._emission_state():
            self._emission_blocked_reason = None
            self._defer_emission("confirmed")
        bt.logging.info(
            f"confirmed {confirmed} weight emission batch(es) "
            f"at finalized block {finalized_block}"
        )

    def _attach_handlers(self) -> None:
        axon = getattr(self, "axon", None)
        if axon is None:
            bt.logging.warning("axon off — submission handlers not attached")
            return

        async def submit_commit(
            synapse: SubmitCommit, request: Request
        ) -> SubmitCommit:
            hotkey = authenticated_hotkey(request, synapse)
            return await self._handlers.handle_commit(synapse, miner_hotkey=hotkey)

        async def submit_commit_blacklist(
            synapse: SubmitCommit,
        ) -> Tuple[bool, str]:
            return self._blacklist(synapse)

        async def submit_reveal(
            synapse: SubmitReveal, request: Request
        ) -> SubmitReveal:
            hotkey = authenticated_hotkey(request, synapse)
            return await self._handlers.handle_reveal(synapse, miner_hotkey=hotkey)

        async def submit_reveal_blacklist(
            synapse: SubmitReveal,
        ) -> Tuple[bool, str]:
            return self._blacklist(synapse)

        axon.attach(
            forward_fn=submit_commit, blacklist_fn=submit_commit_blacklist
        ).attach(forward_fn=submit_reveal, blacklist_fn=submit_reveal_blacklist)
        # Registration publishes the axon; start its server only for live
        # runtimes. Mock mode attaches handlers without opening a socket.
        if str(self.config.runtime.mode) == "mock":
            bt.logging.info("mock runtime — handlers attached, server not started")
        else:
            axon.start()
            bt.logging.info("commit/reveal handlers attached; axon started")

    def _apply_weights(self, weights: dict[str, Decimal]) -> None:
        self.scores = [weights.get(hotkey, ZERO) for hotkey in self.metagraph.hotkeys]
        runtime: VerticalRuntime | None = getattr(self, "_vertical_runtime", None)
        pools = None if runtime is None else runtime.pools
        # The vote rounds each pool as one entry, so it needs the same pools.
        self._pools = () if pools is None else pools()
        self._payout = Payout(
            weights=dict(weights), pool_sizes=pool_sizes_of(self._pools)
        )
        bt.logging.info(
            f"scores refreshed from blended EMAs ({len(weights)} miners scored)"
        )

    def _reconstruct_scores(self) -> None:
        weights = self._vertical_runtime.round_program.weights()
        self._blended_snapshot = self._vertical_runtime.round_program.blended_scores()
        self._apply_weights(weights)

    def resync_metagraph(self):
        """Advance the deregistration tracker once per metagraph refresh."""
        super().resync_metagraph()
        self._deregistration_tracker().advance(self.metagraph.hotkeys)

    def _deregistration_tracker(self) -> DeregistrationTracker:
        # The base constructor's first sync can resync before __init__ seeds.
        tracker: DeregistrationTracker | None = getattr(self, "_dereg_tracker", None)
        if tracker is None:
            tracker = DeregistrationTracker()
            self._dereg_tracker = tracker
        return tracker

    def _seed_deregistration_tracker(self) -> None:
        persisted = {
            state.miner_hotkey
            for state in self._storage.assessment_ema_states(self._schema_id)
        }
        self._deregistration_tracker().seed(self.metagraph.hotkeys, persisted)

    def _prune_archived_deregistrations(self) -> None:
        tracker = self._deregistration_tracker()
        if not tracker.confirmed():
            return
        storage = getattr(self, "_storage", None)
        if storage is None:
            return
        tracker.forget_settled(
            active_hotkeys={
                state.miner_hotkey
                for state in storage.assessment_ema_states(self._schema_id)
            },
            has_unfinished_submission=lambda hotkey: (
                storage.has_unfinished_assessment_submission(self._schema_id, hotkey)
            ),
        )

    async def forward(self) -> None:
        """One round-service tick; updates scores when new resolutions land."""
        self._begin_long_op()
        try:
            if self._archive_recheck_due():
                await asyncio.to_thread(self._recheck_archive)
            if getattr(self, "_archive_check", None) == "failed":
                # The watchdog is stopping the validator; nothing may resolve
                # or void a target from this archive until then.
                return
            selected = scoring_set(
                self.metagraph.hotkeys, self._deregistration_tracker()
            )
            weights = await asyncio.to_thread(
                self._service.tick,
                expected_miners=list(selected.expected_miners),
                archive_hotkeys=list(selected.archive_hotkeys),
            )
            if weights is not None:
                self._blended_snapshot = self._service.blended_snapshot()
                self._apply_weights(weights)
            self._prune_archived_deregistrations()
            self._tick_failures = 0
            self._last_tick_ok = _utc_now().isoformat()
        except Exception as error:  # noqa: BLE001 — keep the loop alive
            self._tick_failures += 1
            # /health exposes only the error type; the local log carries the
            # message with endpoint URLs redacted via safe_error.
            self._last_tick_error = type(error).__name__
            bt.logging.error(
                f"validator tick failed ({self._tick_failures} consecutive): "
                f"{safe_error(error)}"
            )
        finally:
            self._end_long_op()
            # Heartbeat means the loop completed an attempt, not that external
            # work succeeded. Failure counters degrade /health separately;
            # only an unresponsive loop should trigger a forced restart.
            self._last_tick_monotonic = time.monotonic()
            # Throttle every tick — success and failure alike — to the configured
            # cadence. tick() is wall-clock gated, so spinning faster resolves no
            # rounds sooner and just burns CPU/disk (each step re-saves state).
            await asyncio.to_thread(
                self._shutdown_event.wait,
                int(self.config.endure.tick_seconds),
            )


def _uses_live_mainnet_data(config: bt.Config) -> bool:
    return reads_live_mainnet(
        chain_class(config), compressed=compression_enabled(config)
    )


def _recorded_fixture_block(_reveal_close: datetime) -> int:
    return RECORDED_FIXTURE_WINDOW_START_BLOCK


def _build_risk_vertical_runtime(validator: Validator) -> VerticalRuntime:
    from endure.assessment.schemas.subnet_alpha_risk import RiskSubmissionBundle

    if compression_enabled(validator.config):
        require_compression_runtime_allowed(validator.config)
        risk_runtime = build_risk_devnet_runtime(validator.config, now=_utc_now())
        scheduler = risk_runtime.scheduler
        price_provider = risk_runtime.price_provider
        due_seconds = risk_runtime.due_seconds_by_horizon
        reveal_close_block = _recorded_fixture_block
        window_end_block = None
        tie_seed_reads: TieSeedReads | None = None
    else:
        scheduler = scheduler_for_schema(RISK_SCHEMA_ID)
        if not _uses_live_mainnet_data(validator.config):
            price_provider = recorded_mainnet_fixture_provider()
            reveal_close_block = _recorded_fixture_block
            window_end_block = None
            tie_seed_reads = None
        else:
            endpoint = str(validator.config.endure.market_data_endpoint)
            validator._archive_fetcher = BittensorSubnetInfoFetcher(endpoint)
            live_provider = LiveAlphaPriceProvider(
                config=LiveAlphaPriceProviderConfig(endpoint=endpoint),
                fetcher=validator._archive_fetcher,
                progress_fn=validator._mark_tick_progress,
                deadline_exceeded_fn=validator._tick_budget_exhausted,
            )

            def live_reveal_close_block(reveal_close: datetime) -> int:
                return live_provider.block_for_reveal_close(
                    reveal_close, now=_utc_now()
                )

            def live_window_end_block(window_end: datetime) -> int:
                return live_provider.last_finalized_block_at_or_before(
                    window_end, now=_utc_now()
                )

            reveal_close_block = live_reveal_close_block
            window_end_block = live_window_end_block
            # Pool ties are ordered by a mainnet block no one knows before the
            # round's reveals close.
            tie_seed_reads = live_provider.tie_seed_reads
            price_provider = live_provider
        due_seconds = {}
    orchestrator = RiskScoringOrchestrator(
        storage=validator._storage,
        price_provider=price_provider,
        half_life_rounds=DEFAULT_PAYOUT_HALF_LIFE_ROUNDS,
        reveal_close_block=reveal_close_block,
        window_end_block=window_end_block,
        registered_hotkeys=lambda: list(validator.metagraph.hotkeys),
        tie_seed_reads=tie_seed_reads,
        **(
            {"active_netuids": _RECORDED_FIXTURE_NETUIDS}
            if compression_enabled(validator.config)
            else {}
        ),
    )
    return VerticalRuntime(
        round_program=AssessmentRoundProgram(
            storage=validator._storage,
            schema_id=RISK_SCHEMA_ID,
            bundle_model=RiskSubmissionBundle,
            orchestrator=orchestrator,
            horizons=RISK_HORIZONS,
            due_seconds_by_horizon=due_seconds,
        ),
        publisher="risk",
        scheduler=scheduler,
        active_coordinates=orchestrator.active_coordinates,
        pools=orchestrator.pools,
    )


def _build_forge_vertical_runtime(validator: Validator) -> VerticalRuntime:
    from endure.assessment.schemas.forge_lending import (
        LENDING_HORIZON_SECONDS,
        LendingSubmissionBundle,
    )
    from endure.scoring.lending.orchestrator import LendingScoringOrchestrator

    scheduler = scheduler_for_schema(FORGE_LENDING_SCHEMA_ID)
    orchestrator = LendingScoringOrchestrator(
        storage=validator._storage,
        price_provider=recorded_mainnet_fixture_provider(),
        half_life_rounds=DEFAULT_PAYOUT_HALF_LIFE_ROUNDS,
        registered_hotkeys=lambda: list(validator.metagraph.hotkeys),
    )
    return VerticalRuntime(
        round_program=AssessmentRoundProgram(
            storage=validator._storage,
            schema_id=FORGE_LENDING_SCHEMA_ID,
            bundle_model=LendingSubmissionBundle,
            orchestrator=orchestrator,
            horizons=(LENDING_HORIZON_SECONDS,),
            due_seconds_by_horizon={},
        ),
        publisher="assessment",
        scheduler=scheduler,
        pools=orchestrator.pools,
    )


# Module-level seams: main() passes them at call time, so a test can patch
# them for this neuron alone.
_WATCHDOG_TEARDOWN_GRACE_SECONDS = WATCHDOG_TEARDOWN_GRACE_SECONDS
_STARTUP_SHUTDOWN_GRACE_SECONDS = STARTUP_SHUTDOWN_GRACE_SECONDS
_schedule_forced_exit_after_grace = schedule_forced_exit_after_grace


def _watchdog_exit_reason(validator: Validator) -> str | None:
    return validator.watchdog_exit_reason()


def main() -> None:
    try:
        configure_log_shipping("endure-validator")
        identity = runtime_identity()
        bt.logging.info(
            "runtime identity "
            f"source_revision={identity['source_revision']} "
            f"image_version={identity['image_version']} "
            f"protocol_version_key={CURRENT_VERSION_KEY}"
        )
        stop = install_shutdown_handlers()
        lifecycle = NeuronLifecycle[Validator](
            name="validator",
            terminate=terminate_process,
            schedule_forced_exit=_schedule_forced_exit_after_grace,
            startup_grace_seconds=_STARTUP_SHUTDOWN_GRACE_SECONDS,
            teardown_grace_seconds=_WATCHDOG_TEARDOWN_GRACE_SECONDS,
        )
        validator = lifecycle.construct(stop, Validator)
        try:
            with validator:
                lifecycle.watch(stop, validator, exit_reason=_watchdog_exit_reason)
        finally:
            # The RPC worker can also latch while __exit__ joins it — and
            # __exit__ itself raises on incomplete cleanup, so this recheck
            # must run on the exception path too, not only after a clean exit.
            lifecycle.force_restart_if_rpc_abandoned(validator)
        bt.logging.info("validator stopped on shutdown signal")
    except DevOnlyConfigError as error:
        bt.logging.error(f"validator refused to start: {safe_error(error)}")
        raise SystemExit(1) from None
    except Exception as error:  # noqa: BLE001 - CLI boundary must redact SDK errors.
        bt.logging.error(
            f"validator failed: {type(error).__name__}: {safe_error(error)}"
        )
        raise SystemExit(1) from None


if __name__ == "__main__":
    # Construction can exit (sys.exit for an unregistered hotkey) or fail after
    # abandoning a non-daemon archive worker; the boundary never finalizes.
    run_entrypoint(main, grace_seconds=_WATCHDOG_TEARDOWN_GRACE_SECONDS)
