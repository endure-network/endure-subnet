"""One durable emitter alternates between the owner vote and earned weights."""

from __future__ import annotations

import copy
import hashlib
import re
import sqlite3
from contextlib import closing
from datetime import date
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import bittensor as bt
import numpy as np
import pytest
from bittensor.core.chain_data.metagraph_info import SelectiveMetagraphIndex
from bittensor.core.types import ExtrinsicResponse

from endure.assessment.coordinates import AssessmentEmaState, AssessmentScoreHistoryRow
from endure.assessment.registry import UniverseSnapshot
from endure.assessment.schemas.subnet_alpha_risk import (
    HORIZON_5D_SECONDS,
    RISK_HORIZONS,
    RISK_SCHEMA_ID,
    RiskOutput,
    RiskSubmissionBundle,
)
from endure.base.rate_gate import ChainRpcStalled
from endure.base.validator import (
    WEIGHT_EMISSION_FINALITY_MARGIN_BLOCKS,
    BaseValidatorNeuron,
)
from endure.protocol.canonical import canonical_bundle_bytes
from endure.protocol.consensus_policy import (
    MAINNET_GENESIS_HASH,
    SN30_NETUID,
    SN30_OWNER_HOTKEY,
)
from endure.protocol.risk_miner import LatestPoolObservation, baseline_risk_bundle
from endure.protocol.round_engine import DEFAULT_OFFSETS, compute_fixed_utc_windows
from endure.protocol.schedulers import FixedUtcScheduler
from endure.protocol.version_contract import CURRENT_VERSION_KEY
from endure.protocol.vertical import AssessmentRoundProgram, VerticalRuntime
from endure.scoring.assessment_orchestrator import FinalizedChainReads, TieSeedReads
from endure.scoring.duplicates import TIE_SEED_DELAY, tie_ordered
from endure.scoring.emission_policy import (
    FULL_BURN_BPS,
    OWNER_STATE_METAGRAPH_INDICES,
    owner_burn_weights,
)
from endure.scoring.market_data import recorded_mainnet_fixture_provider
from endure.scoring.market_sampling import utc_timestamp_milliseconds
from endure.scoring.risk.orchestrator import RiskScoringOrchestrator, risk_coordinate
from endure.scoring.weight_processing import chain_weight_vector, emission_candidate
from endure.scoring.weights import ema_update
from endure.storage.repository import (
    ROUND_STATE_REVEALED,
    Storage,
    WeightEmissionChainSnapshot,
)
from neurons.validator import _OWNER_READ_ATTEMPTS, Validator, _read_owner_fact
from tests.neurons.test_emission_health import _check_storage_calls
from tests.scoring.test_emission_policy import commitment_record

NOW = "2026-09-24T20:00:00+00:00"
TESTNET_GENESIS = "0xtestnet-genesis"
OWNER_VOTE_176 = ((176,), (65535,), CURRENT_VERSION_KEY)
EARNED = ((1, 2), (65535, 8192), CURRENT_VERSION_KEY)


def _snake_case(name: str) -> str:
    return re.sub(r"(?<!^)(?=[A-Z])", "_", name).lower()


class ReplayChain:
    """Stateful SDK boundary; no network, wallet signing, or chain mutation."""

    def __init__(
        self,
        storage: Storage,
        *,
        owner_uid: int = 176,
        owner_hotkey: str = SN30_OWNER_HOTKEY,
        genesis: str = MAINNET_GENESIS_HASH,
        netuid: int = SN30_NETUID,
    ) -> None:
        self.storage = storage
        self.genesis = genesis
        self.netuid = netuid
        self.block = 1_000
        self.hotkeys = [f"hotkey-{uid}" for uid in range(max(owner_uid, 176) + 1)]
        self.hotkeys[owner_uid] = owner_hotkey
        self.owner_hotkey = owner_hotkey
        self.owner_coldkey = "owner-coldkey"
        self.coldkeys = [f"coldkey-{uid}" for uid in range(len(self.hotkeys))]
        self.coldkeys[owner_uid] = self.owner_coldkey
        self.permits = [True] + [False] * (len(self.hotkeys) - 1)
        self.last_updates = [0] * len(self.hotkeys)
        self.weights_rate_limit = 180
        self.minimum = 1
        self.maximum = Decimal("1")
        self.submissions: list[tuple[tuple[int, ...], tuple[int, ...], int]] = []
        self.chain_weights: tuple[tuple[int, int], ...] = ()
        self.fail_after_submit = False
        self.crash_before_send = False
        # The owner published a zero burn, so earned votes reach miners whole;
        # burn tests replace or remove it.
        self.commitments: dict[str, object] = {
            owner_hotkey: commitment_record("endure.burn_bps=0")
        }
        self.commitment_reads: list[tuple[str, int | None]] = []

    def get_current_block(self) -> int:
        return self.block

    def get_block_hash(self, block: int) -> str:
        if block == 0:
            return self.genesis
        assert block in (self.block, self.block - 1)
        return f"0x{block:064x}"

    def finalized_head(self) -> tuple[int, str]:
        # Finality lags the planning head by one block. It carries no treasury
        # record, so a leased mainnet vote reads an absent channel and keeps the
        # legacy split.
        return self.block - 1, f"0x{self.block - 1:064x}"

    def query_module(
        self, module: str, name: str, params: list[int | str], block: int
    ) -> SimpleNamespace:
        assert (module, name) == ("Commitments", "ChannelCommitmentOf")
        assert params == [self.netuid, self.owner_hotkey, 228]
        assert block == self.finalized_head()[0]
        return SimpleNamespace(value=None)

    def commit_reveal_enabled(self, *, netuid: int) -> bool:
        assert netuid == self.netuid
        return False

    def min_allowed_weights(self, *, netuid: int) -> int:
        return self.minimum

    def max_weight_limit(self, *, netuid: int) -> Decimal:
        return self.maximum

    def get_metagraph_info(
        self, netuid: int, *, selected_indices: list[int], block: int
    ) -> SimpleNamespace:
        # Like the SDK's selective runtime call, unrequested fields stay None.
        assert netuid == self.netuid and block in (self.block, self.block - 1)
        fields = {
            SelectiveMetagraphIndex.Block: block,
            SelectiveMetagraphIndex.Hotkeys: list(self.hotkeys),
            SelectiveMetagraphIndex.OwnerHotkey: self.owner_hotkey,
            SelectiveMetagraphIndex.OwnerColdkey: self.owner_coldkey,
            SelectiveMetagraphIndex.Coldkeys: list(self.coldkeys),
            SelectiveMetagraphIndex.ValidatorPermit: list(self.permits),
            SelectiveMetagraphIndex.LastUpdate: list(self.last_updates),
            SelectiveMetagraphIndex.WeightsRateLimit: self.weights_rate_limit,
        }
        return SimpleNamespace(
            **{
                _snake_case(index.name): value
                if index.value in selected_indices
                else None
                for index, value in fields.items()
            }
        )

    def get_commitment_metadata(
        self, netuid: int, hotkey_ss58: str, block: int | None = None
    ) -> object:
        # Like the SDK, a missing CommitmentOf entry reads as an empty string.
        assert netuid == self.netuid
        self.commitment_reads.append((hotkey_ss58, block))
        return self.commitments.get(hotkey_ss58, "")

    def set_weights(
        self,
        *,
        uids: list[int],
        weights: list[int],
        version_key: int,
        **_kwargs: object,
    ) -> ExtrinsicResponse:
        # The real storage intent must exist before a possible submission.
        assert self.storage.has_open_weight_emission_confirmation(
            schema_id=RISK_SCHEMA_ID
        )
        if self.crash_before_send:
            raise SystemExit("process lost after preparation, before transport")
        self.submissions.append((tuple(uids), tuple(weights), version_key))
        self.block += 1  # Inclusion is strictly after the preparation boundary.
        self.chain_weights = tuple(zip(uids, weights, strict=True))
        self.last_updates[0] = self.block
        if self.fail_after_submit:
            raise OSError("connection lost after submission")
        return ExtrinsicResponse(True, "submitted")

    def resolve(self, *, confirmed: bool) -> None:
        self.block = self.last_updates[0] + WEIGHT_EMISSION_FINALITY_MARGIN_BLOCKS + 1
        result = self.storage.resolve_weight_emission_confirmations(
            schema_id=RISK_SCHEMA_ID,
            snapshot=WeightEmissionChainSnapshot(
                chain_identity=self.genesis,
                netuid=self.netuid,
                validator_uid=0,
                validator_hotkey=self.hotkeys[0],
                block=self.block,
                last_update_block=self.last_updates[0],
                weights=self.chain_weights,
                commitments=(),
                reveals=(),
                hotkeys=tuple(enumerate(self.hotkeys)),
            ),
            finality_margin_blocks=WEIGHT_EMISSION_FINALITY_MARGIN_BLOCKS,
            confirmed_at_iso=NOW,
        )
        assert (result.confirmed if confirmed else result.unconfirmed) == 1

    def confirm_and_pace(self) -> None:
        self.resolve(confirmed=True)
        self.block += self.weights_rate_limit


