from __future__ import annotations

import json
import struct
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from typing import Final
from unittest.mock import Mock

import pytest
from async_substrate_interface import SubstrateInterface
from async_substrate_interface.errors import StorageFunctionNotFound
from async_substrate_interface.types import Runtime
from async_substrate_interface.utils.hasher import two_x64_concat, xxh128
from async_substrate_interface.utils.storage import StorageKey
from bittensor.utils.balance import Balance
from scalecodec import ScaleBytes
from scalecodec.base import ScaleType
from scalecodec.exceptions import (
    InvalidScaleTypeValueException,
    RemainingScaleBytesNotEmptyException,
)
from scalecodec.utils.ss58 import ss58_decode, ss58_encode

from endure.base.rate_gate import read_complete_map
from endure.protocol.chain_evidence import UnprovableStorageMap
from endure.protocol.consensus_policy import (
    MAINNET_GENESIS_HASH,
    SN30_OWNER_HOTKEY,
    TESTNET_GENESIS_HASH,
)
from endure.runtime.treasury_config import read_treasury_record
from scripts.treasury_preview import main
from tests.base.test_rate_gate import LiteralRuntime, PagedStorageMap
from tests.scripts.treasury_metadata_v497 import treasury_runtime

OWNER: Final = SN30_OWNER_HOTKEY
COLD: Final = ss58_encode("22" * 32, 42)
RECIPIENT: Final = ss58_encode("33" * 32, 42)
CUSTODY: Final = ss58_encode("44" * 32, 42)
VALIDATOR: Final = ss58_encode("55" * 32, 42)
PEER: Final = ss58_encode("66" * 32, 42)
VALIDATOR_COLD: Final = ss58_encode("77" * 32, 42)
PEER_COLD: Final = ss58_encode("88" * 32, 42)
BLOCK: Final = 7_654_321
HEAD: Final = "0x" + "ab" * 32
BURN_LIMIT: Final = 4_294_967_301
OWNER_PAIR: Final = f"endure.treasury.v1:{OWNER}:{COLD}"
PUBLISHED: Final = f"{OWNER_PAIR}:200:8000:{RECIPIENT}:{CUSTODY}"
PROPOSED: Final = f"{OWNER_PAIR}:500:7500:{RECIPIENT}:{CUSTODY}"
REVOKED: Final = f"{OWNER_PAIR}:revoke"


@dataclass(frozen=True, slots=True)
class Snapshot:
    owner_hotkey: str = OWNER
    owner_coldkey: str = COLD
    hotkeys: tuple[str, ...] = (OWNER, RECIPIENT, VALIDATOR, PEER)
    coldkeys: tuple[str, ...] = (COLD, CUSTODY, VALIDATOR_COLD, PEER_COLD)
    validator_permit: tuple[bool, ...] = (False, False, True, True)
    block: int = BLOCK
    # Kappa 0.5 as u16; the validator holds 60% of active permitted stake.
    kappa: int = 32_767
    max_validators: int = 64
    active: tuple[bool, ...] = (True, False, True, True)
    total_stake: tuple[Balance, ...] = tuple(
        Balance.from_rao(rao) for rao in (900, 0, 600, 400)
    )


def _info_bytes(payload: str) -> bytes:
    raw = payload.encode("ascii")
    compact_length = ((len(raw) << 2) | 1).to_bytes(2, "little")
    return b"\x04\x88" + compact_length + raw


def _storage_address(name: str, owner: str, netuid: int) -> bytes:
    account = bytes.fromhex(ss58_decode(owner, 42))
    return bytes(xxh128(b"Commitments") + xxh128(name.encode())) + (
        netuid.to_bytes(2, "little") + bytes(two_x64_concat(account)) + b"\xe4"
    )


class OfflineCodec(SubstrateInterface):
    def __init__(self, runtime: Runtime) -> None:
        self._fixture_runtime = runtime
        self.runtime_config = runtime.runtime_config

    def init_runtime(
        self, block_hash: str | None = None, block_id: int | None = None
    ) -> Runtime:
        assert block_hash == HEAD
        return self._fixture_runtime


@pytest.fixture(scope="module")
def runtime() -> Runtime:
    return treasury_runtime()


def subtensor_facts(**changes: object) -> dict[str, object]:
    """Finalized SubtensorModule facts for RECIPIENT and CUSTODY.

    The recipient registered at block 100 and never voted; custody
    auto-stakes to the owner validator; collateral is off.
    """
    facts: dict[str, object] = {
        "MechanismCountCurrent": 1,
        "BlockAtRegistration": 100,
        "LastUpdate": [500, 100, BLOCK - 300, BLOCK - 200],
        "Weights": [],
        "WeightCommits": None,
        "TimelockedWeightCommits": [],
        "AutoStakeDestination": OWNER,
        "CollateralLockShare": 0,
        "MinerCollateral": [],
    }
    return facts | changes


@dataclass(frozen=True, slots=True)
class FinalizedState:
    snapshot: Snapshot = Snapshot()
    payload: str | None = None
    payer: str = COLD
    written: int = BLOCK - 1
    netuid: int = 504
    genesis: str = TESTNET_GENESIS_HASH
    endpoint: str = "wss://test.finney.opentensor.ai:443"
    subtensor: Mapping[str, object] = field(default_factory=subtensor_facts)
    # The update preflight's validator facts, when they differ from ``snapshot``.
    facts: Snapshot | None = None
    # Storage maps whose node lists keys but sends none of their values.
    missing_values: tuple[str, ...] = ()
    # The commit map by epoch, when it holds more than the one epoch of
    # ``subtensor``. By storage name: the map entries whose values a node
    # leaves out of the page that lists them, and those it answers with
    # another entry under a key it did not list.
    commit_epochs: tuple[tuple[int, list[object]], ...] | None = None
    withheld: Mapping[str, frozenset[int]] = field(default_factory=dict)
    swapped: Mapping[str, Mapping[int, tuple[object, object]]] = field(
        default_factory=dict
    )


