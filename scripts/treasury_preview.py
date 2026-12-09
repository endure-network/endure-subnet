"""Read finalized treasury policy or prepare an unsigned change. Never signs or sends."""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections.abc import Callable, Sequence
from contextlib import closing

import bittensor as bt
from async_substrate_interface.errors import SubstrateRequestException

from endure.protocol.consensus_policy import (
    LOCAL_CHAIN_HOSTS,
    MAINNET_GENESIS_HASH,
    SN30_NETUID,
    SN30_OWNER_HOTKEY,
    TESTNET_GENESIS_HASH,
    endpoint_host,
    normalize_genesis_hash,
)
from endure.runtime.treasury_config import (
    TREASURY_CHANNEL,
    TreasuryConfig,
    TreasuryConfigError,
    TreasuryDestination,
    TreasuryReadError,
    TreasuryRecord,
    TreasuryShares,
    owner_controls_hotkey,
    read_treasury_record,
    revoke_payload,
    treasury_uid,
)
from endure.runtime.treasury_release import TREASURY_TESTNET_NETUID
from endure.scoring.emission_policy import commitment_text, parse_burn_rate
from endure.utils.logging import safe_error

_MECHANISM_INDEX_STRIDE = 4096
_GENESIS = re.compile(r"0x[0-9a-f]{64}")


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    preview = commands.add_parser("preview", help="calculate target shares offline")
    read = commands.add_parser("read", help="read finalized channel and legacy policy")
    read.add_argument("--at-block", type=int, help="historical finalized block height")
    read.add_argument("--position-hotkey", help="report Alpha stake for this position")
    read.add_argument("--position-coldkey", help="coldkey that owns the position")
    update = commands.add_parser(
        "update", help="prepare unsigned set_commitment_to data"
    )
    revoke = commands.add_parser("revoke", help="prepare unsigned revocation data")
    for command in (preview, update):
        command.add_argument("--earned-bps", type=int, required=True)
        command.add_argument("--treasury-bps", type=int, required=True)
    for command in (read, update, revoke):
        command.add_argument("--network", required=True)
        command.add_argument("--netuid", type=int, required=True)
    for command in (update, revoke):
        command.add_argument("--max-burn-rao", type=int, default=0)
        command.add_argument(
            "--signer-coldkey",
            required=True,
            help="public address only; no key is loaded",
        )
    update.add_argument("--treasury-hotkey")
    update.add_argument("--custody-coldkey")
    return parser


def _target(shares: TreasuryShares) -> dict[str, int]:
    return dict(
        earned_bps=shares.earned_bps,
        burn_bps=shares.burn_bps,
        treasury_bps=shares.treasury_bps,
    )


def _read_details(
    chain: bt.Subtensor, args: argparse.Namespace, record: TreasuryRecord
) -> dict[str, object]:
    snapshot = record.snapshot
    owner_hotkey = snapshot.owner_hotkey
    if not owner_hotkey:
        raise TreasuryReadError("no finalized owner hotkey")
    legacy = chain.get_commitment_metadata(args.netuid, owner_hotkey, snapshot.block)
    details: dict[str, object] = {
        "legacy_targets": _target(
            TreasuryShares(10_000 - parse_burn_rate(commitment_text(legacy)), 0)
        )
    }
    if record.config is not None:
        details["channel_targets"] = _target(record.config.shares)
        if (destination := record.config.destination) is not None:
            details.update(
                treasury_hotkey=destination.hotkey,
                custody_coldkey=destination.coldkey,
                finalized_treasury_uid=treasury_uid(snapshot, destination),
            )
    if args.position_hotkey is not None:
        position = TreasuryDestination(args.position_hotkey, args.position_coldkey)
        balance = chain.get_stake(
            position.coldkey, position.hotkey, args.netuid, block=snapshot.block
        )
        details["position"] = dict(
            hotkey=position.hotkey, coldkey=position.coldkey, alpha_rao=balance.rao
        )
    return details