class ReplayValidator(Validator):
    @property
    def block(self) -> int:
        # A virtual chain clock must not wait for the live adapter's TTL cache.
        return self.subtensor.get_current_block()


def replay_validator(
    storage: Storage,
    config: bt.Config,
    chain: ReplayChain,
    *,
    network: str = "finney",
    tie_seed_reads: TieSeedReads | None = None,
) -> ReplayValidator:
    validator = ReplayValidator.__new__(ReplayValidator)
    validator.config = copy.deepcopy(config)
    validator.config.runtime.mode = "live"
    validator.config.subtensor.network = network
    validator.config.netuid = chain.netuid
    validator.config.endure.active_schema = RISK_SCHEMA_ID
    validator.config.endure.serving_stage = "mainnet"
    validator.config.neuron.disable_set_weights = False
    validator.config.neuron.axon_off = False
    validator._storage = storage
    validator._schema_id = RISK_SCHEMA_ID
    validator._owner_vote_recipient = None
    validator._emission_block = None
    validator._emission_block_since_block = None
    validator._emission_block_seen_block = None
    validator._durable_scores_loaded = True
    validator._weight_emission_startup_fence_block = None
    validator._consecutive_provider_throttles = 0
    validator._consecutive_set_weights_failures = 0
    validator.metagraph = SimpleNamespace(
        hotkeys=list(chain.hotkeys),
        uids=np.arange(len(chain.hotkeys)),
        n=len(chain.hotkeys),
        last_update=chain.last_updates,
    )
    validator.uid = 0
    validator.wallet = SimpleNamespace(
        hotkey=SimpleNamespace(ss58_address=chain.hotkeys[0])
    )
    validator.subtensor = chain
    validator.gated_subtensor = chain
    orchestrator = RiskScoringOrchestrator(
        storage=storage,
        price_provider=recorded_mainnet_fixture_provider(),
        half_life_rounds=5,
        reveal_close_block=lambda _close: 100,
        registered_hotkeys=lambda: validator.metagraph.hotkeys,
        tie_seed_reads=tie_seed_reads,
    )
    program = AssessmentRoundProgram(
        storage=storage,
        schema_id=RISK_SCHEMA_ID,
        bundle_model=RiskSubmissionBundle,
        orchestrator=orchestrator,
        horizons=RISK_HORIZONS,
        due_seconds_by_horizon={horizon: horizon for horizon in RISK_HORIZONS},
    )
    validator._vertical_runtime = VerticalRuntime(
        round_program=program,
        publisher="risk",
        scheduler=FixedUtcScheduler(),
        pools=orchestrator.pools,
    )
    validator._reconstruct_scores()
    return validator


def advance_past_startup_fence(validator: ReplayValidator, chain: ReplayChain) -> None:
    validator.set_weights()
    assert chain.submissions == []
    fence = chain.storage.weight_emission_startup_fence(
        schema_id=RISK_SCHEMA_ID, protocol_version_key=CURRENT_VERSION_KEY
    )
    assert fence is not None
    chain.block = fence + 1


def record_resolved_scores(storage: Storage, chain: ReplayChain) -> None:
    windows = compute_fixed_utc_windows(date(2026, 9, 18), offsets=DEFAULT_OFFSETS)
    storage.open_round(
        windows=windows,
        schema_id=RISK_SCHEMA_ID,
        universe=UniverseSnapshot(
            round_id=windows.round_id, tickers=("44",), source_hash="fixture"
        ),
        now_iso=NOW,
    )
    coordinate = risk_coordinate(44, HORIZON_5D_SECONDS, RiskOutput.MAX_DRAWDOWN)
    observations = (
        (chain.hotkeys[1], Decimal("1")),
        (chain.hotkeys[2], Decimal("0.5")),
    )
    values = [
        (hotkey, score, ema_update(None, score, half_life_rounds=5))
        for hotkey, score in observations
    ]
    storage.record_assessment_scoring_pass(
        windows.round_id,
        RISK_SCHEMA_ID,
        horizon_value=HORIZON_5D_SECONDS,
        realized_targets=(),
        output_scores=(),
        ema_updates=[
            AssessmentEmaState(
                miner_hotkey=hotkey, coordinate=coordinate, ema=ema, resolved_rounds=1
            )
            for hotkey, _score, ema in values
        ],
        score_history=[
            AssessmentScoreHistoryRow(
                miner_hotkey=hotkey,
                coordinate=coordinate,
                round_score=score,
                ema_after=ema,
            )
            for hotkey, score, ema in values
        ],
        now_iso=NOW,
    )


def record_identical_reveals(storage: Storage, chain: ReplayChain) -> None:
    """Miners 1 and 2 reveal one forecast, miner 3 a moved one; all score 1."""
    windows = compute_fixed_utc_windows(date(2026, 9, 18), offsets=DEFAULT_OFFSETS)
    storage.open_round(
        windows=windows,
        schema_id=RISK_SCHEMA_ID,
        universe=UniverseSnapshot(
            round_id=windows.round_id, tickers=("44",), source_hash="fixture"
        ),
        now_iso=NOW,
    )
    bundle = baseline_risk_bundle(
        round_id=windows.round_id,
        netuids=(44,),
        latest_observation=lambda _netuid: LatestPoolObservation(
            price_rao=963_900_000, tao_reserve_rao=1_000_036_100
        ),
    ).to_canonical_payload()
    moved = copy.deepcopy(bundle)
    moved["assets"][0]["outputs"][0]["value"] += 1
    miners = {1: bundle, 2: bundle, 3: moved}
    for uid, payload in miners.items():
        hotkey = chain.hotkeys[uid]
        storage.record_commit(
            windows.round_id, RISK_SCHEMA_ID, hotkey, "ab" * 32, now_iso=NOW
        )
        storage.record_reveal(
            windows.round_id,
            RISK_SCHEMA_ID,
            hotkey,
            bundle_json=canonical_bundle_bytes(payload).decode("utf-8"),
            nonce_hex="cd" * 16,
            accepted=True,
            rejection_code=None,
            now_iso=NOW,
        )
    storage.set_round_state(
        windows.round_id, RISK_SCHEMA_ID, ROUND_STATE_REVEALED, now_iso=NOW
    )
    coordinate = risk_coordinate(44, HORIZON_5D_SECONDS, RiskOutput.MAX_DRAWDOWN)
    ema = ema_update(None, Decimal(1), half_life_rounds=5)
    storage.record_assessment_scoring_pass(
        windows.round_id,
        RISK_SCHEMA_ID,
        horizon_value=HORIZON_5D_SECONDS,
        realized_targets=(),
        output_scores=(),
        ema_updates=[
            AssessmentEmaState(
                miner_hotkey=chain.hotkeys[uid],
                coordinate=coordinate,
                ema=ema,
                resolved_rounds=1,
            )
            for uid in miners
        ],
        score_history=[],
        now_iso=NOW,
    )


