"""Check one operator-captured treasury rehearsal manifest, offline."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Annotated, Final, Literal

from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    JsonValue,
    StringConstraints,
    ValidationError,
)
from scalecodec.utils.ss58 import ss58_encode

from endure.protocol.consensus_policy import MAINNET_GENESIS_HASH, TESTNET_GENESIS_HASH
from endure.protocol.version_contract import CURRENT_VERSION_DIGEST, CURRENT_VERSION_KEY
from endure.protocol.weight_intent import (
    WeightIntentPayload,
    canonical_weight_intent_hash,
)
from endure.runtime.treasury_release import TREASURY_TESTNET_NETUID

BPS: Final = 10_000
MAX_WEIGHT: Final = 65_535
REHEARSAL_KEY: Final = 2046
ZERO_HASH: Final = "0x" + "00" * 32
# Share-pool values floor on each conversion; a few rao, never an epoch's pay.
STAKE_ROUNDING_RAO: Final = 1_000
CAVEAT: Final = (
    "Operator-captured evidence only; not RPC/finality or artifact attestation, "
    "proof of evidence completeness, or proof of payout causality."
)

type U64 = Annotated[int, Field(ge=0, le=2**64 - 1)]
type U32 = Annotated[int, Field(ge=0, le=2**32 - 1)]
type U16 = Annotated[int, Field(ge=0, le=MAX_WEIGHT)]
type Hex32 = Annotated[str, Field(pattern=r"^0x[0-9a-f]{64}$")]
type GitSHA = Annotated[str, Field(pattern=r"^[0-9a-f]{40}$")]
type ContentRevision = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
type ImageDigest = Annotated[str, Field(pattern=r"^sha256:[0-9a-f]{64}$")]
type Label = Annotated[str, StringConstraints(min_length=1, strip_whitespace=True)]
type Split = tuple[U16, U16, U16]
type Buckets = tuple[int, int, int]
type Phase = Literal[
    "baseline", "route_9800", "route_8000", "route_permitted", "post_drain"
]
type Mode = Literal["direct", "cr4"]
type Positive = Annotated[int, Field(gt=0, le=2**64 - 1)]
SPLITS: Final[Mapping[Phase, Split]] = {
    "baseline": (200, 9800, 0),
    "route_9800": (200, 0, 9800),
    "route_8000": (200, 1800, 8000),
    "route_permitted": (200, 1800, 8000),
    "post_drain": (200, 9800, 0),
}


class EvidenceError(ValueError):
    """The captured facts fail a cross-field rehearsal invariant."""


def require(condition: bool, message: str) -> None:
    if not condition:
        raise EvidenceError(message)


def _strict_bool(value: JsonValue) -> bool:
    if isinstance(value, bool):
        return value
    raise EvidenceError("expected a JSON boolean")


type ObservedTrue = Annotated[Literal[True], BeforeValidator(_strict_bool)]
type Observed = Annotated[bool, BeforeValidator(_strict_bool)]


class Evidence(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)


class Expected(Evidence):
    source_sha: GitSHA
    image_digest: ImageDigest
    content_revision: ContentRevision
    treasury_hotkey: Hex32
    custody_owner: Hex32
    local_genesis: Hex32 | None = None


class Chain(Evidence):
    genesis_hash: Hex32
    spec_name: Label
    spec_version: U32
    netuid: U16


class Block(Evidence):
    height: U32
    hash: Hex32
    hash_at_height: Hex32
    chain: Chain
    finalized: ObservedTrue


class Candidate(Evidence):
    """Observed process-start identity, from the running container and contract."""

    process_instance: Label
    hotkey: Hex32
    source_revision: GitSHA
    image_digest: ImageDigest
    content_revision: ContentRevision
    protocol_digest: Hex32
    version_key: U64


class Position(Evidence):
    netuid: U16
    hotkey: Hex32
    coldkey: Hex32


class AlphaSample(Evidence):
    block: U32
    position: Position
    registered_coldkey: Hex32
    balance_alpha_rao: U64


class AutoStake(Evidence):
    """Normalized finalized AutoStakeAdded event for the treasury's incentive."""

    block: U32
    event_index: U32
    netuid: U16
    destination: Hex32
    hotkey: Hex32
    owner: Hex32
    incentive_alpha_rao: Positive


class Payout(Evidence):
    """The treasury's AutoStakeAdded events found at the window's epoch block.

    Every window records the scan; an unpaid window records no event.
    """

    block: U32
    events: Annotated[tuple[AutoStake, ...], Field(max_length=1)]


