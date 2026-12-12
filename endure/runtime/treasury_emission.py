"""Three-way target allocation for the treasury protocol lease."""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal, localcontext
from typing import Literal, TypedDict

from endure.runtime.treasury_config import (
    TreasuryDestination,
    TreasuryRecord,
    TreasuryShares,
    TreasurySnapshotError,
    owner_controls_hotkey,
    treasury_uid,
)
from endure.scoring.context import TR_CONTEXT
from endure.scoring.emission_policy import (
    FULL_BURN_BPS,
    ChainSnapshot,
    EmissionBlocked,
    EmissionPlan,
    OwnerState,
    OwnerVoteRecipient,
)
from endure.scoring.weight_processing import (
    chain_weight_vector,
    emission_candidate,
    normalize_scores,
)

type TreasuryBlockReason = Literal[
    "treasury_config_unavailable", "treasury_snapshot_inconsistent"
]


class TreasuryEmissionBlocked(RuntimeError):
    def __init__(self, reason: TreasuryBlockReason, detail: str) -> None:
        super().__init__(detail)
        self.reason: TreasuryBlockReason = reason


@dataclass(frozen=True, slots=True)
class TreasuryRoute:
    uid: int
    destination: TreasuryDestination


class TreasuryAllocationReport(TypedDict):
    source: str
    config_status: str
    finalized_config_block: int | None
    treasury_hotkey: str | None
    earned_bps: int
    burn_bps: int
    treasury_bps: int
    encoded_earned_u16: int
    encoded_burn_u16: int
    encoded_treasury_u16: int
    requested_earned_bps: int | None
    requested_burn_bps: int | None
    requested_treasury_bps: int | None


@dataclass(frozen=True, slots=True, kw_only=True)
class TreasuryEmissionPlan(EmissionPlan):
    shares: TreasuryShares
    config_status: str
    finalized_config_block: int | None
    route: TreasuryRoute | None = None
    requested: TreasuryShares | None = None

    def report(self, encoded: Sequence[tuple[int, int]]) -> TreasuryAllocationReport:
        owner_uid = None if self.recipient is None else self.recipient.uid
        by_uid = dict(encoded)
        burn = 0 if owner_uid is None else by_uid.get(owner_uid, 0)
        treasury = 0 if self.route is None else by_uid.get(self.route.uid, 0)
        return TreasuryAllocationReport(
            source="channel" if self.config_status == "active" else "legacy",
            config_status=self.config_status,
            finalized_config_block=self.finalized_config_block,
            treasury_hotkey=None
            if self.route is None
            else self.route.destination.hotkey,
            earned_bps=self.shares.earned_bps,
            burn_bps=self.shares.burn_bps,
            treasury_bps=self.shares.treasury_bps,
            encoded_earned_u16=sum(by_uid.values()) - burn - treasury,
            encoded_burn_u16=burn,
            encoded_treasury_u16=treasury,
            requested_earned_bps=None
            if self.requested is None
            else self.requested.earned_bps,
            requested_burn_bps=None
            if self.requested is None
            else self.requested.burn_bps,
            requested_treasury_bps=None
            if self.requested is None
            else self.requested.treasury_bps,
        )


def _legacy(
    legacy: EmissionPlan,
    status: str,
    block: int | None,
    *,
    requested: TreasuryShares | None = None,
) -> TreasuryEmissionPlan:
    burn = legacy.burn_bps if legacy.burn_bps is not None else FULL_BURN_BPS
    return TreasuryEmissionPlan(
        legacy.due,
        legacy.permit,
        legacy.next_eligible_block,
        legacy.weights,
        legacy.recipient,
        burn_bps=legacy.burn_bps,
        groups=legacy.groups,
        shares=TreasuryShares(FULL_BURN_BPS - burn, 0),
        config_status=status,
        finalized_config_block=block,
        requested=requested,
    )