def archive_scored_miners(storage: Storage, chain: ReplayChain) -> None:
    storage.archive_assessment_ema_horizon(
        RISK_SCHEMA_ID, HORIZON_5D_SECONDS, chain.hotkeys[1:3]
    )


def test_owner_vote_hands_off_to_scores_and_returns_when_all_miners_archive(
    storage: Storage, mock_validator_config: bt.Config
) -> None:
    chain = ReplayChain(storage)
    validator = replay_validator(storage, mock_validator_config, chain)
    advance_past_startup_fence(validator, chain)
    validator.set_weights()

    assert chain.submissions == [OWNER_VOTE_176]
    assert validator.scores == [Decimal("0")] * len(chain.hotkeys)
    assert storage.assessment_ema_states(RISK_SCHEMA_ID) == []
    [owner_row] = storage.weight_emission_history(RISK_SCHEMA_ID)[0]["rows"]
    assert owner_row["blended_score_text"] is None
    assert owner_row["weight_norm_precap_text"] is None

    # The first positive score in the same process switches to earned weights
    # once the open owner-vote intent is confirmed.
    record_resolved_scores(storage, chain)
    validator._reconstruct_scores()
    validator.set_weights()
    assert chain.submissions == [OWNER_VOTE_176]
    chain.confirm_and_pace()
    validator.set_weights()
    assert chain.submissions == [OWNER_VOTE_176, EARNED]
    assert validator._observed_emission_mode() == "scored"

    # Every scored miner archived: the owner vote is a standing fallback.
    archive_scored_miners(storage, chain)
    validator._reconstruct_scores()
    assert validator._observed_emission_mode() == "owner_vote"
    # /health reports the whole burn as soon as the mode changes, not the
    # earned vote's rate until the next plan.
    validator._emission_burn_bps = 0
    validator._refresh_emission_health(
        chain.block, open_confirmation=False, startup_fence=None
    )
    assert validator._emission_burn_bps == FULL_BURN_BPS
    chain.confirm_and_pace()
    validator.set_weights()
    assert chain.submissions == [OWNER_VOTE_176, EARNED, OWNER_VOTE_176]


def test_confirmed_deregistration_archival_returns_to_owner_vote(
    storage: Storage, mock_validator_config: bt.Config
) -> None:
    chain = ReplayChain(storage)
    record_resolved_scores(storage, chain)
    validator = replay_validator(storage, mock_validator_config, chain)
    validator._seed_deregistration_tracker()
    tracker = validator._deregistration_tracker()
    advance_past_startup_fence(validator, chain)
    validator.set_weights()
    assert chain.submissions == [EARNED]

    remaining = [hotkey for hotkey in chain.hotkeys if hotkey not in chain.hotkeys[1:3]]
    tracker.advance(remaining)
    assert tracker.confirmed() == []
    tracker.advance(remaining)
    storage.archive_assessment_ema_horizon(
        RISK_SCHEMA_ID, HORIZON_5D_SECONDS, tracker.confirmed()
    )
    validator._reconstruct_scores()
    chain.confirm_and_pace()
    validator.set_weights()

    assert chain.submissions == [EARNED, OWNER_VOTE_176]


def test_restart_while_scored_resumes_earned_weights_without_owner_flicker(
    storage: Storage, mock_validator_config: bt.Config
) -> None:
    chain = ReplayChain(storage)
    record_resolved_scores(storage, chain)
    validator = replay_validator(storage, mock_validator_config, chain)
    advance_past_startup_fence(validator, chain)
    validator.set_weights()
    chain.confirm_and_pace()

    reopened = Storage.from_url(str(storage._engine.url))
    try:
        chain.storage = reopened
        restarted = replay_validator(reopened, mock_validator_config, chain)
        assert restarted._observed_emission_mode() == "scored"
        restarted.set_weights()
        assert restarted._observed_emission_mode() == "scored"
        assert chain.submissions == [EARNED, EARNED]
    finally:
        reopened.close()


@pytest.mark.parametrize(
    ("network", "genesis", "netuid", "owner_hotkey"),
    [
        ("finney", MAINNET_GENESIS_HASH, SN30_NETUID, SN30_OWNER_HOTKEY),
        ("test", TESTNET_GENESIS, 417, "testnet-owner"),
    ],
)
def test_owner_vote_follows_the_on_chain_owner_to_any_uid(
    storage: Storage,
    mock_validator_config: bt.Config,
    network: str,
    genesis: str,
    netuid: int,
    owner_hotkey: str,
) -> None:
    chain = ReplayChain(
        storage, owner_uid=5, owner_hotkey=owner_hotkey, genesis=genesis, netuid=netuid
    )
    validator = replay_validator(storage, mock_validator_config, chain, network=network)
    advance_past_startup_fence(validator, chain)
    validator.set_weights()

    assert chain.submissions == [((5,), (65535,), CURRENT_VERSION_KEY)]


def test_testnet_owner_change_moves_the_vote_to_the_new_owner(
    storage: Storage, mock_validator_config: bt.Config
) -> None:
    chain = ReplayChain(
        storage,
        owner_uid=5,
        owner_hotkey="testnet-owner",
        genesis=TESTNET_GENESIS,
        netuid=417,
    )
    validator = replay_validator(storage, mock_validator_config, chain, network="test")
    advance_past_startup_fence(validator, chain)
    chain.owner_hotkey = chain.hotkeys[9] = "new-testnet-owner"
    validator.metagraph.hotkeys[9] = "new-testnet-owner"
    validator.set_weights()

    assert chain.submissions == [((9,), (65535,), CURRENT_VERSION_KEY)]


def test_mainnet_owner_mismatch_abstains_until_the_pinned_owner_returns(
    storage: Storage, mock_validator_config: bt.Config
) -> None:
    mainnet = ReplayChain(storage)
    validator = replay_validator(storage, mock_validator_config, mainnet)
    advance_past_startup_fence(validator, mainnet)
    mainnet.owner_hotkey = mainnet.hotkeys[9] = "replacement-owner"
    validator.metagraph.hotkeys[9] = "replacement-owner"
    validator.set_weights()

    assert mainnet.submissions == []
    assert validator._observed_emission_mode() == "abstain"
    assert validator._emission_reason == "owner_hotkey_mismatch"
    assert validator._consecutive_set_weights_failures == 0
    assert storage.weight_emission_history(RISK_SCHEMA_ID) == []

    # Restoring the pinned owner clears the block on the next attempt.
    mainnet.owner_hotkey = SN30_OWNER_HOTKEY
    validator.set_weights()
    assert mainnet.submissions == [OWNER_VOTE_176]
    assert validator._observed_emission_mode() == "owner_vote"


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ("unregistered", "owner_unregistered"),
        ("stale-local-metagraph", "owner_snapshot_inconsistent"),
        ("stale-snapshot-block", "chain_snapshot_inconsistent"),
        ("wrong-chain", "owner_vote_chain_mismatch"),
    ],
)
def test_unsafe_owner_state_abstains_with_its_reason(
    storage: Storage, mock_validator_config: bt.Config, change: str, reason: str
) -> None:
    chain = ReplayChain(storage)
    validator = replay_validator(storage, mock_validator_config, chain)
    advance_past_startup_fence(validator, chain)
    if change == "unregistered":
        chain.hotkeys[176] = "replacement-miner"
    elif change == "stale-local-metagraph":
        validator.metagraph.hotkeys[176] = "stale-recipient"
    elif change == "stale-snapshot-block":
        original = chain.get_metagraph_info

        def stale(
            netuid: int, *, selected_indices: list[int], block: int
        ) -> SimpleNamespace:
            snapshot = original(netuid, selected_indices=selected_indices, block=block)
            snapshot.block = block - 1
            return snapshot

        chain.get_metagraph_info = stale
    else:
        chain.genesis = TESTNET_GENESIS
    validator.set_weights()

    assert chain.submissions == []
    assert validator._observed_emission_mode() == "abstain"
    assert validator._emission_reason == reason
    assert not storage.has_open_weight_emission_confirmation(schema_id=RISK_SCHEMA_ID)


