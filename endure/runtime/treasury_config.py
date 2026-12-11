"""Finalized, owner-authorized treasury configuration for the gated candidate."""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Final, Literal, Protocol

from async_substrate_interface.errors import (
    StorageFunctionNotFound,
    SubstrateRequestException,
)
from scalecodec.exceptions import (
    InvalidScaleTypeValueException,
    RemainingScaleBytesNotEmptyException,
)
from scalecodec.utils.ss58 import is_valid_ss58_address

from endure.protocol.chain_evidence import SCALE_DECODE_ERRORS, UnprovableStorageMap
from endure.scoring.emission_policy import FULL_BURN_BPS, OWNER_STATE_METAGRAPH_INDICES

TREASURY_CHANNEL: Final = 228
TREASURY_PREFIX: Final = "endure.treasury.v1"
# Subtensor keys mechanism-scoped vectors by ``mechanism * 4096 + netuid``.
_MECHANISM_STRIDE: Final = 4096
_MAX_MECHANISMS: Final = 16
_BPS: Final = re.compile(r"0|[1-9][0-9]{0,4}")
_BIG_RAW_LIMIT: Final = 512
_SS58_ACCOUNT_LENGTH: Final = 48
# Timelocked commits are keyed by reveal epoch and leave the map once revealed
# or expired, so a live map holds a few epochs. A longer one can't be read
# within a bounded RPC budget and counts as a recipient vote.
_MAX_COMMIT_EPOCHS: Final = 100
# Messages the SDK raises when the finalized runtime's storage metadata has no
# such function or a different shape; the read itself never reached the chain.
_SCHEMA_MISMATCH: Final = (
    "Storage function requires ",
    "Unknown storage hasher ",
    "No hasher found for param #",
    "Given storage function is not a map",
    "Storage function map can accept max ",
    "Unsupported hash type",
)

type RecordStatus = Literal[
    "active",
    "absent",
    "unsupported",
    "revoked",
    "invalid",
    "unknown_version",
    "owner_changed",
]


class TreasuryConfigError(ValueError):
    """The proposed allocation or recipient has no valid representation."""


class TreasuryReadError(RuntimeError):
    """Finalized chain facts are missing or inconsistent."""


class TreasurySnapshotError(TreasuryReadError):
    """The chain did not establish the identities needed to route a vote."""


@dataclass(frozen=True, slots=True)
class TreasuryShares:
    earned_bps: int
    treasury_bps: int

    def __post_init__(self) -> None:
        if (
            type(self.earned_bps) is not int
            or type(self.treasury_bps) is not int
            or not 0 <= self.earned_bps <= FULL_BURN_BPS
            or not 0 <= self.treasury_bps <= FULL_BURN_BPS
            or self.earned_bps + self.treasury_bps > FULL_BURN_BPS
        ):
            raise TreasuryConfigError(
                "earned and treasury must be integer bps summing to at most 10000"
            )

    @property
    def burn_bps(self) -> int:
        return FULL_BURN_BPS - self.earned_bps - self.treasury_bps


def is_account(address: object) -> bool:
    """A canonical generic-format (42) SS58 address of a 32-byte account."""
    return (
        isinstance(address, str)
        and len(address) == _SS58_ACCOUNT_LENGTH
        and is_valid_ss58_address(address, 42)
    )


@dataclass(frozen=True, slots=True)
class TreasuryDestination:
    hotkey: str
    coldkey: str

    def __post_init__(self) -> None:
        if self.hotkey == self.coldkey or not all(
            map(is_account, (self.hotkey, self.coldkey))
        ):
            raise TreasuryConfigError(
                "treasury requires distinct canonical SS58 hotkey and custody coldkey"
            )


@dataclass(frozen=True, slots=True)
class TreasuryConfig:
    shares: TreasuryShares
    destination: TreasuryDestination | None

    def __post_init__(self) -> None:
        if (self.shares.treasury_bps > 0) != (self.destination is not None):
            raise TreasuryConfigError(
                "set both treasury keys if and only if treasury bps is positive"
            )

    def payload(self, owner_hotkey: str, owner_coldkey: str) -> str:
        destination = self.destination
        keys = (
            "-:-"
            if destination is None
            else f"{destination.hotkey}:{destination.coldkey}"
        )
        return f"{TREASURY_PREFIX}:{owner_hotkey}:{owner_coldkey}:{self.shares.earned_bps}:{self.shares.treasury_bps}:{keys}"


