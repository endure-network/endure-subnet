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

from endure.scoring.emission_policy import FULL_BURN_BPS, OWNER_STATE_METAGRAPH_INDICES

TREASURY_CHANNEL: Final = 228
TREASURY_PREFIX: Final = "endure.treasury.v1"
# Subtensor keys mechanism-scoped vectors by ``mechanism * 4096 + netuid``.
_MECHANISM_STRIDE: Final = 4096
_MAX_MECHANISMS: Final = 16
_BPS: Final = re.compile(r"0|[1-9][0-9]{0,4}")
_BIG_RAW_LIMIT: Final = 512
_SS58_ACCOUNT_LENGTH: Final = 48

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


def _is_account(address: str) -> bool:
    return len(address) == _SS58_ACCOUNT_LENGTH and is_valid_ss58_address(address, 42)


@dataclass(frozen=True, slots=True)
class TreasuryDestination:
    hotkey: str
    coldkey: str

    def __post_init__(self) -> None:
        if self.hotkey == self.coldkey or not all(
            map(_is_account, (self.hotkey, self.coldkey))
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
    # Read only for a registered recipient of an active record; ``None`` otherwise.
    recipient_voted: bool | None = None


def revoke_payload(owner_hotkey: str, owner_coldkey: str) -> str:
    return f"{TREASURY_PREFIX}:{owner_hotkey}:{owner_coldkey}:revoke"


def read_treasury_record(
    chain: TreasuryChain, netuid: int, finalized_head: tuple[int, str]
) -> TreasuryRecord:
    """Read both channel slots under the same finalized owner and block."""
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
    if destination is None or (uid := treasury_uid(snapshot, destination)) is None:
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


def _unsupported(error: Exception) -> bool:
    return (
        isinstance(error, (StorageFunctionNotFound, NotImplementedError))
        or (
            isinstance(error, SubstrateRequestException)
            and str(error) == 'Pallet "Commitments" not found'
        )
        or (
            isinstance(error, ValueError)
            and str(error).startswith(
                (
                    "Storage function requires ",
                    "Unknown storage hasher ",
                    "No hasher found for param #",
                )
            )
        )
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
    (an unsupported runtime or malformed history) counts as a vote, so the
    record falls back to the legacy split instead of blocking emission.
    """
    try:
        count = _storage_int(chain, "MechanismCountCurrent", [netuid], block)
        registered = _storage_int(chain, "BlockAtRegistration", [netuid, uid], block)
        if not 1 <= count <= _MAX_MECHANISMS:
            raise TreasurySnapshotError(f"unsupported mechanism count {count}")
        indices = [m * _MECHANISM_STRIDE + netuid for m in range(count)]
        return any(
            _row_or_update(chain, index, uid, registered, block)
            or _commit_queued(chain, index, hotkey, block)
            for index in indices
        )
    except TreasurySnapshotError:
        return True
    except (ValueError, NotImplementedError, SubstrateRequestException) as error:
        if _unsupported(error):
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
    ):
        raise TreasurySnapshotError("malformed recipient weight evidence")
    # Subtensor reads a missing LastUpdate entry as 0, never a registration.
    return (
        bool(row) or (last_update[uid] if uid < len(last_update) else 0) != registered
    )


def _commit_queued(chain: TreasuryChain, index: int, hotkey: str, block: int) -> bool:
    commits = _storage(chain, "WeightCommits", [index, hotkey], block)
    if not (commits is None or isinstance(commits, list)):
        raise TreasurySnapshotError("malformed recipient commit evidence")
    return bool(commits) or any(
        _queued_by(queue, hotkey)
        for _, queue in chain.query_map(
            "SubtensorModule", "TimelockedWeightCommits", [index], block
        )
    )


def _queued_by(queue: object, hotkey: str) -> bool:
    if not isinstance(queue, (list, tuple)):
        raise TreasurySnapshotError("malformed timelocked commit queue")
    for entry in queue:
        if not isinstance(entry, (list, tuple)) or not entry:
            raise TreasurySnapshotError("malformed timelocked commit entry")
        if entry[0] == hotkey:
            return True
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