@pytest.mark.parametrize("network", ["local", "mock"])
def test_local_and_mock_networks_keep_abstaining(
    storage: Storage, mock_validator_config: bt.Config, network: str
) -> None:
    chain = ReplayChain(storage)
    validator = replay_validator(storage, mock_validator_config, chain, network=network)
    if network == "mock":
        validator.config.runtime.mode = "mock"
    validator.set_weights()
    validator.set_weights()

    assert chain.submissions == []
    assert validator._observed_emission_mode() == "abstain"
    assert validator._emission_reason == "no_positive_scores"


def test_an_opted_in_local_chain_rehearses_the_owner_vote_and_burn_rate(
    storage: Storage, mock_validator_config: bt.Config
) -> None:
    chain = ReplayChain(storage, genesis="0xdevnet-genesis")
    publish_burn(chain, 9800)
    validator = replay_validator(storage, mock_validator_config, chain, network="local")
    validator.config.endure.devnet_owner_vote = True
    advance_past_startup_fence(validator, chain)
    validator.set_weights()
    assert chain.submissions == [OWNER_VOTE_176]

    record_resolved_scores(storage, chain)
    validator._reconstruct_scores()
    chain.confirm_and_pace()
    validator.set_weights()

    assert chain.submissions == [OWNER_VOTE_176, burned_vector(validator, chain, 9800)]
    assert validator._emission_burn_bps == 9800


def test_local_network_still_emits_earned_weights_when_scored(
    storage: Storage, mock_validator_config: bt.Config
) -> None:
    chain = ReplayChain(storage)
    record_resolved_scores(storage, chain)
    validator = replay_validator(storage, mock_validator_config, chain, network="local")
    advance_past_startup_fence(validator, chain)
    validator.set_weights()

    assert chain.submissions == [EARNED]


def test_ambiguous_owner_vote_survives_restart_without_duplicate_submission(
    storage: Storage, mock_validator_config: bt.Config
) -> None:
    chain = ReplayChain(storage)
    validator = replay_validator(storage, mock_validator_config, chain)
    advance_past_startup_fence(validator, chain)
    chain.fail_after_submit = True
    validator.set_weights()
    assert (
        storage.weight_emission_history(RISK_SCHEMA_ID)[0]["confirmation_state"]
        == "ambiguous"
    )
    restarted = replay_validator(storage, mock_validator_config, chain)
    restarted.set_weights()
    assert len(chain.submissions) == 1
    chain.fail_after_submit = False
    chain.confirm_and_pace()
    restarted.set_weights()
    assert chain.submissions == [OWNER_VOTE_176] * 2


@pytest.mark.parametrize("earned", [False, True])
def test_disable_set_weights_is_an_off_switch_for_both_modes(
    storage: Storage, mock_validator_config: bt.Config, earned: bool
) -> None:
    chain = ReplayChain(storage)
    if earned:
        record_resolved_scores(storage, chain)
    validator = replay_validator(storage, mock_validator_config, chain)
    validator.config.neuron.disable_set_weights = True
    validator.set_weights()
    assert chain.submissions == []
    assert storage.weight_emission_history(RISK_SCHEMA_ID) == []
    assert (
        storage.weight_emission_startup_fence(
            schema_id=RISK_SCHEMA_ID, protocol_version_key=CURRENT_VERSION_KEY
        )
        is None
    )


@pytest.mark.parametrize("constraint", ["minimum", "maximum"])
def test_owner_vote_obeys_permit_strict_rate_limit_and_rejects_constraint_changes(
    storage: Storage, mock_validator_config: bt.Config, constraint: str
) -> None:
    chain = ReplayChain(storage)
    validator = replay_validator(storage, mock_validator_config, chain)
    advance_past_startup_fence(validator, chain)
    chain.permits[0] = False
    validator.set_weights()
    assert chain.submissions == []
    assert validator._emission_reason == "no_validator_permit"
    chain.permits[0] = True
    # Subtensor's limit is strict: at exactly last_update + limit the SDK
    # refuses, so the attempt must defer instead of recording a failure.
    chain.last_updates[0] = chain.block - chain.weights_rate_limit
    validator.set_weights()
    assert chain.submissions == []
    assert validator._emission_reason == "chain_rate_limit"
    assert validator._consecutive_set_weights_failures == 0
    chain.block += 1
    if constraint == "minimum":
        chain.minimum = 2
    else:
        chain.maximum = Decimal("0.5")
    # A refused recheck counts one failed attempt and returns to sync(), which
    # advances the attempt block: no hot retry loop.
    validator.set_weights()
    assert chain.submissions == []
    assert not storage.has_open_weight_emission_confirmation(schema_id=RISK_SCHEMA_ID)
    assert validator._emission_reason == "owner_vote_vector_invalid"
    assert validator._consecutive_set_weights_failures == 1
    chain.minimum = 1
    chain.maximum = Decimal("1")
    validator.set_weights()
    assert chain.submissions == [OWNER_VOTE_176]


def test_refused_recheck_is_durable_across_a_restart(
    storage: Storage, mock_validator_config: bt.Config
) -> None:
    chain = ReplayChain(storage)
    validator = replay_validator(storage, mock_validator_config, chain)
    advance_past_startup_fence(validator, chain)
    chain.minimum = 2

    validator.set_weights()

    assert chain.submissions == []
    assert validator._emission_reason == "owner_vote_vector_invalid"
    restarted = Storage.from_url(str(storage._engine.url))
    try:
        [batch] = restarted.weight_emission_history(RISK_SCHEMA_ID)
        assert (batch["status"], batch["confirmation_state"]) == ("failed", "failed")
        assert batch["confirmation_deadline_block"] is None
        # The refused vector is recorded as prepared, and none of it was sent.
        assert max(row["weight_u16"] for row in batch["rows"]) == 65535
        assert not any(row["emitted"] for row in batch["rows"])
        health = restarted.weight_emission_confirmation_health(
            schema_id=RISK_SCHEMA_ID, current_block=chain.block
        )
        assert health.failed_submissions_total == 1
        assert health.open_submissions == 0
        # The refusal holds no confirmation slot: the next attempt sends.
        chain.minimum = 1
        rerun = replay_validator(restarted, mock_validator_config, chain)
        rerun.set_weights()
        assert chain.submissions == [OWNER_VOTE_176]
    finally:
        restarted.close()