def _at_finalized_head(
    chain: bt.Subtensor, args: argparse.Namespace, config: TreasuryConfig | None
) -> None:
    substrate = chain.substrate
    head = substrate.get_chain_finalised_head()
    block = substrate.get_block_number(head)
    if args.action == "read" and args.at_block is not None:
        if not 0 < args.at_block <= block:
            raise TreasuryReadError("requested block is not finalized")
        block = args.at_block
        head = chain.get_block_hash(block)
    genesis = normalize_genesis_hash(chain.get_block_hash(0))
    _require_prepare_authority(chain.chain_endpoint, args, genesis)
    record = read_treasury_record(chain, args.netuid, (block, head))
    snapshot = record.snapshot
    owner_hotkey, owner_coldkey = snapshot.owner_hotkey, snapshot.owner_coldkey
    if not owner_hotkey or not owner_coldkey:
        raise TreasuryReadError("no finalized subnet owner")
    report: dict[str, object] = dict(
        netuid=args.netuid,
        genesis=genesis,
        finalized_block=block,
        finalized_hash=head,
        owner_hotkey=owner_hotkey,
        owner_coldkey=owner_coldkey,
        channel=TREASURY_CHANNEL,
        status=record.status,
    )
    if args.action == "read":
        report.update(_read_details(chain, args, record))
    else:
        if genesis == MAINNET_GENESIS_HASH and owner_hotkey != SN30_OWNER_HOTKEY:
            raise TreasuryConfigError(
                "finalized owner hotkey does not match the pinned mainnet owner"
            )
        if args.signer_coldkey != owner_coldkey:
            raise TreasuryConfigError(
                "the proposed signer is not the finalized subnet owner coldkey"
            )
        if not owner_controls_hotkey(snapshot):
            raise TreasuryConfigError(
                "the subnet owner coldkey must own the registered owner hotkey"
            )
        if record.status == "unsupported":
            raise TreasuryReadError(
                "the finalized runtime has no supported treasury channel"
            )
        if (
            config is not None
            and config.destination is not None
            and treasury_uid(record.snapshot, config.destination) is None
        ):
            raise TreasuryConfigError(
                "treasury recipient is not eligible at the finalized head"
            )
        payload = (
            revoke_payload(owner_hotkey, owner_coldkey)
            if config is None
            else config.payload(owner_hotkey, owner_coldkey)
        )
        params = dict(
            netuid=args.netuid,
            mecid=0,
            channel=TREASURY_CHANNEL,
            hotkey=owner_hotkey,
            info={"fields": [[{"BigRaw": "0x" + payload.encode("ascii").hex()}]]},
            max_burn=args.max_burn_rao,
        )
        call = substrate.compose_call(
            call_module="Commitments",
            call_function="set_commitment_to",
            call_params=params,
            block_hash=head,
        )
        report.update(
            action=args.action,
            unsigned_call=call.data.to_hex(),
            payload=payload,
            proposed_targets=None if config is None else _target(config.shares),
            broadcast=False,
            required_signer_coldkey=owner_coldkey,
        )
        if config is not None and config.shares.earned_bps > 0:
            report["encoding_notice"] = (
                "Amounts are targets. If the current earned bucket rounds to zero, validators use the legacy split and report unencodable."
            )
    print(json.dumps(report, indent=2))


def _require_prepare_authority(
    endpoint: str, args: argparse.Namespace, genesis: str
) -> None:
    if args.action != "update":
        if (
            args.action == "revoke"
            and genesis == MAINNET_GENESIS_HASH
            and args.netuid != SN30_NETUID
        ):
            raise TreasuryConfigError(
                f"mainnet treasury revocation is scoped to netuid {SN30_NETUID}"
            )
        return
    if genesis == MAINNET_GENESIS_HASH:
        raise TreasuryConfigError(
            "unsigned treasury updates are not supported on mainnet"
        )
    if genesis == TESTNET_GENESIS_HASH and args.netuid == TREASURY_TESTNET_NETUID:
        return
    if (
        genesis != TESTNET_GENESIS_HASH
        and _GENESIS.fullmatch(genesis)
        and int(genesis, 16) != 0
        and endpoint_host(endpoint) in LOCAL_CHAIN_HOSTS
    ):
        return
    raise TreasuryConfigError(
        "unsigned treasury updates require testnet subnet 504 or an isolated local chain"
    )


def main(
    argv: Sequence[str] | None = None,
    *,
    connect: Callable[..., bt.Subtensor] = bt.Subtensor,
) -> int:
    args = _parser().parse_args(argv)
    try:
        config = None
        if args.action in ("preview", "update"):
            shares = TreasuryShares(args.earned_bps, args.treasury_bps)
            if args.action == "preview":
                print(json.dumps(_target(shares), indent=2))
                return 0
            hotkey, coldkey = args.treasury_hotkey, args.custody_coldkey
            if (hotkey is None) != (coldkey is None):
                raise TreasuryConfigError("provide both treasury keys")
            config = TreasuryConfig(
                shares, None if hotkey is None else TreasuryDestination(hotkey, coldkey)
            )
        if args.action in ("update", "revoke") and not 0 <= args.max_burn_rao < 1 << 64:
            raise TreasuryConfigError("max burn must be an unsigned u64 in rao")
        if args.action == "read" and (args.position_hotkey is None) != (
            args.position_coldkey is None
        ):
            raise TreasuryConfigError("provide both position keys")
        if not 0 < args.netuid < _MECHANISM_INDEX_STRIDE:
            raise TreasuryConfigError("netuid must be a non-root subnet below 4096")
        with closing(connect(network=args.network)) as chain:
            _at_finalized_head(chain, args, config)
    except (TreasuryReadError, SubstrateRequestException, OSError, ValueError) as error:
        print(f"treasury: {safe_error(error)}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
