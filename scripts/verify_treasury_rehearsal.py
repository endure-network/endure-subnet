"""Check one operator-captured treasury rehearsal manifest, offline."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Mapping
from hashlib import blake2b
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

type U64 = Annotated[int, Field(ge=0, le=2**64 - 1)]
type PositiveRao = Annotated[int, Field(ge=1, le=2**64 - 1)]
type U32 = Annotated[int, Field(ge=0, le=2**32 - 1)]
type U16 = Annotated[int, Field(ge=0, le=2**16 - 1)]
type Hex32 = Annotated[str, Field(pattern=r"^0x[0-9a-f]{64}$")]
type Label = Annotated[str, StringConstraints(min_length=1, strip_whitespace=True)]
type Split = tuple[U16, U16, U16]
type Phase = Literal["baseline", "route_9800", "route_8000", "post_drain"]

CAVEAT: Final = (
    "Operator-captured evidence only; not RPC/finality attestation, "
    "proof of evidence completeness, or proof of payout causality."
)
BPS: Final = 10_000
THRESHOLD: Final = 2
SIGNER_COUNT: Final = 3


def _strict_bool(value: JsonValue) -> bool:
    if not isinstance(value, bool):
        raise EvidenceError("expected a JSON boolean")
    return value


type ObservedTrue = Annotated[Literal[True], BeforeValidator(_strict_bool)]
type ObservedFalse = Annotated[Literal[False], BeforeValidator(_strict_bool)]


class Evidence(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)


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


class Build(Evidence):
    digest: Hex32
    version_key: U64


class Position(Evidence):
    netuid: U16
    hotkey: Hex32
    coldkey: Hex32


class AlphaSample(Evidence):
    """Position balance and registered hotkey owner read at a window endpoint."""

    position: Position
    registered_coldkey: Hex32
    balance_alpha_rao: U64


class Policy(Evidence):
    """Normalized mechanism-0/channel-228 read at block, plus legacy commitment."""

    block: U32
    channel: Literal["absent", "active", "revoke"]
    owner_coldkey: Hex32
    reserve_payer: Hex32 | None
    legacy_burn_bps: Annotated[int, Field(ge=0, le=BPS)]
    routed_split_bps: Split | None
    recipient: Position | None


class VoterRow(Evidence):
    """One active epoch input; version from the originating submission, not /health."""

    hotkey: Hex32
    uid: U16
    build: Build
    submitted_block: U32
    applied_block: U32
    raw_stake: PositiveRao
    effective_stake: U64
    encoded_buckets_u16: tuple[U32, U32, U32]
    treasury_pre_clip: U64
    treasury_post_clip: U64


class Window(Evidence):
    """One isolated epoch and its settled payouts, bounded by pinned balance reads."""

    phase: Phase
    policy: Policy
    process_instance: Label
    start_block: U32
    epoch_block: U32
    end_block: U32
    registered_uid_count: Annotated[int, Field(ge=1, le=2**16)]
    applied_split_bps: Split
    rows: tuple[VoterRow, ...]
    before: AlphaSample
    after: AlphaSample
    gross_credit_alpha_rao: U64


class Drain(Evidence):
    """Last old reveal (if any), then a finalized rollover with no queued old reveals."""

    last_pre_revoke_reveal_block: U32 | None
    rollover_block: U32
    pending_pre_revoke_reveals: Annotated[int, Field(ge=0, le=0)]


class Timepoint(Evidence):
    block: U32
    index: U32


class MultisigEvent(Evidence):
    at: Timepoint
    account: Hex32
    signer: Hex32
    call_hash: Hex32


class Approval(MultisigEvent):
    """NewMultisig and end-of-block Multisigs storage for that account/call."""

    pending_when: Timepoint
    pending_call_hash: Hex32
    pending_approvals: tuple[Hex32]
    executed: ObservedFalse
    source_balance_alpha_rao: U64
    destination_balance_alpha_rao: U64


class Execution(MultisigEvent):
    """MultisigExecuted and end-of-block absence of that pending entry."""

    approval_timepoint: Timepoint
    result: Literal["Ok"]
    pending_cleared: ObservedTrue


class Transfer(Evidence):
    """Normalized StakeTransferred and exact-position balances at execution."""

    at: Timepoint
    source: Hex32
    destination: Hex32
    hotkey: Hex32
    origin_netuid: U16
    destination_netuid: U16
    source_before_alpha_rao: U64
    source_after_alpha_rao: U64
    destination_before_alpha_rao: U64
    destination_after_alpha_rao: U64


class Custody(Evidence):
    signers: tuple[Hex32, Hex32, Hex32]
    destination: Hex32
    amount_alpha_rao: PositiveRao
    max_amount_alpha_rao: PositiveRao
    call_scale_hex: Annotated[str, Field(pattern=r"^0x(?:[0-9a-f]{2})+$")]
    approval: Approval
    execution: Execution
    transfer: Transfer


class Manifest(Evidence):
    schema_version: Annotated[int, Field(ge=1, le=1)]
    chain: Chain
    blocks: tuple[Block, ...]
    candidate_build: Build
    legacy_build: Build
    candidate_hotkey: Hex32
    position: Position
    windows: tuple[Window, Window, Window, Window]
    revoke: Policy
    drain: Drain
    custody: Custody


class EvidenceError(ValueError):
    """The captured facts fail a cross-field rehearsal invariant."""


def require(condition: bool, message: str) -> None:
    if not condition:
        raise EvidenceError(message)


def _blake256(payload: bytes) -> str:
    return "0x" + blake2b(payload, digest_size=32).hexdigest()


def _check_custody(manifest: Manifest) -> None:
    custody = manifest.custody
    signers = sorted(bytes.fromhex(value[2:]) for value in custody.signers)
    require(len(set(signers)) == SIGNER_COUNT, "custody: duplicate configured signer")
    # SCALE compact Vec length: three elements fit in the one-byte mode (3 << 2).
    payload = b"modlpy/utilisuba" + bytes([SIGNER_COUNT << 2]) + b"".join(signers)
    account = _blake256(payload + THRESHOLD.to_bytes(2, "little"))
    require(account == manifest.position.coldkey, "custody: derived account mismatch")

    first, second = custody.approval, custody.execution
    call_hash = _blake256(bytes.fromhex(custody.call_scale_hex[2:]))
    for event in (first, second):
        require(event.account == account, "custody: wrong multisig event account")
        require(event.call_hash == call_hash, "custody: call hash mismatch")
        require(event.signer in custody.signers, "custody: signer is not a member")
    require(first.signer != second.signer, "custody: execution reused first signer")
    require(first.pending_call_hash == call_hash, "custody: pending call hash mismatch")
    require(
        first.pending_approvals == (first.signer,), "custody: wrong pending approver"
    )
    require(
        first.pending_when == first.at == second.approval_timepoint,
        "custody: approval timepoint mismatch",
    )
    require(
        custody.amount_alpha_rao <= custody.max_amount_alpha_rao,
        "custody: exceeds spend cap",
    )
    require(custody.destination != account, "custody: self-transfer is not a debit")
    transfer = custody.transfer
    position = manifest.position
    require(
        (
            transfer.at,
            transfer.source,
            transfer.destination,
            transfer.hotkey,
            transfer.origin_netuid,
            transfer.destination_netuid,
        )
        == (
            second.at,
            account,
            custody.destination,
            position.hotkey,
            position.netuid,
            position.netuid,
        ),
        "custody: transfer receipt does not match execution or owned position",
    )
    require(
        (first.source_balance_alpha_rao, first.destination_balance_alpha_rao)
        == (transfer.source_before_alpha_rao, transfer.destination_before_alpha_rao),
        "custody: stake changed before execution",
    )
    debited = transfer.source_before_alpha_rao - transfer.source_after_alpha_rao
    credited = (
        transfer.destination_after_alpha_rao - transfer.destination_before_alpha_rao
    )
    # Stake is held as shares. Allow one rao of position readback rounding.
    require(
        debited > 0
        and credited > 0
        and abs(debited - custody.amount_alpha_rao) <= 1
        and abs(credited - custody.amount_alpha_rao) <= 1,
        "custody: Alpha stake debit or credit does not match the authorized amount",
    )


def _pins(manifest: Manifest) -> set[int]:
    heights: set[int] = set()
    hashes = {manifest.chain.genesis_hash, "0x" + "00" * 32}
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


def _check_policy(policy: Policy, manifest: Manifest) -> None:
    channel, payer = policy.channel, policy.reserve_payer
    require(
        policy.owner_coldkey != manifest.position.coldkey,
        "policy: subnet owner is treasury custodian",
    )
    require(
        payer == (None if channel == "absent" else policy.owner_coldkey),
        "policy: reserve payer mismatch",
    )
    split = policy.routed_split_bps
    require(
        (split is not None) == (channel == "active"),
        "policy: routed split requires active record",
    )
    require(
        policy.recipient == (manifest.position if split else None),
        "policy: recipient mismatch",
    )


class StakeTotals(Evidence):
    raw: int
    effective: int


class WindowReport(Evidence):
    phase: Phase
    candidate: StakeTotals
    legacy: StakeTotals
    candidate_raw_share: tuple[int, int]
    candidate_effective_share: tuple[int, int]
    gross_credit_alpha_rao: int
    clipped_rows: tuple[VoterRow, ...]


def _check_rows(
    window: Window, manifest: Manifest, fresh_after: int
) -> Mapping[str, StakeTotals]:
    builds = {
        manifest.candidate_build.digest: manifest.candidate_build,
        manifest.legacy_build.digest: manifest.legacy_build,
    }
    groups: dict[str, list[VoterRow]] = {digest: [] for digest in builds}
    hotkeys: set[str] = set()
    uids: set[int] = set()
    for row in window.rows:
        require(
            row.hotkey not in hotkeys and row.uid not in uids,
            f"{window.phase}: duplicate voter",
        )
        hotkeys.add(row.hotkey)
        uids.add(row.uid)
        require(
            row.build == builds.get(row.build.digest),
            f"{window.phase}: unknown row build/version",
        )
        require(
            fresh_after
            < row.submitted_block
            <= row.applied_block
            <= window.start_block,
            f"{window.phase}: stale or out-of-window voter row",
        )
        require(
            row.treasury_post_clip <= row.treasury_pre_clip,
            f"{window.phase}: invalid clipping evidence",
        )
        buckets = row.encoded_buckets_u16
        require(any(buckets), f"{window.phase}: empty active voter row")
        require(
            row.uid < window.registered_uid_count,
            f"{window.phase}: voter UID out of range",
        )
        if row.build == manifest.legacy_build or window.policy.channel != "active":
            require(
                buckets[2] == 0 and row.treasury_pre_clip == 0,
                f"{window.phase}: legacy row has treasury weight",
            )
        if row.hotkey == manifest.candidate_hotkey:
            require(
                row.build == manifest.candidate_build,
                f"{window.phase}: wrong candidate build",
            )
            require(
                tuple(map(bool, buckets)) == tuple(map(bool, window.applied_split_bps)),
                f"{window.phase}: candidate row does not reflect prepared buckets",
            )
            if window.policy.channel == "active":
                total = sum(buckets)
                require(
                    all(
                        2 * abs(BPS * units - target * total)
                        <= BPS * (window.registered_uid_count + 1)
                        for units, target in zip(
                            buckets, window.applied_split_bps, strict=True
                        )
                    ),
                    f"{window.phase}: encoded split exceeds u16 rounding tolerance",
                )
        groups[row.build.digest].append(row)
    require(
        manifest.candidate_hotkey in hotkeys,
        f"{window.phase}: rehearsal candidate row missing",
    )
    require(
        all(groups.values()),
        f"{window.phase}: both voting stake cohorts must be observed",
    )
    return {
        build: StakeTotals(
            raw=sum(row.raw_stake for row in rows),
            effective=sum(row.effective_stake for row in rows),
        )
        for build, rows in groups.items()
    }


def _check_window(window: Window, manifest: Manifest, fresh_after: int) -> WindowReport:
    _check_policy(window.policy, manifest)
    burn = window.policy.legacy_burn_bps
    expected = {"route_9800": (200, 0, 9800), "route_8000": (200, 1800, 8000)}.get(
        window.phase
    )
    require(
        window.policy.routed_split_bps == expected,
        f"{window.phase}: wrong finalized policy split",
    )
    require(
        window.applied_split_bps == (expected or (BPS - burn, burn, 0)),
        f"{window.phase}: wrong prepared split",
    )
    for sample in (window.before, window.after):
        require(
            sample.position == manifest.position
            and sample.registered_coldkey == manifest.position.coldkey,
            f"{window.phase}: wrong owned Alpha position",
        )
    credit = window.gross_credit_alpha_rao
    require(
        window.after.balance_alpha_rao - window.before.balance_alpha_rao == credit,
        f"{window.phase}: Alpha credit does not reconcile with position balances",
    )
    if expected is not None:
        require(credit > 0, f"{window.phase}: missing positive Alpha credit")
    if window.phase in ("baseline", "post_drain"):
        require(
            credit == 0,
            f"{window.phase}: unexpected Alpha credit outside active routing",
        )
    if credit > 0:
        require(
            any(row.treasury_post_clip > 0 for row in window.rows),
            f"{window.phase}: no surviving treasury weight to explain credit",
        )

    totals = _check_rows(window, manifest, fresh_after)
    candidate, legacy = (
        totals[manifest.candidate_build.digest],
        totals[manifest.legacy_build.digest],
    )
    effective = candidate.effective + legacy.effective
    require(
        candidate.effective > 0 and legacy.effective > 0,
        f"{window.phase}: both cohorts need effective active voting stake",
    )
    return WindowReport(
        phase=window.phase,
        candidate=candidate,
        legacy=legacy,
        candidate_raw_share=(candidate.raw, candidate.raw + legacy.raw),
        candidate_effective_share=(candidate.effective, effective),
        gross_credit_alpha_rao=credit,
        clipped_rows=tuple(
            row for row in window.rows if row.treasury_post_clip < row.treasury_pre_clip
        ),
    )


def verify(manifest: Manifest) -> tuple[WindowReport, ...]:
    """Check invariants and return exact stake shares as [numerator, denominator]."""
    baseline, first, second, post = manifest.windows
    require(
        tuple(w.phase for w in manifest.windows)
        == ("baseline", "route_9800", "route_8000", "post_drain"),
        "expected baseline, route_9800, route_8000, revoke, post_drain in order",
    )
    require(
        (
            baseline.policy.channel,
            first.policy.channel,
            second.policy.channel,
            manifest.revoke.channel,
            post.policy.channel,
        )
        == ("absent", "active", "active", "revoke", "revoke"),
        "wrong channel state for rehearsal phase",
    )
    require(
        manifest.candidate_build.digest != manifest.legacy_build.digest,
        "candidate and legacy builds must differ",
    )
    require(manifest.position.netuid == manifest.chain.netuid, "position: wrong netuid")
    require(
        manifest.position.hotkey != manifest.position.coldkey,
        "position: hotkey equals custodian",
    )
    require(
        len({w.process_instance for w in manifest.windows}) == 1,
        "candidate process restarted",
    )
    _check_policy(manifest.revoke, manifest)
    require(
        all(
            (w.policy.owner_coldkey, w.policy.legacy_burn_bps)
            == (manifest.revoke.owner_coldkey, manifest.revoke.legacy_burn_bps)
            for w in manifest.windows
        ),
        "subnet owner or legacy burn commitment changed",
    )
    pins = _pins(manifest)
    _check_timeline(manifest, pins)
    _check_custody(manifest)
    drain_floor = manifest.drain.last_pre_revoke_reveal_block or manifest.revoke.block
    return tuple(
        _check_window(w, manifest, w.policy.block) for w in (baseline, first, second)
    ) + (_check_window(post, manifest, drain_floor),)


def _check_timeline(manifest: Manifest, pins: set[int]) -> None:
    baseline, first, second, post = manifest.windows
    reveal = manifest.drain.last_pre_revoke_reveal_block
    order = [
        baseline.policy.block,
        baseline.start_block,
        baseline.epoch_block,
        baseline.end_block,
        first.policy.block,
        first.start_block,
        first.epoch_block,
        first.end_block,
        second.policy.block,
        second.start_block,
        second.epoch_block,
        second.end_block,
        manifest.revoke.block,
        *(() if reveal is None else (reveal,)),
        manifest.drain.rollover_block,
        post.policy.block,
        post.start_block,
        post.epoch_block,
        post.end_block,
        manifest.custody.approval.at.block,
        manifest.custody.execution.at.block,
    ]
    require(
        all(a < b for a, b in zip(order, order[1:], strict=False)),
        "phase, reveal drain, epoch or custody anchors out of order",
    )
    referenced = set(order)
    for window in manifest.windows:
        for row in window.rows:
            referenced.update((row.submitted_block, row.applied_block))
    require(
        referenced <= pins, f"missing finalized block pins: {sorted(referenced - pins)}"
    )
    require(
        all(row.applied_block <= manifest.drain.rollover_block for row in post.rows),
        "post_drain: legacy rows were not active at rollover",
    )


COLLECTION: Final = """\
Use lowercase 0x-prefixed 32-byte public AccountIds and hashes; no wallet files.
Record one chain identity (genesis, runtime spec name/version and netuid). Pin
every referenced height: capture its finalized block hash and check the RPC
height lookup agrees. Keep the underlying RPC responses, event/weight traces,
runtime metadata and process logs separately for review.