class TreasuryMetagraph(Protocol):
    @property
    def block(self) -> int: ...
    @property
    def owner_hotkey(self) -> str | None: ...
    @property
    def owner_coldkey(self) -> str | None: ...
    @property
    def hotkeys(self) -> Sequence[str]: ...
    @property
    def coldkeys(self) -> Sequence[str]: ...


class _StorageValue(Protocol):
    @property
    def value(self) -> object: ...


class TreasuryChain(Protocol):
    def get_block_hash(self, block: int) -> str: ...

    def get_metagraph_info(
        self, netuid: int, *, selected_indices: list[int], block: int
    ) -> TreasuryMetagraph | None: ...

    def query_module(
        self, module: str, name: str, params: list[int | str], block: int
    ) -> _StorageValue: ...

    def query_map(
        self, module: str, name: str, params: list[int | str], block: int
    ) -> Iterable[tuple[object, object]]: ...


@dataclass(frozen=True, slots=True)
class TreasuryRecord:
    snapshot: TreasuryMetagraph
    status: RecordStatus
    config: TreasuryConfig | None = None
    # Read only for a registered recipient of an active record, when requested;
    # ``None`` otherwise.
    recipient_voted: bool | None = None


def revoke_payload(owner_hotkey: str, owner_coldkey: str) -> str:
    return f"{TREASURY_PREFIX}:{owner_hotkey}:{owner_coldkey}:revoke"


def read_treasury_record(
    chain: TreasuryChain,
    netuid: int,
    finalized_head: tuple[int, str],
    *,
    include_recipient_voted: bool = True,
) -> TreasuryRecord:
    """Read both channel slots under the same finalized owner and block.

    Without ``include_recipient_voted`` an active record's recipient history
    is not read and ``recipient_voted`` stays ``None``: owner tooling that
    replaces or revokes a record needs only the channel and its authority.
    """
    block, block_hash = finalized_head
    if block <= 0 or not block_hash or chain.get_block_hash(block) != block_hash:
        raise TreasurySnapshotError(
            f"SDK block hash does not match finalized head {block}"
        )
    snapshot = chain.get_metagraph_info(
        netuid, selected_indices=list(OWNER_STATE_METAGRAPH_INDICES), block=block
    )
    if (
        snapshot is None
        or snapshot.block != block
        or not snapshot.owner_hotkey
        or not snapshot.owner_coldkey
    ):
        raise TreasurySnapshotError(f"missing subnet owner at finalized block {block}")
    params: list[int | str] = [netuid, snapshot.owner_hotkey, TREASURY_CHANNEL]
    try:
        record = chain.query_module(
            "Commitments", "ChannelCommitmentOf", params, block
        ).value
    except (InvalidScaleTypeValueException, RemainingScaleBytesNotEmptyException):
        return TreasuryRecord(snapshot, "invalid")
    except (ValueError, NotImplementedError, SubstrateRequestException) as error:
        return _unsupported_record(snapshot, error)
    if record is None:
        return TreasuryRecord(snapshot, "absent")
    decoded = _decode_record(snapshot, record)
    if decoded.status not in ("active", "revoked"):
        return decoded
    authorized = _authorized_record(chain, params, decoded)
    destination = None if authorized.config is None else authorized.config.destination
    if (
        not include_recipient_voted
        or destination is None
        or (uid := treasury_uid(snapshot, destination)) is None
    ):
        return authorized
    voted = recipient_voted(chain, netuid, uid, destination.hotkey, block)
    return replace(authorized, recipient_voted=voted)


def _authorized_record(
    chain: TreasuryChain, params: list[int | str], decoded: TreasuryRecord
) -> TreasuryRecord:
    snapshot = decoded.snapshot
    if not owner_controls_hotkey(snapshot):
        return TreasuryRecord(snapshot, "owner_changed")
    try:
        payer = chain.query_module(
            "Commitments", "ChannelReservePayerOf", params, snapshot.block
        ).value
    except (
        InvalidScaleTypeValueException,
        RemainingScaleBytesNotEmptyException,
    ) as error:
        raise TreasurySnapshotError(
            "could not decode the finalized channel payer"
        ) from error
    except (ValueError, NotImplementedError, SubstrateRequestException) as error:
        return _unsupported_record(snapshot, error)
    if not isinstance(payer, str) or not payer:
        raise TreasurySnapshotError(
            "missing or malformed channel payer for a finalized record"
        )
    if payer != snapshot.owner_coldkey:
        return TreasuryRecord(snapshot, "owner_changed")
    return decoded


def _unsupported_record(
    snapshot: TreasuryMetagraph, error: Exception
) -> TreasuryRecord:
    if _unsupported(error):
        return TreasuryRecord(snapshot, "unsupported")
    raise error