class RecipientState(Evidence):
    """Treasury UID facts at the finalized block the window's policy was read at.

    One LastUpdate and weight-row length per mechanism; queued commits count
    CR2 and CR4 entries for the treasury hotkey across mechanisms.
    """

    block: U32
    uid: U16
    validator_permit: Observed
    stake_alpha_rao: U64
    block_at_registration: U32
    last_update_blocks: Annotated[tuple[U64, ...], Field(min_length=1, max_length=16)]
    weight_row_entries: Annotated[tuple[U16, ...], Field(min_length=1, max_length=16)]
    queued_commits: U32


class OutsideStake(Evidence):
    """Normalized finalized StakeAdded event onto the treasury hotkey."""

    block: U32
    event_index: U32
    coldkey: Hex32
    hotkey: Hex32
    netuid: U16
    alpha_rao: Positive


class Registration(Evidence):
    uid: U16
    hotkey: Hex32


class Policy(Evidence):
    """Normalized mechanism-0/channel-228 read at block, plus legacy commitment."""

    block: U32
    channel: Literal["absent", "active", "revoke"]
    owner: Registration
    owner_coldkey: Hex32
    reserve_payer: Hex32 | None
    legacy_burn_bps: Annotated[int, Field(ge=0, le=BPS)]
    routed_split_bps: Split | None
    recipient: Position | None


class Target(Evidence):
    uid: U16
    weight: U16


class VoterRow(Registration):
    """Optional outside observation; no candidate policy or timing implications."""

    targets: tuple[Target, ...] | None = None
    last_update_block: U32 | None = None
    version_key: U64 | None = None
    raw_stake: U64 | None = None
    effective_stake: U64 | None = None


class Reveal(Evidence):
    """Normalized finalized TimelockedWeightsRevealed event."""

    block: U32
    event_index: U32
    hotkey: Hex32
    netuid: U16


class Submission(Evidence):
    mode: Mode
    block: U32
    extrinsic_index: U32
    extrinsic_hash: Hex32
    hotkey: Hex32
    netuid: U16
    version_key: U64
    success: ObservedTrue
    reveal: Reveal | None = None


class CandidateRow(Registration):
    """Finalized epoch row and its confirmed intent and originating submission."""

    process_instance: Label
    intent_hash: Annotated[str, Field(pattern=rf"^{REHEARSAL_KEY}:[0-9a-f]{{64}}$")]
    submission: Submission
    observed_block: U32
    applied_block: U32
    targets: tuple[Target, ...]
    raw_stake: Annotated[int, Field(gt=0, le=2**64 - 1)]
    effective_stake: Annotated[int, Field(gt=0, le=2**64 - 1)]
    treasury_pre_clip: U64
    treasury_post_clip: U64


class Window(Evidence):
    phase: Phase
    policy: Policy
    start_block: U32
    epoch_block: U32
    end_block: U32
    registered_uid_count: Annotated[int, Field(ge=1, le=2**16)]
    registrations: tuple[Registration, ...]
    treasury_uid: U16
    applied_split_bps: Split
    candidate_row: CandidateRow
    outside_rows: tuple[VoterRow, ...] = ()
    recipient_state: RecipientState
    before: AlphaSample
    after: AlphaSample
    payout: Payout


class Revoke(Evidence):
    policy: Policy
    event_index: U32


class Drain(Evidence):
    """Finalized rollover with no outstanding pre-revoke candidate reveals."""

    last_pre_revoke_reveal_block: U32 | None
    rollover_block: U32
    pending_pre_revoke_reveals: Annotated[int, Field(ge=0, le=0)]


class Manifest(Evidence):
    schema_version: Annotated[int, Field(ge=4, le=4)]
    chain: Chain
    blocks: tuple[Block, ...]
    candidate: Candidate
    # The designated recipient, and custody's stake on the owner validator.
    position: Position
    stake_position: Position
    windows: tuple[Window, Window, Window, Window, Window]
    outside_stake: OutsideStake
    revoke: Revoke
    drain: Drain


class WindowReport(Evidence):
    phase: Phase
    candidate_row: CandidateRow
    encoded_buckets: Buckets
    recipient_permit: bool
    payout: Payout
    stake_growth_alpha_rao: int
    outside_observed_buckets: tuple[Buckets | None, ...]


class Report(Evidence):
    records_testnet_cr4: bool
    candidate: Candidate
    windows: tuple[WindowReport, ...]