Ordered windows: baseline (absent), route_9800 (200/0/9800), route_8000
(200/1800/8000), then post_drain (revoked, legacy). Capture the finalized
revoke separately before the drain. Keep the legacy commitment unchanged.
For each policy pin, read channel 228, mechanism 0, under the current owner
hotkey. Check decoded payload owner keys against the pinned owner keys and
record the reserve payer and recipient if applicable (null if absent).

Use the candidate's actual process-start identity and prepared allocation
(earned/burn/treasury bps), tied to the submitted row, not a trailing /health
sample. For each epoch collect ALL active voting rows with their UID/hotkey,
artifact digest, submitted version key and finalized submission/application
heights. For commit/reveal, use originating submission and actual row install
heights respectively. Use integer raw/effective stake observations in a common
scale per measure; effective means runtime epoch input after stake masks and
transforms, not the output of weight clipping. Capture encoded row bucket
totals (u16 weight units) and runtime pre/post treasury clipping values on the
same integer scale. Record the registered UID count used for the encoding
rounding bound, never as the stake denominator. Do not normalize missing
telemetry to zero. A candidate minority is allowed; raw/effective shares are
exact [numerator, denominator].

After revoke, record the last reveal originating before revoke that landed
after it (null if none); observe the queue empty and fresh legacy rows at a
finalized rollover. Only then open the post-drain observation. Use one settled
epoch per window, with row evidence already in place at its opening. Read the
same owned (netuid, hotkey, coldkey) Alpha position at start/end; capture gross
credits from the epoch payout trace. Isolate these windows from manual stake
changes, auto-stake moves and spending so the balances reconcile. Zero net
change alone is not proof of no credit.