def _offline_connection(runtime: Runtime, state: FinalizedState) -> Mock:
    owner = state.snapshot.owner_hotkey
    storage: dict[bytes, bytes] = {}
    if state.payload is not None:
        storage[_storage_address("ChannelCommitmentOf", owner, state.netuid)] = (
            (37).to_bytes(8, "little")
            + state.written.to_bytes(4, "little")
            + _info_bytes(state.payload)
        )
        storage[_storage_address("ChannelReservePayerOf", owner, state.netuid)] = (
            bytes.fromhex(ss58_decode(state.payer, 42))
        )

    def query_module(
        module: str, name: str, params: list[int | str], block: int
    ) -> ScaleType | Mock:
        assert block == BLOCK
        if module == "SubtensorModule":
            uid = state.snapshot.hotkeys.index(RECIPIENT)
            assert (
                params
                == {
                    "MechanismCountCurrent": [state.netuid],
                    "BlockAtRegistration": [state.netuid, uid],
                    "LastUpdate": [state.netuid],
                    "Weights": [state.netuid, uid],
                    "WeightCommits": [state.netuid, RECIPIENT],
                    "AutoStakeDestination": [
                        state.snapshot.coldkeys[uid],
                        state.netuid,
                    ],
                    "CollateralLockShare": [state.netuid],
                }[name]
            )
            return Mock(value=state.subtensor[name])
        key = StorageKey.create_from_storage_function(
            module, name, params, runtime.runtime_config, runtime.metadata
        )
        assert key.data is not None
        raw = storage.get(bytes(key.data))
        return key.decode_scale_value(ScaleBytes(raw) if raw is not None else None)

    commits = state.subtensor["TimelockedWeightCommits"]
    epochs = state.commit_epochs
    if epochs is None:
        epochs = ((9, commits),) if commits else ()
    collateral = state.subtensor["MinerCollateral"]
    assert isinstance(collateral, list)
    maps = {
        "TimelockedWeightCommits": PagedStorageMap(list(epochs)),
        "MinerCollateral": PagedStorageMap(collateral, params=2),
    }
    for name in state.missing_values:
        maps[name].values_missing_from_page = 0
    for name, withheld in state.withheld.items():
        maps[name].values_withheld = set(withheld)
    for name, swapped in state.swapped.items():
        maps[name].values_swapped = dict(swapped)

    def init_runtime(
        block_hash: str | None = None, block_id: int | None = None
    ) -> LiteralRuntime:
        assert block_hash == HEAD and block_id is None
        return LiteralRuntime(lambda name: maps[name].params)

    def create_storage_key(
        pallet: str,
        storage_function: str,
        params: list[int | str] | None = None,
        block_hash: str | None = None,
    ) -> object:
        """Map pages are read at HEAD, as validators read them."""
        assert pallet == "SubtensorModule" and block_hash == HEAD
        assert (
            params
            == {
                "TimelockedWeightCommits": [state.netuid],
                "MinerCollateral": [state.netuid, RECIPIENT],
            }[storage_function]
        )
        return maps[storage_function].create_storage_key(
            pallet, storage_function, params, block_hash
        )

    def rpc_request(method: str, params: list[object] | None) -> dict[str, object]:
        """A key listing or storage query of one map page, by its key prefix."""
        assert params is not None
        keys = params[0] if isinstance(params[0], list) else [params[0]]
        name = next(
            name
            for name in maps
            if str(keys[0]).startswith(f"0xSubtensorModule.{name}")
        )
        return maps[name].rpc_request(method, params)

    def metagraph(netuid: int, *, selected_indices: list[int], block: int) -> Snapshot:
        assert netuid == state.netuid
        assert block == BLOCK
        assert {0, 5, 6, 7, 52, 53} <= set(selected_indices)
        if state.facts is not None and 23 in selected_indices:
            return state.facts
        return state.snapshot

    def legacy(
        netuid: int, hotkey: str, block: int
    ) -> dict[str, dict[str, list[dict[str, str]]]]:
        assert (netuid, hotkey, block) == (state.netuid, owner, BLOCK)
        raw = b"endure.burn_bps=6000"
        return {"info": {"fields": [{f"Raw{len(raw)}": f"0x{raw.hex()}"}]}}

    codec = OfflineCodec(runtime)
    # Neither the SDK's own map paging nor ``bt.Subtensor.query_map`` is
    # here: their iterators stop at the first empty page, cursor or not.
    substrate = Mock(
        spec_set=[
            "compose_call",
            "get_chain_finalised_head",
            "get_block_number",
            "init_runtime",
            "create_storage_key",
            "rpc_request",
        ]
    )
    substrate.compose_call.side_effect = codec.compose_call
    substrate.get_chain_finalised_head.return_value = HEAD
    substrate.get_block_number.side_effect = {HEAD: BLOCK}.__getitem__
    substrate.init_runtime.side_effect = init_runtime
    substrate.create_storage_key.side_effect = create_storage_key
    substrate.rpc_request.side_effect = rpc_request
    chain = Mock(
        spec_set=[
            "substrate",
            "chain_endpoint",
            "get_block_hash",
            "get_metagraph_info",
            "query_module",
            "get_commitment_metadata",
            "get_stake",
            "close",
        ]
    )
    chain.substrate = substrate
    chain.chain_endpoint = state.endpoint
    chain.get_block_hash.side_effect = {
        0: state.genesis,
        BLOCK: HEAD,
    }.__getitem__
    chain.get_metagraph_info.side_effect = metagraph
    chain.query_module.side_effect = query_module
    chain.get_commitment_metadata.side_effect = legacy
    return Mock(return_value=chain)


def test_read_reports_only_the_requested_finalized_custody_position(
    runtime: Runtime,
    capsys: pytest.CaptureFixture[str],
) -> None:
    connect = _offline_connection(runtime, FinalizedState(payload=PROPOSED))
    connect.return_value.get_stake.side_effect = (
        lambda coldkey, hotkey, netuid, *, block: {
            (CUSTODY, RECIPIENT, 504, BLOCK): Mock(rao=112_000_004),
        }[(coldkey, hotkey, netuid, block)]
    )
    args = [
        *_args("read"),
        "--position-hotkey",
        RECIPIENT,
        "--position-coldkey",
        CUSTODY,
        "--at-block",
    ]

    assert main([*args, str(BLOCK)], connect=connect) == 0
    assert json.loads(capsys.readouterr().out)["position"] == {
        "hotkey": RECIPIENT,
        "coldkey": CUSTODY,
        "alpha_rao": 112_000_004,
    }
    assert main([*args, str(BLOCK + 1)], connect=connect) == 1
    assert "not finalized" in capsys.readouterr().err


def _args(action: str, netuid: int = 504, *, network: str = "test") -> list[str]:
    args = [action, "--network", network, "--netuid", str(netuid)]
    if action == "update":
        args += [
            "--earned-bps",
            "500",
            "--treasury-bps",
            "7500",
            "--treasury-hotkey",
            RECIPIENT,
            "--custody-coldkey",
            CUSTODY,
            "--upgraded-validator",
            VALIDATOR,
        ]
    if action not in ("read", "preflight"):
        args += ["--max-burn-rao", str(BURN_LIMIT)]
    return args


