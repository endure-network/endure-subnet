from __future__ import annotations

import json
from dataclasses import dataclass, replace
from typing import Final
from unittest.mock import Mock

import pytest
from async_substrate_interface import SubstrateInterface
from async_substrate_interface.types import Runtime
from async_substrate_interface.utils.hasher import two_x64_concat, xxh128
from async_substrate_interface.utils.storage import StorageKey
from scalecodec import ScaleBytes
from scalecodec.base import ScaleType
from scalecodec.utils.ss58 import ss58_decode, ss58_encode

from endure.protocol.consensus_policy import (
    MAINNET_GENESIS_HASH,
    SN30_OWNER_HOTKEY,
    TESTNET_GENESIS_HASH,
)
from endure.runtime.treasury_config import read_treasury_record
from scripts.treasury_preview import main
from tests.scripts.treasury_metadata_v497 import treasury_runtime

OWNER: Final = SN30_OWNER_HOTKEY
COLD: Final = ss58_encode("22" * 32, 42)
RECIPIENT: Final = ss58_encode("33" * 32, 42)
CUSTODY: Final = ss58_encode("44" * 32, 42)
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
    hotkeys: tuple[str, ...] = (OWNER, RECIPIENT)
    coldkeys: tuple[str, ...] = (COLD, CUSTODY)
    validator_permit: tuple[bool, ...] = (False, False)
    block: int = BLOCK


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


@dataclass(frozen=True, slots=True)
class FinalizedState:
    snapshot: Snapshot = Snapshot()
    payload: str | None = None
    payer: str = COLD
    written: int = BLOCK - 1
    netuid: int = 504
    genesis: str = TESTNET_GENESIS_HASH
    endpoint: str = "wss://test.finney.opentensor.ai:443"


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
    ) -> ScaleType:
        assert block == BLOCK
        key = StorageKey.create_from_storage_function(
            module, name, params, runtime.runtime_config, runtime.metadata
        )
        assert key.data is not None
        raw = storage.get(bytes(key.data))
        return key.decode_scale_value(ScaleBytes(raw) if raw is not None else None)

    def metagraph(netuid: int, *, selected_indices: list[int], block: int) -> Snapshot:
        assert netuid == state.netuid
        assert block == BLOCK
        assert {0, 5, 6, 7, 52, 53, 57} <= set(selected_indices)
        return state.snapshot

    def legacy(
        netuid: int, hotkey: str, block: int
    ) -> dict[str, dict[str, list[dict[str, str]]]]:
        assert (netuid, hotkey, block) == (state.netuid, owner, BLOCK)
        raw = b"endure.burn_bps=6000"
        return {"info": {"fields": [{f"Raw{len(raw)}": f"0x{raw.hex()}"}]}}

    codec = OfflineCodec(runtime)
    substrate = Mock(
        spec_set=["compose_call", "get_chain_finalised_head", "get_block_number"]
    )
    substrate.compose_call.side_effect = codec.compose_call
    substrate.get_chain_finalised_head.return_value = HEAD
    substrate.get_block_number.side_effect = {HEAD: BLOCK}.__getitem__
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
        ]
    if action != "read":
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
        pytest.param(COLD, Snapshot(coldkeys=(CUSTODY, CUSTODY)), id="owner-not-owned"),
        pytest.param(
            COLD, Snapshot(hotkeys=(COLD, RECIPIENT)), id="owner-not-registered"
        ),
        pytest.param(
            COLD,
            Snapshot(
                hotkeys=(OWNER, RECIPIENT, OWNER),
                coldkeys=(COLD, CUSTODY, COLD),
                validator_permit=(False, False, False),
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
        (MAINNET_GENESIS_HASH, 30, "ws://127.0.0.1:9944", False),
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
        assert result == 1 and "unsigned treasury updates" in captured.err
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
    snapshot = replace(Snapshot(), owner_hotkey=owner, hotkeys=(owner, RECIPIENT))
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