After the last window capture a small same-subnet Alpha stake transfer using an
operator-approved amount/destination/cap. Capture the inner SCALE call bytes
(not an extrinsic), NewMultisig and its pending timepoint/sole approval at the
first finalized block with no execution or stake movement. At the second
finalized block capture MultisigExecuted with inner Ok, the cleared pending
entry, and the matching StakeTransferred in the same extrinsic. Decode the
Alpha amount from the inner transfer_stake call and verify the same hotkey and
origin/destination subnet. The event amount is TAO; use position balances to
prove the Alpha debit and credit. See --schema for exact JSON fields.
"""


def main() -> int:
    parser = argparse.ArgumentParser(
        description=CAVEAT,
        epilog=COLLECTION,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument(
        "manifest", nargs="?", type=Path, help="one JSON evidence manifest"
    )
    mode.add_argument(
        "--schema", action="store_true", help="print the v1 JSON Schema and exit"
    )
    args = parser.parse_args()
    if args.schema:
        print(json.dumps(Manifest.model_json_schema(), indent=2))
        return 0
    try:
        manifest = Manifest.model_validate_json(args.manifest.read_bytes())
        report = verify(manifest)
    except (OSError, ValidationError, EvidenceError) as exc:
        print(f"Evidence rejected: {exc}", file=sys.stderr)
        return 1
    print(CAVEAT)
    print(json.dumps([window.model_dump(mode="json") for window in report], indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