@pytest.mark.parametrize(
    ("action", "existing", "status", "expected"),
    [
        pytest.param("update", None, "absent", PROPOSED, id="first-publish"),
        pytest.param("update", PUBLISHED, "active", PROPOSED, id="replace"),
        pytest.param("revoke", PUBLISHED, "active", REVOKED, id="revoke"),
    ],
)
def test_write_reports_a_metadata_decodable_unsigned_call(
    runtime: Runtime,
    capsys: pytest.CaptureFixture[str],
    action: str,
    existing: str | None,
    status: str,
    expected: str,
) -> None:
    connect = _offline_connection(runtime, FinalizedState(payload=existing))

    assert main([*_args(action), "--signer-coldkey", COLD], connect=connect) == 0

    captured = capsys.readouterr()
    assert captured.err == ""
    report = json.loads(captured.out)
    assert report["action"] == action
    assert report["status"] == status
    assert report["broadcast"] is False
    assert report["required_signer_coldkey"] == COLD
    assert report["payload"] == expected
    assert report["proposed_targets"] == (
        {"earned_bps": 500, "treasury_bps": 7500, "burn_bps": 2000}
        if action == "update"
        else None
    )
    assert (report["genesis"], report["finalized_block"], report["finalized_hash"]) == (
        TESTNET_GENESIS_HASH,
        BLOCK,
        HEAD,
    )
    call = runtime.runtime_config.create_scale_object(
        "Call", data=ScaleBytes(report["unsigned_call"]), metadata=runtime.metadata
    ).decode(check_remaining=True)
    assert (call["call_module"], call["call_function"]) == (
        "Commitments",
        "set_commitment_to",
    )
    assert {arg["name"]: arg["value"] for arg in call["call_args"]} == {
        "netuid": 504,
        "mecid": 0,
        "channel": 228,
        "hotkey": OWNER,
        "info": {"fields": [{"BigRaw": expected}]},
        "max_burn": BURN_LIMIT,
    }
    assert bytes.fromhex(report["unsigned_call"][2:]) == (
        bytes.fromhex("1203f80100e4" + ss58_decode(OWNER, 42))
        + _info_bytes(expected)
        + BURN_LIMIT.to_bytes(8, "little")
    )


@pytest.mark.parametrize(
    ("payload", "payer", "status"),
    [
        (PROPOSED, COLD, "active"),
        (REVOKED, COLD, "revoked"),
        (None, COLD, "absent"),
        (PROPOSED, CUSTODY, "owner_changed"),
        (f"endure.treasury.v1:{OWNER}:{CUSTODY}:revoke", COLD, "owner_changed"),
        (PROPOSED.replace(".v1:", ".v2:"), COLD, "unknown_version"),
        (PROPOSED.replace(RECIPIENT, "!" * 48), COLD, "invalid"),
    ],
    ids=[
        "readback",
        "revoked",
        "absent",
        "wrong-reserve-payer",
        "stale-payload-owner",
        "unknown-version",
        "invalid-recipient",
    ],
)
def test_read_interprets_finalized_storage_without_composing(
    runtime: Runtime,
    capsys: pytest.CaptureFixture[str],
    payload: str | None,
    payer: str,
    status: str,
) -> None:
    connect = _offline_connection(runtime, FinalizedState(payload=payload, payer=payer))

    assert main(_args("read"), connect=connect) == 0

    report = json.loads(capsys.readouterr().out)
    assert (report["owner_hotkey"], report["owner_coldkey"]) == (OWNER, COLD)
    assert report["status"] == status
    assert report["legacy_targets"] == {
        "earned_bps": 4000,
        "treasury_bps": 0,
        "burn_bps": 6000,
    }
    assert report.get("channel_targets") == (
        {"earned_bps": 500, "treasury_bps": 7500, "burn_bps": 2000}
        if status == "active"
        else None
    )
    assert (
        report.get("treasury_hotkey"),
        report.get("custody_coldkey"),
        report.get("finalized_treasury_uid"),
    ) == ((RECIPIENT, CUSTODY, 1) if status == "active" else (None, None, None))
    assert "unsigned_call" not in report
    connect.return_value.substrate.compose_call.assert_not_called()


def test_read_rejects_a_record_newer_than_its_finalized_snapshot(
    runtime: Runtime,
    capsys: pytest.CaptureFixture[str],
) -> None:
    connect = _offline_connection(
        runtime, FinalizedState(payload=PROPOSED, written=BLOCK + 1)
    )

    assert main(_args("read"), connect=connect) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "after its finalized snapshot" in captured.err


@pytest.mark.parametrize(
    "fields",
    [
        [{"Raw4": "test"}],
        [{"BigRaw": PROPOSED}, {"BigRaw": "another field"}],
        [{"BigRaw": PROPOSED + "\N{SNOWMAN}"}],
        [{"BigRaw": "x" * 513}],
    ],
)
def test_unsupported_field_shapes_cannot_authorize_a_route(
    fields: list[dict[str, str]],
) -> None:
    chain = Mock()
    chain.get_block_hash.return_value = HEAD
    chain.get_metagraph_info.return_value = Snapshot()
    chain.query_module.return_value.value = {"block": BLOCK, "info": {"fields": fields}}

    record = read_treasury_record(chain, 30, (BLOCK, HEAD))

    assert record.status == "invalid" and record.config is None


def test_changed_storage_arity_is_unsupported_but_an_unreadable_rpc_frame_is_not() -> (
    None
):
    chain = Mock()
    chain.get_block_hash.return_value = HEAD
    chain.get_metagraph_info.return_value = Snapshot()
    chain.query_module.side_effect = ValueError(
        "Storage function requires 4 parameters, 3 given"
    )
    assert read_treasury_record(chain, 30, (BLOCK, HEAD)).status == "unsupported"

    chain.query_module.side_effect = json.JSONDecodeError("invalid RPC frame", "<", 0)
    with pytest.raises(json.JSONDecodeError):
        read_treasury_record(chain, 30, (BLOCK, HEAD))


@pytest.mark.parametrize("action", ["update", "revoke"])
def test_write_requires_a_public_signer_argument(action: str) -> None:
    connect = Mock()

    with pytest.raises(SystemExit) as exc:
        main(_args(action), connect=connect)

    assert exc.value.code == 2
    connect.assert_not_called()