@dataclass(frozen=True, slots=True)
class TreasuryVoteInputs:
    head: ChainSnapshot
    local_hotkeys: Sequence[str]
    scores: Sequence[Decimal]
    validator_uid: int
    blended_scores: Mapping[str, Decimal]

    def eligible_scores(self, owner: OwnerVoteRecipient) -> tuple[Decimal, ...]:
        if not 0 <= owner.uid < len(self.scores):
            raise EmissionBlocked(
                "owner_snapshot_inconsistent", "Owner UID is outside the score vector"
            )
        if len(self.scores) != len(self.local_hotkeys):
            raise EmissionBlocked(
                "chain_snapshot_inconsistent",
                "Scores do not match the voting metagraph",
            )
        return tuple(
            Decimal(0) if uid in owner.withheld or uid == self.validator_uid else score
            for uid, score in enumerate(self.scores)
        )


def allocate_treasury_vote(
    legacy: EmissionPlan, vote: TreasuryVoteInputs, record: TreasuryRecord | None
) -> TreasuryEmissionPlan:
    """Keep the existing score vector and move only the target allocations."""
    plan = _allocate_treasury_vote(legacy, vote, record)
    if plan.config_status != "active" and plan.shares.earned_bps > 0:
        _require_known_custody(
            vote.head.coldkeys,
            _fallback_earned_uids(plan, _encode_vote(plan), vote.validator_uid),
        )
    return plan


def _allocate_treasury_vote(
    legacy: EmissionPlan, vote: TreasuryVoteInputs, record: TreasuryRecord | None
) -> TreasuryEmissionPlan:
    owner = legacy.recipient
    if owner is None or record is None:
        return _legacy(legacy, "no_eligible_scores", None)
    block = record.snapshot.block
    config = record.config
    if (record.snapshot.owner_hotkey, record.snapshot.owner_coldkey) != (
        owner.hotkey,
        owner.owner_coldkey,
    ) or (config is not None and not owner_controls_hotkey(vote.head)):
        return _legacy(legacy, "owner_changed", block)
    if config is None:
        return _legacy(legacy, record.status, block)
    earned = normalize_scores(vote.eligible_scores(owner))
    if not any(earned):
        return _legacy(legacy, "no_eligible_scores", block)
    route = None
    if config.destination is not None:
        route = _resolve_route(vote, record, config.destination)
        if route is None:
            return _legacy(legacy, "recipient_ineligible", block)

    _require_known_custody(
        vote.head.coldkeys, (uid for uid, score in enumerate(earned) if score > 0)
    )
    shares = config.shares
    with localcontext(TR_CONTEXT):
        earned_share = Decimal(shares.earned_bps) / FULL_BURN_BPS
        weights = [earned_share * weight for weight in earned]
        weights[owner.uid] = Decimal(shares.burn_bps) / FULL_BURN_BPS
        if route is not None:
            weights[route.uid] = Decimal(shares.treasury_bps) / FULL_BURN_BPS
    groups = legacy.groups
    if route is not None:
        groups = tuple(
            tuple(uid for uid in group if uid != route.uid) for group in groups
        )
    proposed = TreasuryEmissionPlan(
        legacy.due,
        legacy.permit,
        legacy.next_eligible_block,
        tuple(weights),
        owner._replace(burn_bps=shares.burn_bps),
        burn_bps=shares.burn_bps,
        groups=groups,
        shares=shares,
        config_status="active",
        finalized_config_block=block,
        route=route,
    )
    return (
        proposed
        if _keeps_positive_buckets(proposed)
        else _legacy(legacy, "unencodable", block, requested=shares)
    )


def _keeps_positive_buckets(plan: TreasuryEmissionPlan) -> bool:
    return _missing_bucket(plan.report(_encode_vote(plan))) is None


def _encode_vote(plan: TreasuryEmissionPlan) -> tuple[tuple[int, int], ...]:
    raw = emission_candidate(plan.weights)
    if raw is None:
        return ()
    # The owner-vote guard requires these limits again before broadcast.
    vector = chain_weight_vector(
        raw,
        uids=range(len(raw)),
        metagraph_size=len(raw),
        min_allowed_weights=1,
        max_weight_limit=Decimal(1),
        groups=plan.groups,
    )
    return tuple(zip(vector.uint_uids, vector.uint_weights, strict=True))