def test_prepared_before_send_restart_waits_for_expiry_then_recovers(
    storage: Storage, mock_validator_config: bt.Config
) -> None:
    chain = ReplayChain(storage)
    validator = replay_validator(storage, mock_validator_config, chain)
    advance_past_startup_fence(validator, chain)
    chain.crash_before_send = True
    with pytest.raises(SystemExit, match="before transport"):
        validator.set_weights()
    assert chain.submissions == []
    assert storage.weight_emission_history(RISK_SCHEMA_ID)[0]["confirmation_state"] == (
        "prepared"
    )

    restarted = replay_validator(storage, mock_validator_config, chain)
    chain.crash_before_send = False
    restarted.set_weights()
    assert chain.submissions == []
    batch = storage.weight_emission_history(RISK_SCHEMA_ID)[0]
    chain.block = (
        batch["confirmation_deadline_block"]
        + WEIGHT_EMISSION_FINALITY_MARGIN_BLOCKS
        + 1
    )
    result = storage.resolve_weight_emission_confirmations(
        schema_id=RISK_SCHEMA_ID,
        snapshot=WeightEmissionChainSnapshot(
            chain_identity=MAINNET_GENESIS_HASH,
            netuid=SN30_NETUID,
            validator_uid=0,
            validator_hotkey=chain.hotkeys[0],
            block=chain.block,
            last_update_block=0,
            weights=(),
            commitments=(),
            reveals=(),
            hotkeys=tuple(enumerate(chain.hotkeys)),
        ),
        finality_margin_blocks=WEIGHT_EMISSION_FINALITY_MARGIN_BLOCKS,
        confirmed_at_iso=NOW,
    )
    assert result.unconfirmed == 1
    restarted.set_weights()
    assert chain.submissions == [OWNER_VOTE_176]


@pytest.mark.parametrize(
    ("archived", "expected"),
    [(False, EARNED), (True, OWNER_VOTE_176)],
)
def test_restored_backup_reproduces_its_own_scoring_state(
    storage: Storage,
    mock_validator_config: bt.Config,
    tmp_path: Path,
    archived: bool,
    expected: tuple[tuple[int, ...], tuple[int, ...], int],
) -> None:
    chain = ReplayChain(storage)
    record_resolved_scores(storage, chain)
    if archived:
        archive_scored_miners(storage, chain)
    backup_path = tmp_path / "consistent-backup.sqlite"
    database_path = storage._engine.url.database
    assert database_path is not None
    with (
        closing(sqlite3.connect(database_path)) as source,
        closing(sqlite3.connect(backup_path)) as destination,
    ):
        source.backup(destination)

    restored = Storage.from_url(f"sqlite:///{backup_path}")
    try:
        restored_chain = ReplayChain(restored)
        validator = replay_validator(restored, mock_validator_config, restored_chain)
        advance_past_startup_fence(validator, restored_chain)
        validator.set_weights()
        assert restored_chain.submissions == [expected]
    finally:
        restored.close()


def test_scored_mode_defers_at_the_strict_chain_rate_limit(
    storage: Storage, mock_validator_config: bt.Config
) -> None:
    chain = ReplayChain(storage)
    record_resolved_scores(storage, chain)
    validator = replay_validator(storage, mock_validator_config, chain)
    advance_past_startup_fence(validator, chain)
    chain.last_updates[0] = chain.block - chain.weights_rate_limit

    validator.set_weights()

    assert chain.submissions == []
    assert validator._emission_reason == "chain_rate_limit"
    assert validator._consecutive_set_weights_failures == 0
    assert storage.weight_emission_history(RISK_SCHEMA_ID) == []
    chain.block += 1
    validator.set_weights()
    assert chain.submissions == [EARNED]


def _reregister_scored_miners(validator: ReplayValidator, chain: ReplayChain) -> None:
    """Miners 1 and 2 re-register at UIDs 3 and 4, as a resync would align it."""
    moved = {3: chain.hotkeys[1], 4: chain.hotkeys[2]}
    chain.hotkeys[1], chain.hotkeys[2] = "newcomer-1", "newcomer-2"
    for uid, hotkey in moved.items():
        chain.hotkeys[uid] = hotkey
    validator.metagraph.hotkeys = list(chain.hotkeys)
    validator.scores = [Decimal(0)] * len(chain.hotkeys)


def _base_resync(validator: ReplayValidator, chain: ReplayChain) -> None:
    """Base resync order: align (zeroing moved UIDs), then the post-sync hook."""
    _reregister_scored_miners(validator, chain)
    validator._on_metagraph_synced()