def _pins(manifest: Manifest) -> set[int]:
    heights: set[int] = set()
    hashes = {manifest.chain.genesis_hash, ZERO_HASH}
    previous = 0
    for block in manifest.blocks:
        require(
            block.chain == manifest.chain,
            f"block {block.height}: chain/spec/netuid mismatch",
        )
        require(block.height > previous, "block anchors must be strictly increasing")
        require(
            block.hash == block.hash_at_height,
            f"block {block.height}: hash lookup mismatch",
        )
        require(
            block.hash not in hashes, f"block {block.height}: repeated or invalid hash"
        )
        previous = block.height
        heights.add(block.height)
        hashes.add(block.hash)
    return heights


def _check_policy(
    policy: Policy, position: Position, routed_split: Split | None
) -> None:
    require(
        policy.owner_coldkey != position.coldkey,
        "policy: subnet owner is treasury custodian",
    )
    require(policy.owner.hotkey != position.hotkey, "policy: owner is treasury hotkey")
    payer = None if policy.channel == "absent" else policy.owner_coldkey
    require(policy.reserve_payer == payer, "policy: reserve payer mismatch")
    require(
        policy.legacy_burn_bps == SPLITS["baseline"][1],
        "policy: wrong legacy burn commitment",
    )
    require(
        policy.routed_split_bps == routed_split, "policy: wrong finalized policy split"
    )
    require(
        policy.recipient == (position if routed_split else None),
        "policy: recipient mismatch",
    )


def _anchors(window: Window) -> tuple[int, int, int, int]:
    return window.policy.block, window.start_block, window.epoch_block, window.end_block


def _check_timeline(manifest: Manifest) -> None:
    baseline, first, second, permitted, post = manifest.windows
    revoke = manifest.revoke.policy.block
    drain = manifest.drain
    order = [
        *(block for w in (baseline, first, second) for block in _anchors(w)),
        manifest.outside_stake.block,
        *_anchors(permitted),
        revoke,
        *(
            (drain.last_pre_revoke_reveal_block,)
            if drain.last_pre_revoke_reveal_block is not None
            else ()
        ),
        drain.rollover_block,
        post.start_block,
        post.epoch_block,
        post.end_block,
    ]
    require(
        all(a < b for a, b in zip(order, order[1:], strict=False)),
        "phase, outside stake, revoke, drain or epoch anchors out of order",
    )
    require(
        drain.rollover_block <= post.policy.block < post.start_block,
        "post_drain: policy read must follow drain and precede the window",
    )
    referenced = {*order, post.policy.block}
    for w in manifest.windows:
        row = w.candidate_row
        referenced.update((row.submission.block, row.applied_block))
        if row.submission.reveal is not None:
            referenced.add(row.submission.reveal.block)
    missing = referenced - _pins(manifest)
    require(not missing, f"missing finalized block pins: {sorted(missing)}")


def _buckets(
    targets: tuple[Target, ...], window: Window, registry: Mapping[int, str]
) -> Buckets:
    by_uid = {t.uid: t.weight for t in targets}
    require(len(by_uid) == len(targets), f"{window.phase}: duplicate target UID")
    require(
        by_uid.keys() <= registry.keys(),
        f"{window.phase}: target UID missing from registrations",
    )
    burn = by_uid.get(window.policy.owner.uid, 0)
    treasury = by_uid.get(window.treasury_uid, 0)
    return sum(by_uid.values()) - burn - treasury, burn, treasury


def _check_receipt(window: Window, manifest: Manifest) -> None:
    row = window.candidate_row
    submission = row.submission
    candidate = manifest.candidate
    require(
        row.hotkey == candidate.hotkey
        and row.process_instance == candidate.process_instance,
        f"{window.phase}: wrong candidate hotkey or process instance",
    )
    require(
        (submission.hotkey, submission.netuid, submission.version_key)
        == (row.hotkey, manifest.chain.netuid, candidate.version_key),
        f"{window.phase}: submission identity mismatch",
    )
    fresh_after = window.policy.block
    if window.phase == "post_drain":
        fresh_after = (
            manifest.drain.last_pre_revoke_reveal_block or manifest.revoke.policy.block
        )
        require(
            row.applied_block <= manifest.drain.rollover_block,
            "post_drain: candidate replacement not active at rollover",
        )
    require(
        fresh_after < submission.block <= row.applied_block <= window.start_block
        and row.observed_block == window.epoch_block,
        f"{window.phase}: stale or out-of-window candidate row",
    )
    require(
        submission.extrinsic_hash != ZERO_HASH,
        f"{window.phase}: invalid submission hash",
    )
    reveal = submission.reveal
    if submission.mode == "cr4":
        require(
            reveal is not None
            and (reveal.block, reveal.hotkey, reveal.netuid)
            == (row.applied_block, row.hotkey, submission.netuid)
            and submission.block < row.applied_block,
            f"{window.phase}: missing or mismatched finalized CR4 reveal",
        )
    else:
        require(
            reveal is None and submission.block == row.applied_block,
            f"{window.phase}: direct submission must install the row without a reveal",
        )