@pytest.mark.parametrize("action", ["update", "revoke"])
@pytest.mark.parametrize(
    ("signer", "snapshot"),
    [
        pytest.param(CUSTODY, Snapshot(), id="wrong-signer"),
        pytest.param(
            COLD,
            Snapshot(coldkeys=(CUSTODY, CUSTODY, VALIDATOR_COLD, PEER_COLD)),
            id="owner-not-owned",
        ),
        pytest.param(
            COLD,
            Snapshot(hotkeys=(COLD, RECIPIENT, VALIDATOR, PEER)),
            id="owner-not-registered",
        ),
        pytest.param(
            COLD,
            Snapshot(
                hotkeys=(OWNER, RECIPIENT, VALIDATOR, OWNER),
                coldkeys=(COLD, CUSTODY, VALIDATOR_COLD, COLD),
            ),
            id="duplicate-owner",
        ),
    ],
)
def test_write_refuses_mismatched_finalized_authority_before_composition(
    runtime: Runtime,
    capsys: pytest.CaptureFixture[str],
    action: str,
    signer: str,
    snapshot: Snapshot,
) -> None:
    connect = _offline_connection(runtime, FinalizedState(snapshot=snapshot))

    assert main([*_args(action), "--signer-coldkey", signer], connect=connect) == 1

    result = capsys.readouterr()
    assert result.out == ""
    assert result.err.startswith("treasury:")
    connect.return_value.substrate.compose_call.assert_not_called()


@pytest.mark.parametrize(
    ("genesis", "netuid", "endpoint", "allowed"),
    [
        (MAINNET_GENESIS_HASH, 30, "wss://entrypoint-finney.opentensor.ai:443", True),
        (MAINNET_GENESIS_HASH, 31, "wss://entrypoint-finney.opentensor.ai:443", False),
        (MAINNET_GENESIS_HASH, 504, "ws://127.0.0.1:9944", False),
        (TESTNET_GENESIS_HASH, 503, "ws://127.0.0.1:9944", False),
        (HEAD, 30, "wss://unrecognized.example", False),
        ("0x", 30, "ws://127.0.0.1:9944", False),
        (HEAD, 2, "ws://127.0.0.1:9944", True),
    ],
)
def test_update_uses_observed_genesis_and_actual_endpoint(
    runtime: Runtime,
    capsys: pytest.CaptureFixture[str],
    genesis: str,
    netuid: int,
    endpoint: str,
    allowed: bool,
) -> None:
    connect = _offline_connection(
        runtime, FinalizedState(netuid=netuid, genesis=genesis, endpoint=endpoint)
    )
    result = main([*_args("update", netuid), "--signer-coldkey", COLD], connect=connect)
    captured = capsys.readouterr()
    if allowed:
        assert result == 0
        assert json.loads(captured.out)["netuid"] == netuid
    else:
        assert result == 1 and "treasury update" in captured.err
        connect.return_value.substrate.compose_call.assert_not_called()


@pytest.mark.parametrize(
    ("netuid", "owner", "allowed"),
    [
        (30, OWNER, True),
        (30, CUSTODY, False),
        (31, OWNER, False),
    ],
)
def test_mainnet_read_is_available_but_revoke_requires_the_pinned_owner_and_subnet(
    runtime: Runtime,
    capsys: pytest.CaptureFixture[str],
    netuid: int,
    owner: str,
    allowed: bool,
) -> None:
    snapshot = replace(
        Snapshot(), owner_hotkey=owner, hotkeys=(owner, *Snapshot().hotkeys[1:])
    )
    connect = _offline_connection(
        runtime,
        FinalizedState(snapshot=snapshot, netuid=netuid, genesis=MAINNET_GENESIS_HASH),
    )
    assert main(_args("read", netuid, network="finney"), connect=connect) == 0
    assert json.loads(capsys.readouterr().out)["genesis"] == MAINNET_GENESIS_HASH
    args = [*_args("revoke", netuid, network="finney"), "--signer-coldkey", COLD]
    assert main(args, connect=connect) == (0 if allowed else 1)
    if allowed:
        assert json.loads(capsys.readouterr().out)["payload"] == REVOKED
    else:
        assert "mainnet" in capsys.readouterr().err
        connect.return_value.substrate.compose_call.assert_not_called()


def _mainnet(
    snapshot: Snapshot = Snapshot(),
    payload: str | None = None,
    facts: Mapping[str, object] | None = None,
) -> FinalizedState:
    return FinalizedState(
        snapshot=snapshot,
        payload=payload,
        netuid=30,
        genesis=MAINNET_GENESIS_HASH,
        endpoint="wss://entrypoint-finney.opentensor.ai:443",
        subtensor=subtensor_facts() if facts is None else facts,
    )


def _mainnet_update(*extra: str) -> list[str]:
    return [*_args("update", 30, network="finney"), "--signer-coldkey", COLD, *extra]


def test_mainnet_update_binds_the_pinned_owner_on_subnet_30(
    runtime: Runtime, capsys: pytest.CaptureFixture[str]
) -> None:
    connect = _offline_connection(runtime, _mainnet())

    assert main(_mainnet_update(), connect=connect) == 0

    report = json.loads(capsys.readouterr().out)
    assert (report["genesis"], report["netuid"], report["status"]) == (
        MAINNET_GENESIS_HASH,
        30,
        "absent",
    )
    assert report["payload"] == PROPOSED and report["broadcast"] is False
    assert report["recipient"] == {
        "uid": 1,
        "validator_permit": False,
        "own_stake_rao": 0,
        "auto_stake_destination": OWNER,
        "registered_uids": 4,
        "permit_slots": 64,
        "permitted_uids": 2,
    }
    assert report["upgrade"] == {
        "evidence": "declared versions, finalized stake",
        "kappa_u16": 32_767,
        "declared_validators": [VALIDATOR],
        "not_active_permitted": [],
        "declared_stake_rao": 600,
        "active_permitted_stake_rao": 1000,
    }
    call = runtime.runtime_config.create_scale_object(
        "Call", data=ScaleBytes(report["unsigned_call"]), metadata=runtime.metadata
    ).decode(check_remaining=True)
    args = {arg["name"]: arg["value"] for arg in call["call_args"]}
    assert (args["netuid"], args["channel"], args["hotkey"]) == (30, 228, OWNER)