def test_resync_after_reregistration_keeps_earned_weights(
    storage: Storage,
    mock_validator_config: bt.Config,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    chain = ReplayChain(storage)
    record_resolved_scores(storage, chain)
    validator = replay_validator(storage, mock_validator_config, chain)
    advance_past_startup_fence(validator, chain)
    monkeypatch.setattr(
        BaseValidatorNeuron,
        "resync_metagraph",
        lambda self: _base_resync(self, chain),
    )
    # The confirmation RPCs are where /health can poll mid-resync.
    modes_during_confirmation: list[str] = []
    monkeypatch.setattr(
        validator,
        "_resolve_weight_confirmations",
        lambda: modes_during_confirmation.append(validator._observed_emission_mode()),
    )

    validator.resync_metagraph()

    assert modes_during_confirmation == ["scored"]
    assert validator._observed_emission_mode() == "scored"
    validator.set_weights()
    assert chain.submissions == [((3, 4), (65535, 8192), CURRENT_VERSION_KEY)]


def test_set_weights_rebuilds_a_zeroed_vector_from_durable_state(
    storage: Storage, mock_validator_config: bt.Config
) -> None:
    chain = ReplayChain(storage)
    record_resolved_scores(storage, chain)
    validator = replay_validator(storage, mock_validator_config, chain)
    advance_past_startup_fence(validator, chain)
    _reregister_scored_miners(validator, chain)

    validator.set_weights()

    assert chain.submissions == [((3, 4), (65535, 8192), CURRENT_VERSION_KEY)]


def test_unreadable_durable_scores_defer_instead_of_emitting(
    storage: Storage,
    mock_validator_config: bt.Config,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    chain = ReplayChain(storage)
    record_resolved_scores(storage, chain)
    validator = replay_validator(storage, mock_validator_config, chain)
    advance_past_startup_fence(validator, chain)

    def unreadable() -> dict[str, Decimal]:
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(
        validator,
        "_vertical_runtime",
        SimpleNamespace(
            round_program=SimpleNamespace(weights=unreadable, blended_scores=dict)
        ),
    )
    validator.set_weights()

    assert chain.submissions == []
    assert validator._emission_reason == "score_state_unavailable"
    assert validator._observed_emission_mode() == "abstain"
    # Persisting across two epochs of attempts escalates like any other block.
    assert not validator._emission_block_degraded()
    chain.block += 2 * int(validator.config.neuron.epoch_length)
    validator.set_weights()
    assert validator._emission_block_degraded()


def test_failed_resync_rebuild_never_reports_owner_vote(
    storage: Storage,
    mock_validator_config: bt.Config,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    chain = ReplayChain(storage)
    record_resolved_scores(storage, chain)
    validator = replay_validator(storage, mock_validator_config, chain)
    monkeypatch.setattr(
        BaseValidatorNeuron,
        "resync_metagraph",
        lambda self: _base_resync(self, chain),
    )

    def unreadable() -> dict[str, Decimal]:
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(
        validator,
        "_vertical_runtime",
        SimpleNamespace(
            round_program=SimpleNamespace(weights=unreadable, blended_scores=dict)
        ),
    )
    monkeypatch.setattr(validator, "_resolve_weight_confirmations", lambda: None)
    validator.resync_metagraph()

    # The aligned vector is all zero, but durable positive EMAs exist.
    assert not any(validator.scores)
    assert validator._observed_emission_mode() == "abstain"
    assert validator._emission_reason == "score_state_unavailable"


def test_scored_weight_never_follows_a_uid_reregistered_on_chain(
    storage: Storage, mock_validator_config: bt.Config
) -> None:
    chain = ReplayChain(storage)
    record_resolved_scores(storage, chain)
    validator = replay_validator(storage, mock_validator_config, chain)
    advance_past_startup_fence(validator, chain)
    # UID 1 changed hands on chain; the local metagraph has not resynced yet.
    chain.hotkeys[1] = "new-registrant"

    validator.set_weights()

    assert chain.submissions == []
    assert validator._emission_reason == "chain_snapshot_inconsistent"


def test_emission_cycle_never_touches_storage_under_the_emission_lock(
    storage: Storage, mock_validator_config: bt.Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = _check_storage_calls(storage, monkeypatch)
    chain = ReplayChain(storage)
    record_resolved_scores(storage, chain)
    validator = replay_validator(storage, mock_validator_config, chain)
    advance_past_startup_fence(validator, chain)

    validator.set_weights()  # prepare, submit
    chain.confirm_and_pace()
    validator.set_weights()  # the next attempt
    chain.confirm_and_pace()

    assert chain.submissions == [EARNED, EARNED]
    assert {"record_weight_emission", "transition_weight_emission_attempt"} <= set(
        calls
    )


def publish_burn(chain: ReplayChain, burn_bps: int | None) -> None:
    """The owner publishes (or withdraws) its burn rate commitment."""
    if burn_bps is None:
        chain.commitments.pop(chain.owner_hotkey, None)
    else:
        chain.commitments[chain.owner_hotkey] = commitment_record(
            f"endure.burn_bps={burn_bps}"
        )


def burned_vector(
    validator: ReplayValidator, chain: ReplayChain, burn_bps: int, owner_uid: int = 176
) -> tuple[tuple[int, ...], tuple[int, ...], int]:
    burned = owner_burn_weights(
        validator.scores, owner_uid=owner_uid, burn_bps=burn_bps
    )
    assert burned is not None
    raw = emission_candidate(burned)
    assert raw is not None
    vector = chain_weight_vector(
        raw,
        uids=list(range(len(chain.hotkeys))),
        metagraph_size=len(chain.hotkeys),
        min_allowed_weights=1,
        max_weight_limit=Decimal(1),
    )
    return vector.uint_uids, vector.uint_weights, CURRENT_VERSION_KEY


def owner_share(submission: tuple[tuple[int, ...], tuple[int, ...], int]) -> Decimal:
    uids, weights, _key = submission
    return Decimal(weights[uids.index(176)]) / Decimal(sum(weights))


def test_published_burn_rate_shares_the_earned_vote_with_the_owner(
    storage: Storage, mock_validator_config: bt.Config
) -> None:
    chain = ReplayChain(storage)
    publish_burn(chain, 9800)
    record_resolved_scores(storage, chain)
    validator = replay_validator(storage, mock_validator_config, chain)
    advance_past_startup_fence(validator, chain)
    validator.set_weights()

    [submission] = chain.submissions
    assert submission == burned_vector(validator, chain, 9800)
    assert set(submission[0]) == {1, 2, 176}
    assert abs(owner_share(submission) - Decimal("0.98")) < Decimal("0.0001")
    # Miners keep their earned ratio inside the 2% they share.
    miner_weights = dict(zip(submission[0], submission[1], strict=True))
    assert miner_weights[1] / miner_weights[2] == pytest.approx(65535 / 8192, 0.01)
    assert chain.commitment_reads[-1] == (SN30_OWNER_HOTKEY, chain.block - 1)
    assert validator._observed_emission_mode() == "scored"
    assert validator._emission_burn_bps == 9800

    # The owner's row is never earned; the miners keep their score provenance.
    rows = {
        row["uid"]: row
        for row in storage.weight_emission_history(RISK_SCHEMA_ID)[0]["rows"]
    }
    assert rows[176]["blended_score_text"] is None
    assert rows[176]["weight_norm_precap_text"] is None
    assert rows[1]["blended_score_text"] is not None
    assert rows[1]["weight_norm_precap_text"] is not None


@pytest.mark.parametrize(
    "commitment",
    [None, "endure.burn_bps=9800 ", "endure.burn_bps=12000", "burn=0"],
)
def test_missing_or_garbled_burn_rate_burns_the_whole_vote(
    storage: Storage,
    mock_validator_config: bt.Config,
    commitment: str | None,
) -> None:
    chain = ReplayChain(storage)
    if commitment is None:
        publish_burn(chain, None)
    else:
        chain.commitments[chain.owner_hotkey] = commitment_record(commitment)
    record_resolved_scores(storage, chain)
    validator = replay_validator(storage, mock_validator_config, chain)
    advance_past_startup_fence(validator, chain)
    validator.set_weights()

    # Miners are paid only on the owner's explicit instruction.
    assert chain.submissions == [OWNER_VOTE_176]
    assert validator._observed_emission_mode() == "scored"
    assert validator._emission_burn_bps == FULL_BURN_BPS
    [owner_row] = storage.weight_emission_history(RISK_SCHEMA_ID)[0]["rows"]
    assert owner_row["blended_score_text"] is None


def test_owner_steps_the_burn_down_without_a_validator_restart(
    storage: Storage, mock_validator_config: bt.Config
) -> None:
    chain = ReplayChain(storage)
    publish_burn(chain, 9800)
    record_resolved_scores(storage, chain)
    validator = replay_validator(storage, mock_validator_config, chain)
    advance_past_startup_fence(validator, chain)
    validator.set_weights()
    expected = [burned_vector(validator, chain, 9800)]

    for burn_bps in (5000, 0):
        publish_burn(chain, burn_bps)
        chain.confirm_and_pace()
        validator.set_weights()
        expected.append(
            EARNED if burn_bps == 0 else burned_vector(validator, chain, burn_bps)
        )
        assert validator._emission_burn_bps == burn_bps

    assert chain.submissions == expected
    assert abs(owner_share(expected[1]) - Decimal("0.5")) < Decimal("0.0001")


def test_testnet_burn_follows_its_unpinned_owner(
    storage: Storage, mock_validator_config: bt.Config
) -> None:
    chain = ReplayChain(
        storage,
        owner_uid=5,
        owner_hotkey="testnet-owner",
        genesis=TESTNET_GENESIS,
        netuid=417,
    )
    publish_burn(chain, 9000)
    record_resolved_scores(storage, chain)
    validator = replay_validator(storage, mock_validator_config, chain, network="test")
    advance_past_startup_fence(validator, chain)
    validator.set_weights()

    assert chain.submissions == [burned_vector(validator, chain, 9000, owner_uid=5)]
    assert chain.commitment_reads[-1][0] == "testnet-owner"


def test_scored_mainnet_vote_abstains_while_the_owner_is_not_the_pinned_key(
    storage: Storage, mock_validator_config: bt.Config
) -> None:
    chain = ReplayChain(storage)
    record_resolved_scores(storage, chain)
    validator = replay_validator(storage, mock_validator_config, chain)
    advance_past_startup_fence(validator, chain)
    chain.owner_hotkey = chain.hotkeys[176] = "replacement-owner"
    validator.metagraph.hotkeys[176] = "replacement-owner"
    publish_burn(chain, 0)
    validator.set_weights()

    # A burn rate from an unpinned key is never trusted, even a zero one,
    # and is not even read.
    assert chain.submissions == []
    assert chain.commitment_reads == []
    assert validator._observed_emission_mode() == "abstain"
    assert validator._emission_reason == "owner_hotkey_mismatch"


def test_local_network_scored_votes_never_read_a_burn_rate(
    storage: Storage, mock_validator_config: bt.Config
) -> None:
    chain = ReplayChain(storage)
    publish_burn(chain, 9800)
    record_resolved_scores(storage, chain)
    validator = replay_validator(storage, mock_validator_config, chain, network="local")
    advance_past_startup_fence(validator, chain)
    validator.set_weights()

    assert chain.submissions == [EARNED]
    assert chain.commitment_reads == []
    assert validator._emission_burn_bps is None


def test_an_unreadable_burn_rate_blocks_with_its_reason_and_recovers(
    storage: Storage, mock_validator_config: bt.Config
) -> None:
    chain = ReplayChain(storage)
    publish_burn(chain, 9800)
    record_resolved_scores(storage, chain)
    validator = replay_validator(storage, mock_validator_config, chain)
    advance_past_startup_fence(validator, chain)
    validator._emission_burn_bps = 9800
    original = chain.get_commitment_metadata
    reads: list[int | None] = []

    def unreadable(netuid: int, hotkey_ss58: str, block: int | None = None) -> object:
        reads.append(block)
        raise ConnectionError("commitment storage read failed")

    chain.get_commitment_metadata = unreadable
    # Once the in-place retries are spent, the failure returns to sync() as a
    # named block, so the attempt is paced to the next epoch instead of
    # re-planning on every loop pass.
    validator.set_weights()

    assert reads == [reads[0]] * _OWNER_READ_ATTEMPTS
    assert chain.submissions == []
    assert validator._observed_emission_mode() == "abstain"
    assert validator._emission_reason == "owner_commitment_unavailable"
    assert validator._emission_block == "owner_commitment_unavailable"
    assert validator._emission_burn_bps is None
    assert not validator._emission_block_degraded()

    chain.get_commitment_metadata = original
    validator.set_weights()
    assert chain.submissions == [burned_vector(validator, chain, 9800)]
    assert validator._emission_block is None
    assert validator._emission_burn_bps == 9800


@pytest.mark.parametrize("constraint", ["minimum", "maximum"])
def test_a_burned_vector_is_refused_when_chain_limits_would_distort_it(
    storage: Storage, mock_validator_config: bt.Config, constraint: str
) -> None:
    chain = ReplayChain(storage)
    publish_burn(chain, 9800)
    record_resolved_scores(storage, chain)
    validator = replay_validator(storage, mock_validator_config, chain)
    advance_past_startup_fence(validator, chain)
    if constraint == "minimum":
        chain.minimum = 2
    else:
        chain.maximum = Decimal("0.5")
    validator.set_weights()

    assert chain.submissions == []
    assert validator._emission_reason == "owner_vote_vector_invalid"
    assert validator._consecutive_set_weights_failures == 1
    [batch] = storage.weight_emission_history(RISK_SCHEMA_ID)
    assert batch["status"] == "failed"
    assert not storage.has_open_weight_emission_confirmation(schema_id=RISK_SCHEMA_ID)


def test_a_blocked_attempt_clears_the_reported_burn_rate(
    storage: Storage, mock_validator_config: bt.Config
) -> None:
    chain = ReplayChain(storage)
    publish_burn(chain, 9800)
    record_resolved_scores(storage, chain)
    validator = replay_validator(storage, mock_validator_config, chain)
    advance_past_startup_fence(validator, chain)
    validator.set_weights()
    assert validator._emission_burn_bps == 9800

    chain.confirm_and_pace()
    chain.owner_hotkey = chain.hotkeys[176] = "replacement-owner"
    validator.metagraph.hotkeys[176] = "replacement-owner"
    validator.set_weights()

    assert validator._emission_reason == "owner_hotkey_mismatch"
    assert validator._emission_burn_bps is None


def test_a_miner_under_the_owner_coldkey_never_earns_weight(
    storage: Storage, mock_validator_config: bt.Config
) -> None:
    chain = ReplayChain(storage)
    chain.coldkeys[2] = chain.owner_coldkey
    publish_burn(chain, 9800)
    record_resolved_scores(storage, chain)
    validator = replay_validator(storage, mock_validator_config, chain)
    advance_past_startup_fence(validator, chain)
    validator.set_weights()

    # The chain withholds UID 2's incentive, so all of the 2% goes to UID 1.
    [(uids, weights, _key)] = chain.submissions
    assert set(uids) == {1, 176}
    shares = dict(zip(uids, weights, strict=True))
    assert abs(Decimal(shares[176]) / sum(weights) - Decimal("0.98")) < Decimal(
        "0.0001"
    )


def test_a_zero_rate_is_refused_rather_than_padded_onto_withheld_uids(
    storage: Storage, mock_validator_config: bt.Config
) -> None:
    chain = ReplayChain(storage)
    record_resolved_scores(storage, chain)
    validator = replay_validator(storage, mock_validator_config, chain)
    advance_past_startup_fence(validator, chain)
    # A chain minimum above the miner count pads every UID with a floor
    # weight, the owner and its coldkey's hotkeys included.
    chain.minimum = 3
    validator.set_weights()

    assert chain.submissions == []
    assert validator._emission_reason == "owner_vote_vector_invalid"
    [batch] = storage.weight_emission_history(RISK_SCHEMA_ID)
    assert batch["status"] == "failed"


@pytest.mark.parametrize("change", ["owner_coldkey", "owner_hotkey", "miner_coldkey"])
def test_owner_changes_before_submission_refuse_the_prepared_vote(
    storage: Storage, mock_validator_config: bt.Config, change: str
) -> None:
    chain = ReplayChain(storage)
    publish_burn(chain, 9800)
    record_resolved_scores(storage, chain)
    validator = replay_validator(storage, mock_validator_config, chain)
    advance_past_startup_fence(validator, chain)
    original = chain.get_metagraph_info

    def transferred(
        netuid: int, *, selected_indices: list[int], block: int
    ) -> SimpleNamespace:
        info = original(netuid, selected_indices=selected_indices, block=block)
        if selected_indices == list(OWNER_STATE_METAGRAPH_INDICES) and (
            block == chain.block
        ):
            # The subnet changes owner after the finalized policy read, before
            # sending.
            if change == "owner_coldkey":
                info.owner_coldkey = "buyer-coldkey"
            elif change == "owner_hotkey":
                info.owner_hotkey = "buyer-hotkey"
            else:
                info.coldkeys = [*info.coldkeys]
                info.coldkeys[1] = chain.owner_coldkey
        return info

    chain.get_metagraph_info = transferred
    validator.set_weights()

    # The 98% share would otherwise pay a former owner instead of burning.
    assert chain.submissions == []
    assert validator._emission_reason == "owner_snapshot_inconsistent"
    [batch] = storage.weight_emission_history(RISK_SCHEMA_ID)
    assert batch["status"] == "failed"

    chain.get_metagraph_info = original
    validator._last_weights_attempt = None
    validator.set_weights()
    assert chain.submissions == [burned_vector(validator, chain, 9800)]


def test_a_transient_burn_rate_read_error_is_retried_in_place(
    storage: Storage, mock_validator_config: bt.Config
) -> None:
    chain = ReplayChain(storage)
    publish_burn(chain, 9800)
    record_resolved_scores(storage, chain)
    validator = replay_validator(storage, mock_validator_config, chain)
    advance_past_startup_fence(validator, chain)
    original = chain.get_commitment_metadata
    failures = [ConnectionError("commitment storage read failed")]

    def flaky(netuid: int, hotkey_ss58: str, block: int | None = None) -> object:
        if failures:
            raise failures.pop()
        return original(netuid, hotkey_ss58, block=block)

    chain.get_commitment_metadata = flaky
    validator.set_weights()

    assert chain.submissions == [burned_vector(validator, chain, 9800)]
    assert validator._emission_block is None
    assert validator._emission_burn_bps == 9800


@pytest.mark.parametrize("failures", range(1, _OWNER_READ_ATTEMPTS))
def test_a_transient_owner_state_error_is_retried_at_the_submission_block(
    storage: Storage, mock_validator_config: bt.Config, failures: int
) -> None:
    chain = ReplayChain(storage)
    publish_burn(chain, 9800)
    record_resolved_scores(storage, chain)
    validator = replay_validator(storage, mock_validator_config, chain)
    advance_past_startup_fence(validator, chain)
    original = chain.get_metagraph_info
    reads: list[int] = []

    def flaky(
        netuid: int, *, selected_indices: list[int], block: int
    ) -> SimpleNamespace:
        if selected_indices == list(OWNER_STATE_METAGRAPH_INDICES) and (
            block == chain.block
        ):
            reads.append(block)
            if len(reads) <= failures:
                raise ConnectionError("owner state read reset")
        return original(netuid, selected_indices=selected_indices, block=block)

    chain.get_metagraph_info = flaky
    validator.set_weights()

    # Every retry reads the same submission block again, never a cached copy.
    assert reads == [reads[0]] * (failures + 1)
    assert chain.submissions == [burned_vector(validator, chain, 9800)]
    assert validator._consecutive_set_weights_failures == 0


def test_an_owner_state_error_that_persists_refuses_the_vote(
    storage: Storage, mock_validator_config: bt.Config
) -> None:
    chain = ReplayChain(storage)
    publish_burn(chain, 9800)
    record_resolved_scores(storage, chain)
    validator = replay_validator(storage, mock_validator_config, chain)
    advance_past_startup_fence(validator, chain)
    original = chain.get_metagraph_info
    reads: list[int] = []

    def unreadable(
        netuid: int, *, selected_indices: list[int], block: int
    ) -> SimpleNamespace:
        if selected_indices == list(OWNER_STATE_METAGRAPH_INDICES) and (
            block == chain.block
        ):
            reads.append(block)
            raise ConnectionError("owner state read reset")
        return original(netuid, selected_indices=selected_indices, block=block)

    chain.get_metagraph_info = unreadable
    validator.set_weights()

    assert len(reads) == _OWNER_READ_ATTEMPTS
    assert chain.submissions == []
    assert validator._emission_reason == "chain_snapshot_inconsistent"
    [batch] = storage.weight_emission_history(RISK_SCHEMA_ID)
    assert batch["status"] == "failed"


def test_owner_reads_never_retry_rpc_gate_signals() -> None:
    calls: list[str] = []

    def stalled() -> object:
        calls.append("read")
        raise ChainRpcStalled(operation_name="get_metagraph_info", timeout_seconds=90)

    # The gate owns stalls and throttles; retrying here would bypass it.
    with pytest.raises(ChainRpcStalled):
        _read_owner_fact(stalled, what="owner state")
    assert calls == ["read"]


def test_an_ineligible_attempt_never_reads_the_burn_rate(
    storage: Storage, mock_validator_config: bt.Config
) -> None:
    chain = ReplayChain(storage)
    publish_burn(chain, 9800)
    record_resolved_scores(storage, chain)
    validator = replay_validator(storage, mock_validator_config, chain)
    advance_past_startup_fence(validator, chain)
    chain.permits[0] = False
    validator.set_weights()
    chain.permits[0] = True
    chain.last_updates[0] = chain.block - chain.weights_rate_limit
    validator.set_weights()

    assert validator._emission_reason == "chain_rate_limit"
    assert chain.commitment_reads == []
    assert chain.submissions == []


def test_a_rate_limited_attempt_keeps_the_known_burn_rate(
    storage: Storage, mock_validator_config: bt.Config
) -> None:
    chain = ReplayChain(storage)
    publish_burn(chain, 9800)
    record_resolved_scores(storage, chain)
    validator = replay_validator(storage, mock_validator_config, chain)
    advance_past_startup_fence(validator, chain)
    validator.set_weights()
    assert validator._emission_burn_bps == 9800

    # Confirmed, but inside the chain rate limit: the plan stops before
    # reading the rate, and /health keeps the last known one.
    chain.resolve(confirmed=True)
    reads = len(chain.commitment_reads)
    validator.set_weights()

    assert validator._emission_reason == "chain_rate_limit"
    assert validator._emission_burn_bps == 9800
    assert len(chain.commitment_reads) == reads


def test_identical_forecasts_share_one_payout_in_the_emitted_vote(
    storage: Storage, mock_validator_config: bt.Config
) -> None:
    chain = ReplayChain(storage)
    record_identical_reveals(storage, chain)
    validator = replay_validator(storage, mock_validator_config, chain)
    advance_past_startup_fence(validator, chain)
    validator.set_weights()

    # Equal scores, but miners 1 and 2 revealed the same values: together they
    # weigh what miner 3 weighs alone, rounded as one entry.
    [(uids, weights, _key)] = chain.submissions
    shares = dict(zip(uids, weights, strict=True))
    assert set(shares) == {1, 2, 3}
    assert shares[3] == 65535
    assert sorted((shares[1], shares[2])) == [32767, 32768]
    payout = validator._payout
    assert payout is not None
    assert payout.pool_sizes == {chain.hotkeys[1]: 2, chain.hotkeys[2]: 2}


def _block_hash(block: int) -> str:
    return "0x" + hashlib.sha256(str(block).encode()).hexdigest()


def _chain_reads() -> FinalizedChainReads:
    """A finalized chain with a block every second since the Unix epoch."""
    return FinalizedChainReads(
        finalized_block=lambda: 2_000_000_000,
        timestamp_at_block=lambda block: block * 1_000,
        block_hash=_block_hash,
    )


def _tie_seed(day: date) -> str:
    windows = compute_fixed_utc_windows(day, offsets=DEFAULT_OFFSETS)
    seed_at = windows.reveal_close + TIE_SEED_DELAY
    return _block_hash(utc_timestamp_milliseconds(seed_at) // 1_000)


def test_each_vote_orders_pool_ties_by_its_newest_rounds_block(
    storage: Storage, mock_validator_config: bt.Config
) -> None:
    chain = ReplayChain(storage)
    record_identical_reveals(storage, chain)
    validator = replay_validator(
        storage, mock_validator_config, chain, tie_seed_reads=_chain_reads
    )
    advance_past_startup_fence(validator, chain)
    validator.set_weights()
    pool = (frozenset(chain.hotkeys[1:3]),)
    first = tie_ordered(pool, _tie_seed(date(2026, 9, 18)))[0][0]
    later = next(
        date(2026, 9, day)
        for day in range(19, 30)
        if tie_ordered(pool, _tie_seed(date(2026, 9, day)))[0][0] != first
    )

    def tie_winner(vote: tuple[tuple[int, ...], tuple[int, ...], int]) -> str:
        shares = dict(zip(vote[0], vote[1], strict=True))
        assert sorted((shares[1], shares[2])) == [32767, 32768]
        return chain.hotkeys[1 if shares[1] > shares[2] else 2]

    # A newer revealed round, even an empty one, reseeds the pool's ties.
    assert tie_winner(chain.submissions[0]) == first
    windows = compute_fixed_utc_windows(later, offsets=DEFAULT_OFFSETS)
    storage.open_round(
        windows=windows,
        schema_id=RISK_SCHEMA_ID,
        universe=UniverseSnapshot(
            round_id=windows.round_id, tickers=("44",), source_hash="fixture"
        ),
        now_iso=NOW,
    )
    storage.set_round_state(
        windows.round_id, RISK_SCHEMA_ID, ROUND_STATE_REVEALED, now_iso=NOW
    )
    chain.confirm_and_pace()
    validator.set_weights()

    assert tie_winner(chain.submissions[1]) != first
