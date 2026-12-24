"""Validator read API enforcing the Alpha Risk V1 consensus embargo.

Public, read-only. Submissions and consensus for a round are never serveable
while it is open: round-scoped endpoints (scores, consensus, submissions,
outcomes) pass through the central ``_ensure_embargo_lifted`` gate, which 403s
until the round is in a known post-embargo state. A new endpoint that aggregates
across rounds instead has no single round to gate and must apply the same
post-embargo allowlist at the repository read path. Risk and economic values are
serialized as Decimal strings; only operational telemetry (timing and rate
fields) is serialized as a plain number.

The API is unauthenticated by design (public, read-only). It does no rate
limiting itself; a soak/production deployment MUST place it behind an external
rate limiter / reverse proxy. List endpoints are bounded and paginated so a
single response can't be made arbitrarily large.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal, localcontext
from typing import TYPE_CHECKING, Final, Literal, NotRequired, TypedDict

from fastapi import FastAPI, HTTPException, Response
from fastapi.middleware.cors import CORSMiddleware

from endure import __version__
from endure.api import assessment_round_resolution_health
from endure.assessment.coordinates import (
    AssessmentConsensusRow,
    AssessmentCoordinate,
    AssessmentEmaState,
    AssessmentRealizedTarget,
    AssessmentScoreHistoryRow,
)
from endure.assessment.registry import SchemaRegistryEntry, default_registry
from endure.assessment.schemas.subnet_alpha_risk import RISK_HORIZONS
from endure.protocol.version_contract import CURRENT_VERSION_KEY
from endure.publication.risk_feed import Signer, build_signed_risk_feed
from endure.runtime.identity import runtime_identity
from endure.runtime.treasury_emission import TreasuryAllocationReport
from endure.scoring.context import TR_CONTEXT
from endure.scoring.policy import DEFAULT_PAYOUT_HALF_LIFE_ROUNDS
from endure.scoring.weights import Payout, blended_score, normalize_weights
from endure.storage.repository import (
    POST_EMBARGO_ROUND_STATES,
    ROUND_STATE_OPEN,
    Storage,
)

if TYPE_CHECKING:
    from endure.protocol.vertical import PublisherProjection

_DEFAULT_LIMIT = 50
_MAX_LIMIT = 200
# /health returns the unfinished-round COUNT plus this many sample ids — over a
# long soak the full list is unbounded and would bloat every probe.
_HEALTH_ROUNDS_SAMPLE = 10
# Policy B: one empty scored round can be a genuine quiet day, so /health only
# degrades once this many consecutive scored rounds carry zero submissions.
_EMPTY_SCORED_ROUNDS_HEALTH_THRESHOLD = 2
# A horizon coming due is resolved by the first budgeted tick after the due
# boundary, which can legitimately take minutes of archive work; with zero
# grace the 2026-09-09 00:08Z soak probe read a healthy midnight catch-up as
# degraded/503. One worst-case tick must elapse past due before "overdue"
# means a missed window. The validator supplies its configured
# health_tick_max_duration_seconds via runtime_health; this constant is only
# the fallback for runtimes that do not report one (mock/dev builds).
_OVERDUE_GRACE_SECONDS = 1800
_RUNTIME_COUNTER_KEYS = (
    "consecutive_universe_failures",
    "consecutive_resolution_failures",
    "consecutive_empty_scored_rounds",
)
logger = logging.getLogger(__name__)


def _utc_now() -> datetime:
    return datetime.now(UTC)


class RpcGateHealth(TypedDict):
    adaptive_rate: float
    degraded: bool
    rate_limited_total: int
    deferred_total: int
    abandoned_generations: int


type ArchiveCheck = Literal["passed", "unverified", "failed"]


class RuntimeHealth(TypedDict):
    """Validator-loop health surfaced under /health's ``runtime`` field.

    A dead loop, stale tick, nonzero tick/universe/resolution failures, two
    consecutive empty scored rounds, or a failed archive check returns a
    degraded 503 response.
    """

    process_started_at: NotRequired[str]
    process_uptime_seconds: NotRequired[int]
    validator_loop_alive: bool
    tick_stale: bool
    seconds_since_last_tick: float | None
    long_op_in_flight: NotRequired[bool]
    seconds_since_long_op_start: NotRequired[float | None]
    consecutive_tick_failures: int
    last_tick_ok: str | None
    last_tick_error: str | None
    consecutive_universe_failures: NotRequired[int]
    last_universe_error: str | None
    consecutive_resolution_failures: NotRequired[int]
    last_resolution_error: str | None
    archive_check: NotRequired[ArchiveCheck | None]
    consecutive_empty_scored_rounds: NotRequired[int]
    last_empty_scored_round: str | None
    last_set_weights_ok: NotRequired[str | None]
    consecutive_set_weights_failures: NotRequired[int]
    weight_emission_degraded: NotRequired[bool]
    emission_mode: NotRequired[str]
    emission_reason: NotRequired[str]
    emission_blocked_reason: NotRequired[str | None]
    emission_expected: NotRequired[bool]
    emission_burn_bps: NotRequired[int | None]
    emission_allocation: NotRequired[TreasuryAllocationReport]
    emission_next_eligible_block: NotRequired[int | None]
    emission_expected_seconds: NotRequired[float | None]
    emission_deadline_in_seconds: NotRequired[float | None]
    emission_submission_overdue: NotRequired[bool]
    emission_confirmation_deadline_block: NotRequired[int | None]
    last_confirmed_weights_at: NotRequired[str | None]
    open_weight_submissions: NotRequired[int]
    oldest_open_weight_submission_age_blocks: NotRequired[int | None]
    latest_unconfirmed_weight_submission_block: NotRequired[int | None]
    failed_weight_submissions_total: NotRequired[int]
    rpc_gate: NotRequired[RpcGateHealth]
    assessment_due_seconds: NotRequired[dict[int, int]]
    overdue_grace_seconds: NotRequired[int]


@dataclass(frozen=True, slots=True)
class PublicationIdentity:
    signer: Signer | None
    hotkey: str | None


_UNSIGNED_PUBLICATION_IDENTITY: Final = PublicationIdentity(None, None)


def _bounded(limit: int) -> int:
    return max(1, min(limit, _MAX_LIMIT))


def _schema_parameter_names(schema: object) -> list[str]:
    names: list[str] = []
    for spec in getattr(schema, "parameters", ()):
        name = getattr(spec, "name", None)
        if isinstance(name, str):
            names.append(name)
            continue
        output = getattr(spec, "output", None)
        output_value = getattr(output, "value", None)
        names.append(output_value if isinstance(output_value, str) else str(output))
    return names


def _schema_summary(entry: SchemaRegistryEntry) -> dict[str, object]:
    schema = entry.schema
    schema_id = getattr(schema, "schema_id", None)
    if not isinstance(schema_id, str):
        raise TypeError("registered schema must expose schema_id")
    context = getattr(schema, "context", None)
    benchmark = getattr(context, "benchmark", None)
    if benchmark is None:
        benchmark = getattr(context, "context_id", None)
    return {
        "schema_id": schema_id,
        "serving_status": entry.serving_status,
        "benchmark": benchmark,
        "horizons_seconds": list(entry.horizons_seconds),
        "parameters": _schema_parameter_names(schema),
    }


def _mean(values: list[Decimal]) -> Decimal:
    with localcontext(TR_CONTEXT):
        return sum(values, Decimal(0)) / Decimal(len(values))


def _assessment_leaderboard(
    storage: Storage,
    schema_id: str,
    active_coordinates: frozenset[AssessmentCoordinate] | None,
    payout: Payout | None,
    horizons: tuple[int, ...],
) -> list[dict[str, object]]:
    states = (
        state
        for state in storage.assessment_ema_states(schema_id)
        if active_coordinates is None or state.coordinate in active_coordinates
    )
    by_hotkey: dict[str, list[AssessmentEmaState]] = {}
    for state in states:
        by_hotkey.setdefault(state.miner_hotkey, []).append(state)
    blends = {
        hotkey: blended_score(
            hotkey_states,
            horizons=horizons,
            half_life_rounds=DEFAULT_PAYOUT_HALF_LIFE_ROUNDS,
        )
        for hotkey, hotkey_states in sorted(by_hotkey.items())
        if hotkey_states
    }
    # The validator's newest earned weights: registered hotkeys only,
    # identical forecasts pooled, before the vote withholds owner-coldkey
    # hotkeys and before the owner burn. Without them, the plain
    # normalization of the blends.
    weights = normalize_weights(blends) if payout is None else payout.weights
    pool_sizes = {} if payout is None else payout.pool_sizes
    ranked = sorted(blends, key=lambda hotkey: (-blends[hotkey], hotkey))
    return [
        {
            "rank": position,
            "miner_hotkey": hotkey,
            "blended_score": str(blends[hotkey]),
            "weight_share": str(weights.get(hotkey, Decimal(0))),
            "pool_size": pool_sizes.get(hotkey, 1),
            "horizon_emas": _assessment_horizon_emas(by_hotkey[hotkey]),
            "coordinate_emas": _assessment_ema_payloads(by_hotkey[hotkey]),
        }
        for position, hotkey in enumerate(ranked, start=1)
    ]


def _assessment_horizon_emas(states: list[AssessmentEmaState]) -> dict[str, str]:
    grouped: dict[int, list[Decimal]] = {}
    for state in states:
        grouped.setdefault(state.coordinate.horizon_value, []).append(state.ema)
    return {str(horizon): str(_mean(emas)) for horizon, emas in sorted(grouped.items())}


def _assessment_ema_payloads(
    states: list[AssessmentEmaState],
) -> list[dict[str, object]]:
    return [
        {
            "target_kind": state.coordinate.target_kind,
            "target_id": state.coordinate.target_id,
            "horizon_seconds": state.coordinate.horizon_value,
            "output": state.coordinate.output,
            "ema": str(state.ema),
            "resolved_rounds": state.resolved_rounds,
        }
        for state in sorted(states, key=lambda item: item.coordinate)
    ]


def _assessment_consensus_payload(row: AssessmentConsensusRow) -> dict[str, object]:
    return {
        "target_kind": row.coordinate.target_kind,
        "target_id": row.coordinate.target_id,
        "horizon_seconds": row.coordinate.horizon_value,
        "output": row.coordinate.output,
        "median": str(row.value),
        "mad": str(row.dispersion),
        "n_submitters": row.n_submitters,
    }


def _assessment_score_payload(row: AssessmentScoreHistoryRow) -> dict[str, object]:
    return {
        "miner_hotkey": row.miner_hotkey,
        "target_kind": row.coordinate.target_kind,
        "target_id": row.coordinate.target_id,
        "horizon_seconds": row.coordinate.horizon_value,
        "output": row.coordinate.output,
        "round_score": str(row.round_score),
        "ema_after": str(row.ema_after),
    }


def _assessment_target_payload(row: AssessmentRealizedTarget) -> dict[str, object]:
    return {
        "target_kind": row.coordinate.target_kind,
        "target_id": row.coordinate.target_id,
        "horizon_seconds": row.coordinate.horizon_value,
        "output": row.coordinate.output,
        "value": None if row.value is None else str(row.value),
        "status": row.status,
        "provider_payload_hash": row.provider_payload_hash,
    }


def _universe_payload(
    storage: Storage, schema_id: str, round_id: str
) -> dict[str, object]:
    snapshot = storage.universe_for(round_id, schema_id)
    if snapshot is None:
        raise HTTPException(status_code=404, detail="round has no universe")
    return {
        "round_id": round_id,
        "tickers": list(snapshot.tickers),
        "source_hash": snapshot.source_hash,
    }


def _round_meta_or_404(
    storage: Storage, schema_id: str, round_id: str
) -> dict[str, object]:
    meta = storage.round_meta(round_id, schema_id)
    if meta is None:
        raise HTTPException(status_code=404, detail="unknown round")
    return meta


def _embargo_lifted(meta: dict[str, object]) -> bool:
    if meta["state"] not in POST_EMBARGO_ROUND_STATES:
        return False
    available_raw = meta.get("publication_available_at")
    if not isinstance(available_raw, str):
        return False
    try:
        available_at = datetime.fromisoformat(available_raw)
    except ValueError:
        return False
    return available_at.tzinfo is not None and _utc_now() > available_at


def _ensure_embargo_lifted(meta: dict[str, object]) -> None:
    state = meta["state"]
    if state in POST_EMBARGO_ROUND_STATES:
        if _embargo_lifted(meta):
            return
        raise HTTPException(
            status_code=403,
            detail="round data remains embargoed until the next commit window closes",
        )
    if state == ROUND_STATE_OPEN:
        raise HTTPException(
            status_code=403,
            detail="round is still open — submissions and consensus are "
            "embargoed until the reveal window closes",
        )
    raise HTTPException(
        status_code=403,
        detail="round is not in a readable post-embargo state",
    )


def _register_core_routes(  # noqa: PLR0913 — explicit read API dependencies
    app: FastAPI,
    storage: Storage,
    schema_id: str,
    publisher: PublisherProjection,
    /,
    *,
    runtime_health: Callable[[], RuntimeHealth] | None,
    active_coordinates: frozenset[AssessmentCoordinate] | None,
    payout: Callable[[], Payout | None] | None,
) -> None:
    @app.get("/live")
    async def live() -> dict[str, str]:
        # Runs on the event loop, not the 40-token worker pool shared with
        # /health and the public read endpoints: blocked /health requests
        # can never starve the container healthcheck. Keep it trivial: no
        # database, no lock, no await on anything that can block.
        return {"status": "live"}

    @app.get("/health")
    def health(response: Response) -> dict[str, object]:
        unfinished = storage.unfinished_rounds(schema_id)
        runtime = None if runtime_health is None else runtime_health()
        payload: dict[str, object] = {
            "status": "ok",
            "schema_id": schema_id,
            "version": __version__,
            "protocol_version_key": CURRENT_VERSION_KEY,
            **runtime_identity(),
            "unfinished_round_count": len(unfinished),
            "unfinished_rounds": unfinished[:_HEALTH_ROUNDS_SAMPLE],
        }
        degraded = False
        if publisher == "risk":
            round_resolution = assessment_round_resolution_health(
                storage.unfinished_assessment_resolution_progress(schema_id),
                RISK_HORIZONS,
                now=_utc_now(),
                sample_limit=_HEALTH_ROUNDS_SAMPLE,
                due_seconds=(
                    None if runtime is None else runtime.get("assessment_due_seconds")
                ),
                overdue_grace_seconds=(
                    _OVERDUE_GRACE_SECONDS
                    if runtime is None
                    else runtime.get("overdue_grace_seconds", _OVERDUE_GRACE_SECONDS)
                ),
            )
            payload["round_resolution"] = round_resolution
            degraded = round_resolution["overdue_round_count"] > 0
        if runtime is not None:
            payload["runtime"] = runtime
            missing_counter_keys = [
                key for key in _RUNTIME_COUNTER_KEYS if key not in runtime
            ]
            if missing_counter_keys:
                logger.warning(
                    "runtime health payload omitted counters: %s",
                    ", ".join(missing_counter_keys),
                )
            rpc_gate = runtime.get("rpc_gate")
            rpc_degraded = rpc_gate is not None and rpc_gate["degraded"]
            degraded = degraded or (
                not runtime["validator_loop_alive"]
                or runtime["tick_stale"]
                or runtime["consecutive_tick_failures"] > 0
                or runtime.get("consecutive_universe_failures", 0) > 0
                or runtime.get("consecutive_resolution_failures", 0) > 0
                or runtime.get("archive_check") == "failed"
                or runtime.get("consecutive_empty_scored_rounds", 0)
                >= _EMPTY_SCORED_ROUNDS_HEALTH_THRESHOLD
                or runtime.get("consecutive_set_weights_failures", 0) > 0
                or runtime.get("weight_emission_degraded", False)
                or rpc_degraded
            )
        if degraded:
            payload["status"] = "degraded"
            response.status_code = 503
        return payload

    @app.get("/schemas")
    def schemas() -> list[dict[str, object]]:
        registry = default_registry()
        payload: list[dict[str, object]] = []
        for registered_id in registry.schema_ids():
            entry = registry.get(registered_id)
            payload.append(_schema_summary(entry))
        return payload

    @app.get("/rounds")
    def rounds_index(
        state: str | None = None,
        limit: int = _DEFAULT_LIMIT,
        before: str | None = None,
    ) -> list[dict[str, object]]:
        return storage.list_rounds(
            schema_id, state=state, limit=_bounded(limit), before=before
        )

    @app.get("/miners")
    def miners_leaderboard() -> list[dict[str, object]]:
        current = None if payout is None else payout()
        if payout is not None and current is None:
            # Until the validator has computed its weights (at startup, or
            # while it cannot read a pool tie seed), the plain normalization
            # would misreport what it pays.
            raise HTTPException(
                status_code=503, detail="validator weights not computed yet"
            )
        return _assessment_leaderboard(
            storage,
            schema_id,
            active_coordinates,
            current,
            RISK_HORIZONS if publisher == "risk" else (),
        )

    @app.get("/rounds/{round_id}")
    def round_meta(round_id: str) -> dict[str, object]:
        meta = _round_meta_or_404(storage, schema_id, round_id)
        if not _embargo_lifted(meta):
            # Keep windows and frozen inputs readable for miners, but do not
            # disclose reveal participation while miners can still adapt their
            # decision to reveal or abort.
            meta = {**meta, "accepted_submissions": None}
        return meta

    @app.get("/rounds/{round_id}/universe")
    def universe(round_id: str) -> dict[str, object]:
        # Deliberately NOT embargoed: the frozen universe is round input
        # miners need during the commit window, not submission data.
        _round_meta_or_404(storage, schema_id, round_id)
        return _universe_payload(storage, schema_id, round_id)


def _register_round_data_routes(
    app: FastAPI,
    storage: Storage,
    schema_id: str,
) -> None:
    @app.get("/rounds/{round_id}/scores")
    def round_scores(round_id: str) -> list[dict[str, object]]:
        meta = _round_meta_or_404(storage, schema_id, round_id)
        _ensure_embargo_lifted(meta)
        return [
            _assessment_score_payload(row)
            for row in storage.assessment_score_history_for_round(round_id, schema_id)
        ]

    @app.get("/rounds/{round_id}/consensus")
    def consensus(round_id: str) -> list[dict[str, object]]:
        meta = _round_meta_or_404(storage, schema_id, round_id)
        _ensure_embargo_lifted(meta)
        return [
            _assessment_consensus_payload(row)
            for row in storage.assessment_consensus_for(round_id, schema_id)
        ]

    @app.get("/rounds/{round_id}/submissions")
    def submissions(
        round_id: str, limit: int = _DEFAULT_LIMIT, offset: int = 0
    ) -> dict[str, object]:
        meta = _round_meta_or_404(storage, schema_id, round_id)
        _ensure_embargo_lifted(meta)
        bounded = _bounded(limit)
        page_offset = max(0, offset)
        # Fetch one past the page to learn has_more without a count query — a
        # round can carry one accepted bundle per registered miner, so the full
        # set is bounded but must still be paged and capped.
        rows = storage.accepted_bundles(
            round_id, schema_id, limit=bounded + 1, offset=page_offset
        )
        return {
            "round_id": round_id,
            "limit": bounded,
            "offset": page_offset,
            "has_more": len(rows) > bounded,
            "submissions": [
                {"miner_hotkey": hotkey, "bundle": json.loads(bundle_json)}
                for hotkey, bundle_json in rows[:bounded]
            ],
        }

    @app.get("/rounds/{round_id}/outcomes")
    def outcomes(round_id: str) -> list[dict[str, object]]:
        meta = _round_meta_or_404(storage, schema_id, round_id)
        _ensure_embargo_lifted(meta)
        return [
            _assessment_target_payload(row)
            for row in storage.assessment_realized_targets_for(round_id, schema_id)
        ]

    @app.get("/miners/{hotkey}/scores")
    def miner_scores(hotkey: str) -> dict[str, object]:
        states = [
            state
            for state in storage.assessment_ema_states(schema_id)
            if state.miner_hotkey == hotkey
        ]
        if not states:
            raise HTTPException(status_code=404, detail="unknown miner")
        return {
            "miner_hotkey": hotkey,
            "emas": _assessment_ema_payloads(states),
        }


def _register_risk_routes(
    app: FastAPI,
    storage: Storage,
    publication_identity: PublicationIdentity,
) -> None:
    @app.get("/risk/v1/subnets")
    def risk_subnets() -> dict[str, object]:
        return build_signed_risk_feed(
            storage,
            signer=publication_identity.signer,
            signed_by=publication_identity.hotkey,
            now=_utc_now(),
        )


def build_app(  # noqa: PLR0913 — explicit read API dependencies
    *,
    storage: Storage,
    schema_id: str,
    publisher: PublisherProjection,
    runtime_health: Callable[[], RuntimeHealth] | None = None,
    active_coordinates: frozenset[AssessmentCoordinate] | None = None,
    publication_identity: PublicationIdentity = _UNSIGNED_PUBLICATION_IDENTITY,
    payout: Callable[[], Payout | None] | None = None,
) -> FastAPI:
    app = FastAPI(title="Endure Alpha Risk validator read API", version=__version__)
    # Read-only public API: permissive CORS so browser dashboards can call it.
    # allow_headers="*" so a preflight for custom request headers succeeds.
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_methods=["GET"],
        allow_headers=["*"],
    )
    _register_core_routes(
        app,
        storage,
        schema_id,
        publisher,
        runtime_health=runtime_health,
        active_coordinates=active_coordinates,
        payout=payout,
    )
    _register_round_data_routes(app, storage, schema_id)
    _register_risk_routes(app, storage, publication_identity)
    return app