@pytest.mark.parametrize(
    ("snapshot", "declared", "error"),
    [
        pytest.param(
            replace(
                Snapshot(),
                owner_hotkey=PEER,
                hotkeys=(PEER, RECIPIENT, VALIDATOR, OWNER),
            ),
            (VALIDATOR,),
            "pinned mainnet owner",
            id="unpinned-owner",
        ),
        pytest.param(Snapshot(), (), "more than Kappa", id="no-declared-upgrade"),
        pytest.param(Snapshot(), (PEER,), "more than Kappa", id="minority-upgrade"),
        # The recipient never routes to itself, so its stake adds no support.
        pytest.param(
            replace(
                Snapshot(),
                validator_permit=(False, True, True, True),
                active=(True, True, True, True),
                total_stake=tuple(Balance.from_rao(r) for r in (0, 250, 300, 450)),
            ),
            (RECIPIENT, VALIDATOR),
            "more than Kappa",
            id="recipient-declared",
        ),
        pytest.param(
            replace(Snapshot(), active=(True, False, False, True)),
            (VALIDATOR,),
            "more than Kappa",
            id="inactive-upgrade",
        ),
        pytest.param(
            replace(
                Snapshot(),
                kappa=32_768,
                total_stake=tuple(Balance.from_rao(r) for r in (0, 0, 500, 500)),
            ),
            (VALIDATOR,),
            "more than Kappa",
            id="exactly-half",
        ),
        pytest.param(
            replace(Snapshot(), kappa=0), (VALIDATOR,), "stake evidence", id="no-kappa"
        ),
        pytest.param(
            replace(Snapshot(), coldkeys=(COLD, CUSTODY, CUSTODY, PEER_COLD)),
            (VALIDATOR,),
            "only the treasury hotkey",
            id="custody-owns-voter",
        ),
        pytest.param(
            replace(
                Snapshot(),
                hotkeys=(OWNER, RECIPIENT, VALIDATOR, PEER, "5Extra"),
                coldkeys=(COLD, CUSTODY, VALIDATOR_COLD, PEER_COLD, CUSTODY),
                validator_permit=(False, False, True, True, False),
                active=(True, False, True, True, False),
                total_stake=tuple(Balance.from_rao(r) for r in (0, 0, 600, 400, 0)),
            ),
            (VALIDATOR,),
            "only the treasury hotkey",
            id="custody-owns-miner",
        ),
        pytest.param(
            replace(Snapshot(), coldkeys=(COLD, COLD, VALIDATOR_COLD, PEER_COLD)),
            (VALIDATOR,),
            "neither owner key",
            id="owner-custody",
        ),
    ],
)
def test_mainnet_update_refuses_unsafe_owner_recipient_or_upgrade(
    runtime: Runtime,
    capsys: pytest.CaptureFixture[str],
    snapshot: Snapshot,
    declared: tuple[str, ...],
    error: str,
) -> None:
    connect = _offline_connection(runtime, _mainnet(snapshot))
    args = [
        arg
        for arg in _mainnet_update()
        if arg not in ("--upgraded-validator", VALIDATOR)
    ]
    for hotkey in declared:
        args += ["--upgraded-validator", hotkey]

    assert main(args, connect=connect) == 1

    captured = capsys.readouterr()
    assert captured.out == "" and error in captured.err
    connect.return_value.substrate.compose_call.assert_not_called()


@pytest.mark.parametrize(
    ("snapshot", "facts"),
    [
        pytest.param(
            replace(Snapshot(), coldkeys=(COLD, CUSTODY, "", PEER_COLD)),
            None,
            id="blank-coldkey",
        ),
        pytest.param(
            replace(Snapshot(), coldkeys=(COLD, CUSTODY, "0x" + "77" * 32, PEER_COLD)),
            None,
            id="unknown-coldkey",
        ),
        pytest.param(
            Snapshot(),
            replace(Snapshot(), validator_permit=(False, False, True, None)),
            id="undecoded-permit",
        ),
        pytest.param(
            Snapshot(),
            replace(Snapshot(), active=(True, False, True, None)),
            id="undecoded-active",
        ),
        pytest.param(
            Snapshot(), replace(Snapshot(), active=(1, 0, 1, 1)), id="int-active"
        ),
        pytest.param(
            Snapshot(), replace(Snapshot(), owner_hotkey=PEER), id="owner-hotkey-moved"
        ),
        pytest.param(
            Snapshot(),
            replace(Snapshot(), owner_coldkey=PEER_COLD),
            id="owner-coldkey-moved",
        ),
        pytest.param(
            Snapshot(),
            replace(Snapshot(), coldkeys=(COLD, CUSTODY, PEER_COLD, VALIDATOR_COLD)),
            id="coldkeys-moved",
        ),
        pytest.param(replace(Snapshot(), kappa=True), None, id="bool-kappa"),
    ],
)
def test_update_refuses_partial_or_inconsistent_validator_facts(
    runtime: Runtime,
    capsys: pytest.CaptureFixture[str],
    snapshot: Snapshot,
    facts: Snapshot | None,
) -> None:
    connect = _offline_connection(
        runtime, FinalizedState(snapshot=snapshot, facts=facts)
    )

    assert main([*_args("update"), "--signer-coldkey", COLD], connect=connect) == 1

    captured = capsys.readouterr()
    assert captured.out == ""
    assert "incomplete finalized validator stake evidence" in captured.err
    connect.return_value.substrate.compose_call.assert_not_called()


def test_update_accepts_a_recipient_that_outside_stake_gave_a_permit(
    runtime: Runtime, capsys: pytest.CaptureFixture[str]
) -> None:
    snapshot = replace(
        Snapshot(),
        validator_permit=(False, True, True, True),
        total_stake=tuple(Balance.from_rao(rao) for rao in (900, 50, 600, 400)),
    )
    connect = _offline_connection(runtime, _mainnet(snapshot))

    assert main(_mainnet_update(), connect=connect) == 0

    recipient = json.loads(capsys.readouterr().out)["recipient"]
    assert (recipient["validator_permit"], recipient["own_stake_rao"]) == (True, 50)