def _unsupported(error: Exception, pallet: str = "Commitments") -> bool:
    """Whether the finalized runtime lacks the pallet or storage being read.

    ``query`` reports a missing pallet as ``SubstrateRequestException`` and
    ``query_map`` as ``ValueError``; neither reached the chain's storage.
    """
    message = str(error)
    return (
        isinstance(error, (StorageFunctionNotFound, NotImplementedError))
        or (
            isinstance(error, (ValueError, SubstrateRequestException))
            and message == f'Pallet "{pallet}" not found'
        )
        or (isinstance(error, ValueError) and message.startswith(_SCHEMA_MISMATCH))
    )


def _decode_record(snapshot: TreasuryMetagraph, record: object) -> TreasuryRecord:
    if not isinstance(record, Mapping):
        return TreasuryRecord(snapshot, "invalid")
    written = record.get("block")
    info = record.get("info")
    if type(written) is int and written > snapshot.block:
        raise TreasurySnapshotError(
            "treasury record write height is after its finalized snapshot"
        )
    if type(written) is not int or written <= 0 or not isinstance(info, Mapping):
        return TreasuryRecord(snapshot, "invalid")
    match info.get("fields"):
        case [{"BigRaw": str(raw), **extra}] if (
            not extra and 0 < len(raw) <= _BIG_RAW_LIMIT and raw.isascii()
        ):
            try:
                return _decode_payload(snapshot, raw.split(":"))
            except TreasuryConfigError:
                return TreasuryRecord(snapshot, "invalid")
        case _:
            return TreasuryRecord(snapshot, "invalid")


def _decode_payload(snapshot: TreasuryMetagraph, fields: list[str]) -> TreasuryRecord:
    match fields:
        case [prefix, *_] if prefix != TREASURY_PREFIX:
            return TreasuryRecord(
                snapshot,
                "unknown_version"
                if prefix.startswith("endure.treasury.")
                else "invalid",
            )
        case [_, owner, payer, *_] if (owner, payer) != (
            snapshot.owner_hotkey,
            snapshot.owner_coldkey,
        ):
            return TreasuryRecord(snapshot, "owner_changed")
        case [_, _, _, "revoke"]:
            return TreasuryRecord(snapshot, "revoked")
        case [_, _, _, earned, treasury, hotkey, coldkey] if _BPS.fullmatch(
            earned
        ) and _BPS.fullmatch(treasury):
            shares = TreasuryShares(int(earned), int(treasury))
            destination = (
                None
                if (hotkey, coldkey) == ("-", "-")
                else TreasuryDestination(hotkey, coldkey)
            )
            return TreasuryRecord(
                snapshot, "active", TreasuryConfig(shares, destination)
            )
        case _:
            return TreasuryRecord(snapshot, "invalid")


def _require_custody_vectors(snapshot: TreasuryMetagraph) -> None:
    if (
        not snapshot.owner_coldkey
        or not snapshot.owner_hotkey
        or not snapshot.hotkeys
        or not snapshot.coldkeys
        or len(snapshot.coldkeys) != len(snapshot.hotkeys)
        or not all(snapshot.hotkeys)
        or len(set(snapshot.hotkeys)) != len(snapshot.hotkeys)
    ):
        raise TreasurySnapshotError(
            "incomplete or inconsistent treasury metagraph identity vectors"
        )


def owner_controls_hotkey(snapshot: TreasuryMetagraph) -> bool:
    _require_custody_vectors(snapshot)
    hotkey = snapshot.owner_hotkey
    if hotkey is None or hotkey not in snapshot.hotkeys:
        return False
    owner_uid = snapshot.hotkeys.index(hotkey)
    if not snapshot.coldkeys[owner_uid]:
        raise TreasurySnapshotError("missing custody for the registered owner hotkey")
    return snapshot.coldkeys[owner_uid] == snapshot.owner_coldkey


def treasury_uid(
    snapshot: TreasuryMetagraph, destination: TreasuryDestination
) -> int | None:
    """Resolve a dedicated, non-owner miner by both registered keys.

    A validator permit does not matter: anyone can stake onto a hotkey and
    give it one. Whether the recipient ever voted is ``recipient_voted``.
    """
    _require_custody_vectors(snapshot)
    if (
        destination.coldkey == snapshot.owner_coldkey
        or destination.hotkey == snapshot.owner_hotkey
        or destination.hotkey not in snapshot.hotkeys
    ):
        return None
    uid = snapshot.hotkeys.index(destination.hotkey)
    if not snapshot.coldkeys[uid]:
        raise TreasurySnapshotError("missing treasury custody evidence")
    return uid if snapshot.coldkeys[uid] == destination.coldkey else None