def _check_window(window: Window, manifest: Manifest) -> WindowReport:
    phase, row = window.phase, window.candidate_row
    split = SPLITS[phase]
    active = split[2] > 0
    _check_policy(window.policy, manifest.position, split if active else None)
    require(window.applied_split_bps == split, f"{phase}: wrong prepared split")

    registry = {r.uid: r.hotkey for r in window.registrations}
    require(
        len(registry) == len(window.registrations) == len(set(registry.values())),
        f"{phase}: duplicate registration UID or hotkey",
    )
    require(
        all(uid < window.registered_uid_count for uid in registry),
        f"{phase}: registration UID out of range",
    )
    require(
        len(registry) == window.registered_uid_count,
        f"{phase}: incomplete finalized registration snapshot",
    )
    owner = window.policy.owner
    require(
        registry.get(owner.uid) == owner.hotkey
        and registry.get(window.treasury_uid) == manifest.position.hotkey,
        f"{phase}: owner or treasury UID/hotkey mismatch",
    )
    voters = (row, *window.outside_rows)
    require(
        len({v.uid for v in voters}) == len(voters)
        and all(registry.get(v.uid) == v.hotkey for v in voters),
        f"{phase}: duplicate or unregistered voter",
    )

    # Yuma keeps a validator's weight on its own UID only for the subnet
    # owner, so an owner-validator candidate burns through its own UID. The
    # owner UID is never the treasury UID, so that weight counts only as burn.
    owner_burn = row.uid == owner.uid and split[1] > 0
    require(
        not active
        or owner_burn
        or not any(t.uid == row.uid and t.weight for t in row.targets),
        f"{phase}: active candidate row contains self-weight",
    )
    buckets = _buckets(row.targets, window, registry)
    require(
        max((t.weight for t in row.targets), default=0) == MAX_WEIGHT,
        f"{phase}: candidate row is not max-scaled to 65535",
    )
    require(
        tuple(map(bool, buckets)) == tuple(map(bool, split)),
        f"{phase}: candidate row does not reflect prepared buckets",
    )
    total = sum(buckets)
    require(
        all(
            2 * abs(BPS * units - target * total) <= BPS * (len(registry) + 1)
            for units, target in zip(buckets, split, strict=True)
        ),
        f"{phase}: encoded split exceeds u16 rounding tolerance",
    )
    _check_receipt(window, manifest)
    intent = WeightIntentPayload(
        protocol_version_key=row.submission.version_key,
        chain_identity=manifest.chain.genesis_hash,
        netuid=row.submission.netuid,
        validator_uid=row.uid,
        validator_hotkey=ss58_encode(row.hotkey[2:], 42),
        targets=tuple(
            (t.uid, ss58_encode(registry[t.uid][2:], 42), t.weight) for t in row.targets
        ),
    )
    require(
        row.intent_hash == canonical_weight_intent_hash(intent),
        f"{phase}: finalized row does not match the confirmed intent hash",
    )

    for sample, block in (
        (window.before, window.start_block),
        (window.after, window.end_block),
    ):
        require(
            sample.block == block
            and sample.position == manifest.stake_position
            and sample.registered_coldkey == window.policy.owner_coldkey,
            f"{phase}: wrong owner-validator stake position or endpoint block",
        )
    growth = window.after.balance_alpha_rao - window.before.balance_alpha_rao
    _check_payout(window, manifest, active, growth)
    _check_recipient(window, phase)
    require(
        (row.treasury_pre_clip > 0) == active
        and row.treasury_post_clip <= row.treasury_pre_clip,
        f"{phase}: invalid candidate clipping evidence",
    )
    require(
        not active or row.treasury_post_clip > 0,
        f"{phase}: no surviving candidate treasury weight",
    )

    return WindowReport(
        phase=phase,
        candidate_row=row,
        encoded_buckets=buckets,
        recipient_permit=window.recipient_state.validator_permit,
        payout=window.payout,
        stake_growth_alpha_rao=growth,
        outside_observed_buckets=tuple(
            None if v.targets is None else _buckets(v.targets, window, registry)
            for v in window.outside_rows
        ),
    )