@pytest.mark.parametrize(
    ("facts", "error"),
    [
        pytest.param({"LastUpdate": [500, 101, 1, 1]}, "set or committed", id="voted"),
        pytest.param({"Weights": [(2, 65535)]}, "set or committed", id="weight-row"),
        pytest.param(
            {"WeightCommits": [("0x01", 3, 101, 0)]}, "set or committed", id="cr2"
        ),
        pytest.param(
            {"TimelockedWeightCommits": [(RECIPIENT, 101, "0x02", 9)]},
            "set or committed",
            id="pending-cr4",
        ),
        pytest.param({"AutoStakeDestination": None}, "auto-stake", id="no-auto-stake"),
        pytest.param(
            {"AutoStakeDestination": VALIDATOR}, "auto-stake", id="other-validator"
        ),
        pytest.param(
            {"AutoStakeDestination": RECIPIENT}, "auto-stake", id="auto-stake-self"
        ),
        pytest.param({"CollateralLockShare": 1}, "collateral lock share", id="lock"),
        pytest.param(
            {"CollateralLockShare": False}, "collateral lock share", id="lock-bool"
        ),
        pytest.param(
            {"MinerCollateral": [((30, RECIPIENT, CUSTODY), {"locked": 1})]},
            "collateral row",
            id="collateral-row",
        ),
    ],
)
@pytest.mark.parametrize("network", ["mainnet", "testnet"])
def test_update_refuses_a_recipient_whose_pay_would_not_reach_the_owner_validator(
    runtime: Runtime,
    capsys: pytest.CaptureFixture[str],
    facts: dict[str, object],
    error: str,
    network: str,
) -> None:
    state = (
        _mainnet(facts=subtensor_facts(**facts))
        if network == "mainnet"
        else FinalizedState(subtensor=subtensor_facts(**facts))
    )
    args = (
        _mainnet_update()
        if network == "mainnet"
        else [*_args("update"), "--signer-coldkey", COLD]
    )
    connect = _offline_connection(runtime, state)

    assert main(args, connect=connect) == 1

    captured = capsys.readouterr()
    assert captured.out == "" and error in captured.err
    connect.return_value.substrate.compose_call.assert_not_called()


@pytest.mark.parametrize("network", ["mainnet", "testnet"])
def test_update_refuses_a_custody_coldkey_that_is_a_registered_hotkey(
    runtime: Runtime, capsys: pytest.CaptureFixture[str], network: str
) -> None:
    # The treasury hotkey is registered under another validator's hotkey
    # address, which owns nothing else; every other recipient check passes.
    snapshot = replace(Snapshot(), coldkeys=(COLD, PEER, VALIDATOR_COLD, PEER_COLD))
    state = (
        _mainnet(snapshot)
        if network == "mainnet"
        else FinalizedState(snapshot=snapshot)
    )
    args = (
        _mainnet_update()
        if network == "mainnet"
        else [*_args("update"), "--signer-coldkey", COLD]
    )
    args[args.index("--custody-coldkey") + 1] = PEER
    connect = _offline_connection(runtime, state)

    assert main(args, connect=connect) == 1

    captured = capsys.readouterr()
    assert captured.out == ""
    assert "not a hotkey registered on this subnet" in captured.err
    connect.return_value.substrate.compose_call.assert_not_called()


@pytest.mark.parametrize(
    ("payload", "payer", "allowed"),
    [
        pytest.param(None, COLD, True, id="absent"),
        pytest.param(REVOKED, COLD, True, id="revoked"),
        pytest.param(PUBLISHED, COLD, False, id="active"),
        pytest.param(PUBLISHED, CUSTODY, False, id="owner-changed"),
        pytest.param(PUBLISHED.replace(".v1:", ".v2:"), COLD, False, id="unknown"),
        pytest.param(PUBLISHED.replace(RECIPIENT, "!" * 48), COLD, False, id="invalid"),
    ],
)
@pytest.mark.parametrize("network", ["mainnet", "testnet"])
def test_deploy_preflight_refuses_an_unexpected_preexisting_owner_record(
    runtime: Runtime,
    capsys: pytest.CaptureFixture[str],
    payload: str | None,
    payer: str,
    allowed: bool,
    network: str,
) -> None:
    state = (
        replace(_mainnet(payload=payload), payer=payer)
        if network == "mainnet"
        else FinalizedState(payload=payload, payer=payer)
    )
    connect = _offline_connection(runtime, state)
    netuid = 30 if network == "mainnet" else 504

    result = main(_args("preflight", netuid), connect=connect)

    captured = capsys.readouterr()
    if allowed:
        assert result == 0
        assert json.loads(captured.out)["deployment_vote"] == "legacy"
    else:
        assert result == 1 and "unexpected preexisting owner record" in captured.err
    connect.return_value.substrate.compose_call.assert_not_called()


@pytest.mark.parametrize(
    ("state", "netuid", "error"),
    [
        pytest.param(_mainnet(), 31, "scoped to netuid 30", id="mainnet-other-subnet"),
        pytest.param(
            _mainnet(
                replace(
                    Snapshot(),
                    owner_hotkey=PEER,
                    hotkeys=(PEER, RECIPIENT, VALIDATOR, OWNER),
                )
            ),
            30,
            "pinned mainnet owner",
            id="mainnet-unpinned-owner",
        ),
        pytest.param(
            FinalizedState(netuid=503), 503, "testnet subnet 504", id="testnet-503"
        ),
    ],
)
def test_deploy_preflight_is_scoped_to_the_release_targets(
    runtime: Runtime,
    capsys: pytest.CaptureFixture[str],
    state: FinalizedState,
    netuid: int,
    error: str,
) -> None:
    connect = _offline_connection(runtime, replace(state, netuid=netuid))

    assert main(_args("preflight", netuid), connect=connect) == 1
    assert error in capsys.readouterr().err


def test_deploy_preflight_refuses_a_runtime_without_the_channel(
    runtime: Runtime, capsys: pytest.CaptureFixture[str]
) -> None:
    connect = _offline_connection(runtime, _mainnet())
    connect.return_value.query_module.side_effect = StorageFunctionNotFound(
        "no channel storage"
    )

    assert main(_args("preflight", 30), connect=connect) == 1
    assert "no supported treasury channel" in capsys.readouterr().err


def _history_outage(connect: Mock) -> None:
    """Every read of recipient history fails in transport."""
    chain = connect.return_value
    read = chain.query_module.side_effect

    def query_module(
        module: str, name: str, params: list[int | str], block: int
    ) -> object:
        if module == "SubtensorModule":
            raise OSError("history node unreachable")
        return read(module, name, params, block)

    chain.query_module.side_effect = query_module
    chain.substrate.rpc_request.side_effect = OSError("history node unreachable")