def _fallback_earned_uids(
    plan: TreasuryEmissionPlan, encoded: Sequence[tuple[int, int]], validator_uid: int
) -> Iterable[int]:
    owner_uid = None if plan.recipient is None else plan.recipient.uid
    return (
        uid
        for uid, weight in encoded
        if weight > 0 and uid not in (owner_uid, validator_uid)
    )


def _resolve_route(
    vote: TreasuryVoteInputs,
    record: TreasuryRecord,
    destination: TreasuryDestination,
) -> TreasuryRoute | None:
    uid = treasury_uid(record.snapshot, destination)
    if (
        uid is None
        # Yuma masks a validator's weight on itself: routing there pays no one.
        or uid == vote.validator_uid
        or record.recipient_voted is not False
        or treasury_uid(vote.head, destination) != uid
        or uid >= len(vote.local_hotkeys)
        or vote.local_hotkeys[uid] != destination.hotkey
        or vote.local_hotkeys.count(destination.hotkey) != 1
        or vote.blended_scores.get(destination.hotkey, Decimal(0)) > 0
        or vote.scores[uid] > 0
    ):
        return None
    return TreasuryRoute(uid, destination)


def recheck_treasury_vote(
    plan: TreasuryEmissionPlan,
    state: OwnerState | None,
    encoded: Sequence[tuple[int, int]],
    *,
    validator_uid: int,
) -> TreasuryAllocationReport:
    """Reject treasury identity changes and allocations that encoding erased."""
    report = plan.report(encoded)
    if plan.config_status != "active":
        if state is not None:
            _require_known_custody(
                state.coldkeys, _fallback_earned_uids(plan, encoded, validator_uid)
            )
        return report
    if state is None or not owner_controls_hotkey(state):
        raise EmissionBlocked(
            "owner_snapshot_inconsistent",
            "Treasury authorizer changed before submission",
        )
    _require_known_custody(
        state.coldkeys, (uid for uid, weight in encoded if weight > 0)
    )
    if plan.route is not None and plan.route.uid == validator_uid:
        raise EmissionBlocked(
            "owner_vote_vector_invalid",
            "Treasury recipient is the emitting validator",
        )
    if (
        plan.route is not None
        and treasury_uid(state, plan.route.destination) != plan.route.uid
    ):
        raise EmissionBlocked(
            "chain_snapshot_inconsistent",
            "Treasury recipient changed before submission",
        )
    total = sum(weight for _, weight in encoded)
    if _missing_bucket(report) is not None:
        raise EmissionBlocked(
            "owner_vote_vector_invalid",
            "Encoded vote lost a positive allocation bucket",
        )
    for target, units in _buckets(report):
        if 2 * abs(FULL_BURN_BPS * units - target * total) > FULL_BURN_BPS * (
            len(state.hotkeys) + 1
        ):
            raise EmissionBlocked(
                "owner_vote_vector_invalid",
                "Encoded allocation differs from target beyond u16 rounding",
            )
    return report


def _require_known_custody(coldkeys: Sequence[str], uids: Iterable[int]) -> None:
    for uid in uids:
        if (
            not 0 <= uid < len(coldkeys)
            or not isinstance(coldkeys[uid], str)
            or not coldkeys[uid].strip()
        ):
            raise TreasurySnapshotError(
                f"missing custody evidence for treasury vote UID {uid}"
            )


def _buckets(report: TreasuryAllocationReport) -> tuple[tuple[int, int], ...]:
    return (
        (report["earned_bps"], report["encoded_earned_u16"]),
        (report["burn_bps"], report["encoded_burn_u16"]),
        (report["treasury_bps"], report["encoded_treasury_u16"]),
    )


def _missing_bucket(report: TreasuryAllocationReport) -> tuple[int, int] | None:
    return next(
        (
            (target, units)
            for target, units in _buckets(report)
            if (target > 0) != (units > 0)
        ),
        None,
    )