def recipient_voted(
    chain: TreasuryChain, netuid: int, uid: int, hotkey: str, block: int
) -> bool:
    """Whether the recipient set or committed weights since it registered.

    Registration sets each mechanism's ``LastUpdate`` to the registration
    block. Every later set or commit (direct, delegated, CR2 or CR4) writes
    the UID's weight row or moves ``LastUpdate``, and a commit stays queued
    until it is revealed or expires. Evidence that cannot show all four facts
    (an unsupported runtime or storage shape, undecodable, malformed or
    oversized history, a commit map read that cannot reach its end, or heights
    after the finalized block) counts as a vote, so the record falls back to
    the legacy split instead of blocking emission. A failed read (transport,
    timeout or rate limit) still propagates.
    """
    try:
        count = _storage_int(chain, "MechanismCountCurrent", [netuid], block)
        registered = _storage_int(chain, "BlockAtRegistration", [netuid, uid], block)
        if not 1 <= count <= _MAX_MECHANISMS:
            raise TreasurySnapshotError(f"unsupported mechanism count {count}")
        if registered > block:
            raise TreasurySnapshotError(
                "recipient registration is after its finalized snapshot"
            )
        indices = [m * _MECHANISM_STRIDE + netuid for m in range(count)]
        return any(
            _row_or_update(chain, index, uid, registered, block)
            or _commit_queued(chain, index, hotkey, block)
            for index in indices
        )
    except (TreasurySnapshotError, UnprovableStorageMap, *SCALE_DECODE_ERRORS):
        return True
    except (ValueError, NotImplementedError, SubstrateRequestException) as error:
        if _unsupported(error, "SubtensorModule"):
            return True
        raise


def _row_or_update(
    chain: TreasuryChain, index: int, uid: int, registered: int, block: int
) -> bool:
    last_update = _storage(chain, "LastUpdate", [index], block)
    row = _storage(chain, "Weights", [index, uid], block)
    if (
        not isinstance(last_update, list)
        or not all(type(value) is int for value in last_update)
        or not isinstance(row, list)
        # Registration writes the slot, so a missing one proves nothing.
        or uid >= len(last_update)
    ):
        raise TreasurySnapshotError("malformed recipient weight evidence")
    if not 0 <= last_update[uid] <= block:
        raise TreasurySnapshotError(
            "recipient weight update is after its finalized snapshot"
        )
    return bool(row) or last_update[uid] != registered


def _commit_queued(chain: TreasuryChain, index: int, hotkey: str, block: int) -> bool:
    commits = _storage(chain, "WeightCommits", [index, hotkey], block)
    if not (commits is None or isinstance(commits, list)):
        raise TreasurySnapshotError("malformed recipient commit evidence")
    if commits:
        return True
    epochs = chain.query_map(
        "SubtensorModule", "TimelockedWeightCommits", [index], block
    )
    # Reads at most one epoch past the bound: the adapter pages on demand.
    for count, (_, queue) in enumerate(epochs, start=1):
        if count > _MAX_COMMIT_EPOCHS:
            raise TreasurySnapshotError("timelocked commit history exceeds its bound")
        if _queued_by(queue, hotkey, block):
            return True
    return False


def _queued_by(queue: object, hotkey: str, block: int) -> bool:
    if not isinstance(queue, (list, tuple)):
        raise TreasurySnapshotError("malformed timelocked commit queue")
    for entry in queue:
        # Subtensor's CR4 entry is (signer, commit block, commitment, reveal
        # round), decoded as (SS58, int, str, int). Any other shape (raw or hex
        # accounts, reordered, truncated or retyped fields) cannot show whose
        # commit it is, and a commit block outside 0..block or a negative
        # reveal round is not finalized history.
        match entry:
            case [signer, commit_block, str(), reveal_round] if (
                is_account(signer)
                and type(commit_block) is int
                and 0 <= commit_block <= block
                and type(reveal_round) is int
                and reveal_round >= 0
            ):
                if signer == hotkey:
                    return True
            case _:
                raise TreasurySnapshotError("malformed timelocked commit entry")
    return False


def _storage(
    chain: TreasuryChain, name: str, params: list[int | str], block: int
) -> object:
    return chain.query_module("SubtensorModule", name, params, block).value


def _storage_int(
    chain: TreasuryChain, name: str, params: list[int | str], block: int
) -> int:
    value = _storage(chain, name, params, block)
    if type(value) is not int or value < 0:
        raise TreasurySnapshotError(f"malformed {name} evidence")
    return value