@pytest.mark.parametrize(
    ("action", "code", "output"),
    [
        pytest.param("revoke", 0, REVOKED, id="revoke"),
        pytest.param(
            "preflight", 1, "unexpected preexisting owner record", id="preflight"
        ),
        # Only read reports the published recipient's history.
        pytest.param("read", 1, "history node unreachable", id="read"),
    ],
)
def test_owner_actions_do_not_wait_on_the_published_recipients_history(
    runtime: Runtime,
    capsys: pytest.CaptureFixture[str],
    action: str,
    code: int,
    output: str,
) -> None:
    connect = _offline_connection(runtime, FinalizedState(payload=PUBLISHED))
    _history_outage(connect)
    signer = ["--signer-coldkey", COLD] if action == "revoke" else []

    assert main([*_args(action), *signer], connect=connect) == code

    captured = capsys.readouterr()
    if code == 0:
        assert json.loads(captured.out)["payload"] == output
    else:
        assert captured.out == "" and output in captured.err


def test_update_reads_only_the_proposed_recipients_history(
    runtime: Runtime, capsys: pytest.CaptureFixture[str]
) -> None:
    connect = _offline_connection(runtime, FinalizedState(payload=PUBLISHED))
    chain = connect.return_value

    assert main([*_args("update"), "--signer-coldkey", COLD], connect=connect) == 0

    assert json.loads(capsys.readouterr().out)["payload"] == PROPOSED
    names = [call.args[1] for call in chain.query_module.call_args_list]
    assert names.count("BlockAtRegistration") == 1
    # One page each of the commit map and the collateral map, both empty.
    methods = [call.args[0] for call in chain.substrate.rpc_request.call_args_list]
    assert methods == ["state_getKeysPaged"] * 2


@pytest.mark.parametrize(
    ("storage", "entries", "error"),
    [
        pytest.param(
            "TimelockedWeightCommits",
            [(RECIPIENT, 101, "0x02", 9)],
            "set or committed",
            id="commit-keys-without-values",
        ),
        pytest.param(
            "MinerCollateral",
            [((30, RECIPIENT, CUSTODY), {"locked": 1})],
            "MinerCollateral page has a listed key without a value",
            id="collateral-keys-without-values",
        ),
        pytest.param("TimelockedWeightCommits", [], None, id="empty-commit-map"),
        pytest.param("MinerCollateral", [], None, id="empty-collateral-map"),
    ],
)
def test_update_refuses_a_recipient_map_it_cannot_read_to_its_end(
    runtime: Runtime,
    capsys: pytest.CaptureFixture[str],
    storage: str,
    entries: list[object],
    error: str | None,
) -> None:
    # The node withholds every value of the map: it lists a page of keys
    # but answers none of them; an empty map lists no keys at all.
    state = FinalizedState(
        subtensor=subtensor_facts(**{storage: entries}), missing_values=(storage,)
    )
    connect = _offline_connection(runtime, state)

    code = main([*_args("update"), "--signer-coldkey", COLD], connect=connect)

    captured = capsys.readouterr()
    compose = connect.return_value.substrate.compose_call
    if error is None:
        assert code == 0 and json.loads(captured.out)["payload"] == PROPOSED
        compose.assert_called_once()
    else:
        assert code == 1 and captured.out == "" and error in captured.err
        compose.assert_not_called()


@pytest.mark.parametrize(
    ("commits", "voted"),
    [
        # Only an unrelated validator's commit, but the node withholds it.
        pytest.param([(VALIDATOR, 950, "0x02", 9)], True, id="keys-without-values"),
        pytest.param([], False, id="empty-map"),
    ],
)
def test_read_reports_unreadable_recipient_history_as_a_vote(
    runtime: Runtime,
    capsys: pytest.CaptureFixture[str],
    commits: list[object],
    voted: bool,
) -> None:
    state = FinalizedState(
        payload=PROPOSED,
        subtensor=subtensor_facts(TimelockedWeightCommits=commits),
        missing_values=("TimelockedWeightCommits",),
    )
    connect = _offline_connection(runtime, state)

    assert main(_args("read"), connect=connect) == 0

    assert json.loads(capsys.readouterr().out)["recipient_voted"] is voted


_COMMIT_PAGES: Final = [
    # Only the first value of a two-key page arrives; the second key holds
    # the recipient's commit.
    pytest.param(
        ((9, [(VALIDATOR, 950, "0x02", 9)]), (10, [(RECIPIENT, 101, "0x02", 9)])),
        frozenset({1}),
        {},
        True,
        id="recipient-value-withheld",
    ),
    # As many values as listed keys, but the recipient's listed commit is
    # answered by another validator's under a key the node did not list.
    pytest.param(
        ((9, [(VALIDATOR, 950, "0x02", 9)]), (10, [(RECIPIENT, 101, "0x02", 9)])),
        frozenset(),
        {1: (11, [(PEER, 951, "0x02", 9)])},
        True,
        id="recipient-value-under-an-unlisted-key",
    ),
    pytest.param(
        ((9, [(VALIDATOR, 950, "0x02", 9)]), (10, [(PEER, 951, "0x02", 9)])),
        frozenset(),
        {},
        False,
        id="complete-multi-key-page",
    ),
    pytest.param((), frozenset(), {}, False, id="empty-map"),
]


@pytest.mark.parametrize(("epochs", "withheld", "swapped", "voted"), _COMMIT_PAGES)
def test_update_refuses_a_commit_page_missing_a_listed_value(
    runtime: Runtime,
    capsys: pytest.CaptureFixture[str],
    epochs: tuple[tuple[int, list[object]], ...],
    withheld: frozenset[int],
    swapped: Mapping[int, tuple[object, object]],
    voted: bool,
) -> None:
    state = FinalizedState(
        commit_epochs=epochs,
        withheld={"TimelockedWeightCommits": withheld},
        swapped={"TimelockedWeightCommits": swapped},
    )
    connect = _offline_connection(runtime, state)

    code = main([*_args("update"), "--signer-coldkey", COLD], connect=connect)

    captured = capsys.readouterr()
    compose = connect.return_value.substrate.compose_call
    if voted:
        assert code == 1 and captured.out == "" and "set or committed" in captured.err
        compose.assert_not_called()
    else:
        assert code == 0 and json.loads(captured.out)["payload"] == PROPOSED
        compose.assert_called_once()


@pytest.mark.parametrize(("epochs", "withheld", "swapped", "voted"), _COMMIT_PAGES)
def test_read_reports_a_commit_page_missing_a_listed_value_as_a_vote(
    runtime: Runtime,
    capsys: pytest.CaptureFixture[str],
    epochs: tuple[tuple[int, list[object]], ...],
    withheld: frozenset[int],
    swapped: Mapping[int, tuple[object, object]],
    voted: bool,
) -> None:
    state = FinalizedState(
        payload=PROPOSED,
        commit_epochs=epochs,
        withheld={"TimelockedWeightCommits": withheld},
        swapped={"TimelockedWeightCommits": swapped},
    )
    connect = _offline_connection(runtime, state)

    assert main(_args("read"), connect=connect) == 0

    assert json.loads(capsys.readouterr().out)["recipient_voted"] is voted