def _check_payout(
    window: Window, manifest: Manifest, active: bool, growth: int
) -> None:
    payout = window.payout
    require(
        payout.block == window.epoch_block,
        f"{window.phase}: payout not observed at the window's epoch block",
    )
    require(
        active or not payout.events, f"{window.phase}: treasury paid while not routed"
    )
    require(
        not active or bool(payout.events),
        f"{window.phase}: missing AutoStakeAdded at the epoch",
    )
    for event in payout.events:
        require(
            (event.block, event.netuid) == (window.epoch_block, manifest.chain.netuid)
            and (event.destination, event.hotkey, event.owner)
            == (
                manifest.stake_position.hotkey,
                manifest.position.hotkey,
                manifest.position.coldkey,
            ),
            f"{window.phase}: AutoStakeAdded is not the treasury's pay to the owner validator",
        )
    # Dividends may add to custody's stake. Auto-staked pay may land a few rao
    # short of its event; an unpaid window must not lose any stake.
    paid = sum(event.incentive_alpha_rao for event in payout.events)
    tolerance = STAKE_ROUNDING_RAO if payout.events else 0
    require(
        growth + tolerance >= paid,
        f"{window.phase}: owner-validator stake grew less than the auto-staked pay",
    )


def _check_recipient(window: Window, phase: Phase) -> None:
    state = window.recipient_state
    require(
        (state.block, state.uid) == (window.policy.block, window.treasury_uid),
        f"{phase}: recipient state not read at the policy block",
    )
    require(
        state.block_at_registration <= state.block,
        f"{phase}: treasury hotkey registered after the policy block",
    )
    require(
        len(state.weight_row_entries) == len(state.last_update_blocks)
        and all(b == state.block_at_registration for b in state.last_update_blocks)
        and not any(state.weight_row_entries)
        and state.queued_commits == 0,
        f"{phase}: treasury hotkey has set or committed weights",
    )
    if phase in ("route_9800", "route_8000"):
        require(
            not state.validator_permit and state.stake_alpha_rao == 0,
            f"{phase}: auto-stake did not keep the treasury hotkey empty",
        )
    elif phase == "route_permitted":
        require(
            state.validator_permit and state.stake_alpha_rao > 0,
            f"{phase}: outside stake did not give the treasury hotkey a permit",
        )


def verify(manifest: Manifest, expected: Expected) -> Report:
    """Verify the captured evidence against independent release and position pins."""
    chain, position, candidate = manifest.chain, manifest.position, manifest.candidate
    require(
        chain.genesis_hash not in (MAINNET_GENESIS_HASH, ZERO_HASH),
        "mainnet or invalid genesis",
    )
    shared = expected.local_genesis is None
    if shared:
        require(
            (chain.genesis_hash, chain.netuid)
            == (TESTNET_GENESIS_HASH, TREASURY_TESTNET_NETUID),
            "expected recognized public testnet genesis and netuid 504",
        )
    else:
        require(
            chain.genesis_hash == expected.local_genesis
            and chain.genesis_hash != TESTNET_GENESIS_HASH,
            "expected independently pinned isolated local genesis",
        )
    require(
        position
        == Position(
            netuid=chain.netuid,
            hotkey=expected.treasury_hotkey,
            coldkey=expected.custody_owner,
        ),
        "position: not the designated treasury hotkey and custody owner",
    )
    require(
        position.hotkey not in (position.coldkey, candidate.hotkey),
        "position: treasury hotkey must be distinct from custodian and candidate",
    )
    revoke = manifest.revoke.policy
    require(
        manifest.stake_position
        == Position(
            netuid=chain.netuid, hotkey=revoke.owner.hotkey, coldkey=position.coldkey
        ),
        "stake position: not custody's stake on the owner validator",
    )
    outside = manifest.outside_stake
    require(
        (outside.hotkey, outside.netuid) == (position.hotkey, chain.netuid)
        and outside.coldkey not in (position.coldkey, revoke.owner_coldkey),
        "outside stake: not another coldkey's stake onto the treasury hotkey",
    )
    require(
        candidate.source_revision == expected.source_sha,
        "candidate: source revision mismatch",
    )
    require(
        candidate.image_digest == expected.image_digest,
        "candidate: image digest mismatch",
    )
    require(
        candidate.content_revision == expected.content_revision,
        "candidate: content revision mismatch",
    )
    require(
        candidate.version_key == CURRENT_VERSION_KEY == REHEARSAL_KEY
        and candidate.protocol_digest == f"0x{CURRENT_VERSION_DIGEST}",
        "candidate: wrong key-2046 protocol contract",
    )

    baseline, first, second, permitted, post = manifest.windows
    require(
        tuple(w.phase for w in manifest.windows) == tuple(SPLITS),
        f"expected {', '.join(SPLITS)} in order",
    )
    require(
        baseline.policy.channel in ("absent", "revoke")
        and (
            first.policy.channel,
            second.policy.channel,
            permitted.policy.channel,
            revoke.channel,
            post.policy.channel,
        )
        == ("active", "active", "active", "revoke", "revoke"),
        "wrong channel state for rehearsal phase or separate revoke",
    )
    _check_policy(revoke, position, None)
    require(
        all(
            (w.policy.owner, w.policy.owner_coldkey)
            == (revoke.owner, revoke.owner_coldkey)
            for w in manifest.windows
        ),
        "subnet owner changed",
    )
    _check_timeline(manifest)
    submissions = tuple(w.candidate_row.submission for w in manifest.windows)
    require(
        len({s.extrinsic_hash for s in submissions}) == len(submissions),
        "reused submission hash",
    )
    windows = tuple(_check_window(w, manifest) for w in manifest.windows)
    require(
        not shared or all(s.mode == "cr4" for s in submissions),
        "public testnet qualification requires finalized CR4 in every window",
    )
    return Report(
        records_testnet_cr4=shared,
        candidate=candidate,
        windows=windows,
    )