class _StorageNode(OfflineCodec):
    """Finalized storage at HEAD, served over the node RPCs a map read makes.

    ``answer`` rewrites the [key, value] changes of each storage query.
    """

    def __init__(
        self,
        runtime: Runtime,
        storage: Mapping[str, str],
        answer: Callable[[list[list[str | None]]], list[list[str | None]]],
    ) -> None:
        super().__init__(runtime)
        self.storage = storage
        self.answer = answer
        self.methods: list[str] = []

    def rpc_request(
        self,
        method: str,
        params: list[object] | None,
        result_handler: object = None,
        block_hash: str | None = None,
    ) -> dict[str, object]:
        assert params is not None and result_handler is None and block_hash is None
        self.methods.append(method)
        if method == "state_getKeysPaged":
            prefix, count, start, at = params
            assert isinstance(prefix, str) and isinstance(start, str)
            assert isinstance(count, int) and at == HEAD
            keys = sorted(key for key in self.storage if key.startswith(prefix))
            return {"result": [key for key in keys if key > start][:count]}
        assert method == "state_queryStorageAt"
        keys, at = params
        assert isinstance(keys, list) and at == HEAD
        changes: list[list[str | None]] = [[key, self.storage[key]] for key in keys]
        return {"result": [{"block": HEAD, "changes": self.answer(changes)}]}


def _payer_key(owner: str) -> str:
    return f"0x{_storage_address('ChannelReservePayerOf', owner, 504).hex()}"


def _every_value(changes: list[list[str | None]]) -> list[list[str | None]]:
    return changes


def _validator_withheld(changes: list[list[str | None]]) -> list[list[str | None]]:
    return [change for change in changes if change[0] != _payer_key(VALIDATOR)]


def _validator_under_an_unlisted_key(
    changes: list[list[str | None]],
) -> list[list[str | None]]:
    # As many values as listed keys; the validator's comes back under a key
    # of the same map that the node never listed.
    unlisted = _payer_key(COLD)
    return [
        [unlisted if key == _payer_key(VALIDATOR) else key, value]
        for key, value in changes
    ]


def _owner_repeated(changes: list[list[str | None]]) -> list[list[str | None]]:
    owner = next(change for change in changes if change[0] == _payer_key(OWNER))
    return [
        owner if key == _payer_key(VALIDATOR) else [key, value]
        for key, value in changes
    ]


def _validator_null(changes: list[list[str | None]]) -> list[list[str | None]]:
    return [
        [key, None if key == _payer_key(VALIDATOR) else value] for key, value in changes
    ]


# One page: its key listing, then one storage query for its values.
_ONE_PAGE: Final = ["state_getKeysPaged", "state_queryStorageAt"]


@pytest.mark.parametrize(
    ("owners", "answer", "error", "methods"),
    [
        pytest.param(
            (OWNER, VALIDATOR, PEER),
            _every_value,
            None,
            [*_ONE_PAGE, "state_getKeysPaged"],
            id="complete-multi-key-page",
        ),
        pytest.param(
            (OWNER, VALIDATOR, PEER),
            _validator_withheld,
            "page has a listed key without a value",
            _ONE_PAGE,
            id="value-withheld",
        ),
        pytest.param(
            (OWNER, VALIDATOR, PEER),
            _validator_under_an_unlisted_key,
            "page has a value for an unlisted key",
            _ONE_PAGE,
            id="value-under-an-unlisted-key",
        ),
        pytest.param(
            (OWNER, VALIDATOR, PEER),
            _owner_repeated,
            "page has two values for one listed key",
            _ONE_PAGE,
            id="value-repeated",
        ),
        pytest.param(
            (OWNER, VALIDATOR, PEER),
            _validator_null,
            "page has a listed key without a value",
            _ONE_PAGE,
            id="null-value",
        ),
        pytest.param((), _every_value, None, ["state_getKeysPaged"], id="empty-map"),
    ],
)
def test_map_pages_match_raw_values_to_the_nodes_key_listing(
    runtime: Runtime,
    owners: tuple[str, ...],
    answer: Callable[[list[list[str | None]]], list[list[str | None]]],
    error: str | None,
    methods: list[str],
) -> None:
    storage = {_payer_key(owner): f"0x{ss58_decode(COLD, 42)}" for owner in owners}
    node = _StorageNode(runtime, storage, answer)
    chain = Mock(spec_set=["substrate", "get_block_hash"])
    chain.substrate = node
    chain.get_block_hash.side_effect = {BLOCK: HEAD}.__getitem__
    pages = read_complete_map(
        chain, "Commitments", "ChannelReservePayerOf", [504], BLOCK
    )

    if error is None:
        assert sorted(owner for (owner, _channel), _payer in pages) == sorted(owners)
    else:
        # Raw keys are matched to the listing first: no record is returned.
        with pytest.raises(UnprovableStorageMap, match=error):
            next(pages)
    assert node.methods == methods


@pytest.mark.parametrize(
    "error",
    [
        RemainingScaleBytesNotEmptyException("Current offset: 32 / length: 33"),
        InvalidScaleTypeValueException("Invalid enum index"),
        struct.error("unpack requires a buffer of 8 bytes"),
    ],
    ids=["trailing-bytes", "invalid-value", "truncated-batch"],
)
@pytest.mark.parametrize("read", ["AutoStakeDestination", "get_metagraph_info"])
def test_undecodable_finalized_storage_is_a_clean_refusal(
    runtime: Runtime,
    capsys: pytest.CaptureFixture[str],
    error: Exception,
    read: str,
) -> None:
    connect = _offline_connection(runtime, FinalizedState(payload=PUBLISHED))
    chain = connect.return_value
    if read == "get_metagraph_info":
        chain.get_metagraph_info.side_effect = error
    else:
        query = chain.query_module.side_effect

        def undecodable(
            module: str, name: str, params: list[int | str], block: int
        ) -> object:
            if name == read:
                raise error
            return query(module, name, params, block)

        chain.query_module.side_effect = undecodable

    assert main([*_args("update"), "--signer-coldkey", COLD], connect=connect) == 1

    captured = capsys.readouterr()
    assert captured.out == "" and captured.err.startswith("treasury: ")
    chain.substrate.compose_call.assert_not_called()