COLLECTION: Final = """\
Use --schema for the v4 JSON fields. Keep the underlying finalized RPC records,
epoch traces, confirmed intent records, and process/container evidence for review.
Use lowercase 0x-prefixed public AccountIds and chain hashes. Capture candidate
Weights/LastUpdate and the complete UID/hotkey snapshot at the measured epoch, not
just prepared targets. Record the successful originating extrinsic and, for CR4,
the matching reveal event at installation. Pin all candidate evidence heights.
Record every window's payout scan at its epoch block: the treasury's
AutoStakeAdded event, or none when unpaid. Record custody's stake on the owner
validator at each endpoint. At each policy block, record the treasury UID's
permit, own stake, BlockAtRegistration, per-mechanism LastUpdate and weight-row
length, and its queued CR2/CR4 commits. Record the outside StakeAdded event that
precedes route_permitted. Outside rows are optional observations; they do not
establish compatibility. Public testnet verification requires CR4 in every
window. Use --local-genesis only for an isolated chain: a pass there is local
validation, not qualification.
"""


def main() -> int:
    parser = argparse.ArgumentParser(
        description=CAVEAT,
        epilog=COLLECTION,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument(
        "manifest", nargs="?", type=Path, help="one v4 JSON evidence manifest"
    )
    mode.add_argument(
        "--schema", action="store_true", help="print the v4 JSON Schema and exit"
    )
    parser.add_argument(
        "--expected-source-sha", help="approved full Git SHA (40 lowercase hex digits)"
    )
    parser.add_argument(
        "--expected-image-digest", help="approved immutable image digest (sha256:…)"
    )
    parser.add_argument(
        "--expected-content-revision",
        help="digest from scripts.content_revision on the approved source",
    )
    parser.add_argument(
        "--treasury-hotkey", help="designated treasury hotkey as a public AccountId"
    )
    parser.add_argument(
        "--custody-owner", help="designated custody owner as a public AccountId"
    )
    parser.add_argument(
        "--local-genesis",
        help="independently pinned isolated local genesis; default is public testnet",
    )
    args = parser.parse_args()
    if args.schema:
        print(json.dumps(Manifest.model_json_schema(), indent=2))
        return 0
    try:
        expected = Expected(
            source_sha=args.expected_source_sha,
            image_digest=args.expected_image_digest,
            content_revision=args.expected_content_revision,
            treasury_hotkey=args.treasury_hotkey,
            custody_owner=args.custody_owner,
            local_genesis=args.local_genesis,
        )
        manifest = Manifest.model_validate_json(args.manifest.read_bytes())
        report = verify(manifest, expected)
    except (OSError, ValidationError, EvidenceError) as exc:
        print(f"Evidence rejected: {exc}", file=sys.stderr)
        return 1
    print(CAVEAT)
    print(report.model_dump_json(indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
