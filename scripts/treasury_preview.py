"""Read finalized treasury policy or prepare an unsigned change. Never signs or sends."""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections.abc import Callable, Iterator, Sequence
from contextlib import closing

import bittensor as bt
from async_substrate_interface.errors import SubstrateRequestException

from endure.base.rate_gate import read_complete_map
from endure.protocol.chain_evidence import SCALE_DECODE_ERRORS, UnprovableStorageMap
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
    TreasuryMetagraph,
    TreasuryReadError,
    TreasuryRecord,
    TreasuryShares,
    is_account,
    owner_controls_hotkey,
    read_treasury_record,
    recipient_voted,
    revoke_payload,
    treasury_uid,
)
from endure.runtime.treasury_release import TREASURY_TESTNET_NETUID
from endure.scoring.emission_policy import commitment_text, parse_burn_rate
from endure.utils.logging import safe_error

_MECHANISM_INDEX_STRIDE = 4096
_GENESIS = re.compile(r"0x[0-9a-f]{64}")
_U16_MAX = 65_535
# Netuid, owner keys, block, Kappa, MaxValidators, hotkeys, coldkeys, Active,
# ValidatorPermit and TotalStake at the finalized head.
_VALIDATOR_FACT_INDICES = [0, 5, 6, 7, 23, 29, 52, 53, 56, 57, 69]


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    preview = commands.add_parser("preview", help="calculate target shares offline")
    read = commands.add_parser("read", help="read finalized channel and legacy policy")
    read.add_argument("--at-block", type=int, help="historical finalized block height")
    read.add_argument("--position-hotkey", help="report Alpha stake for this position")
    read.add_argument("--position-coldkey", help="coldkey that owns the position")
    preflight = commands.add_parser(
        "preflight", help="check that a new deployment starts on the legacy split"
    )
    update = commands.add_parser(
        "update", help="prepare unsigned set_commitment_to data"
    )
    revoke = commands.add_parser("revoke", help="prepare unsigned revocation data")
    for command in (preview, update):
        command.add_argument("--earned-bps", type=int, required=True)
        command.add_argument("--treasury-bps", type=int, required=True)
    for command in (read, preflight, update, revoke):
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
    update.add_argument(
        "--upgraded-validator",
        action="append",
        default=[],
        metavar="HOTKEY",
        help="validator hotkey whose latest weights carry this protocol key; repeatable",
    )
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
                recipient_voted=record.recipient_voted,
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


class _CompleteMaps:
    """The chain for treasury reads, with each storage map read to its end.

    The SDK's own iterator would pass over a page of keys without values;
    validators refuse such a map, so the tool reads maps the same way.
    """

    def __init__(self, chain: bt.Subtensor) -> None:
        self.get_block_hash = chain.get_block_hash
        self.get_metagraph_info = chain.get_metagraph_info
        self.query_module = chain.query_module
        self._chain = chain

    def query_map(
        self, module: str, name: str, params: list[int | str], block: int
    ) -> Iterator[tuple[object, object]]:
        return read_complete_map(self._chain, module, name, params, block)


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
    # Only ``read`` reports the active recipient's history. Preflight and
    # revoke need just the channel and its owner; update checks the proposed
    # recipient itself, so a history outage cannot hold up a revocation.
    record = read_treasury_record(
        _CompleteMaps(chain),
        args.netuid,
        (block, head),
        include_recipient_voted=args.action == "read",
    )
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
    elif args.action == "preflight":
        _require_owner_authority(genesis, snapshot)
        _require_deployable(record)
        report["deployment_vote"] = "legacy"
    else:
        _require_owner_authority(genesis, snapshot)
        if args.signer_coldkey != owner_coldkey:
            raise TreasuryConfigError(
                "the proposed signer is not the finalized subnet owner coldkey"
            )
        if record.status == "unsupported":
            raise TreasuryReadError(
                "the finalized runtime has no supported treasury channel"
            )
        if config is not None:
            report.update(_update_preflight(chain, args, record, config))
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


def _require_owner_authority(genesis: str, snapshot: TreasuryMetagraph) -> None:
    if genesis == MAINNET_GENESIS_HASH and snapshot.owner_hotkey != SN30_OWNER_HOTKEY:
        raise TreasuryConfigError(
            "finalized owner hotkey does not match the pinned mainnet owner"
        )
    if not owner_controls_hotkey(snapshot):
        raise TreasuryConfigError(
            "the subnet owner coldkey must own the registered owner hotkey"
        )


def _require_deployable(record: TreasuryRecord) -> None:
    """A new deployment must start on the legacy split, not an old record."""
    if record.status == "unsupported":
        raise TreasuryReadError(
            "the finalized runtime has no supported treasury channel"
        )
    if record.status not in ("absent", "revoked"):
        raise TreasuryConfigError(
            f"unexpected preexisting owner record ({record.status}); "
            "revoke it before deploying"
        )


def _update_preflight(
    chain: bt.Subtensor,
    args: argparse.Namespace,
    record: TreasuryRecord,
    config: TreasuryConfig,
) -> dict[str, object]:
    """Check the recipient and the declared validator upgrade at the same head."""
    block = record.snapshot.block
    facts = chain.get_metagraph_info(
        args.netuid, selected_indices=_VALIDATOR_FACT_INDICES, block=block
    )
    if facts is None or facts.block != block:
        raise TreasuryReadError("missing finalized validator facts")
    snapshot = record.snapshot
    hotkeys = facts.hotkeys
    vectors = (facts.coldkeys, facts.validator_permit, facts.active, facts.total_stake)
    kappa = facts.kappa
    if (
        not hotkeys
        or (facts.owner_hotkey, facts.owner_coldkey)
        != (snapshot.owner_hotkey, snapshot.owner_coldkey)
        or list(hotkeys) != list(snapshot.hotkeys)
        or any(vector is None or len(vector) != len(hotkeys) for vector in vectors)
        or list(facts.coldkeys) != list(snapshot.coldkeys)
        # Custody exclusivity and the Kappa stake sum need every UID's keys,
        # permit and activity, not just the ones that decoded.
        or not all(map(is_account, facts.coldkeys))
        or any(type(flag) is not bool for flag in facts.validator_permit)
        or any(type(flag) is not bool for flag in facts.active)
        or type(kappa) is not int
        or not 0 < kappa <= _U16_MAX
    ):
        raise TreasuryReadError("incomplete finalized validator stake evidence")
    report: dict[str, object] = {}
    if (destination := config.destination) is not None:
        report["recipient"] = _recipient_preflight(
            chain, args.netuid, record.snapshot, facts, destination
        )
    voters = {
        hotkey: facts.total_stake[uid].rao
        for uid, hotkey in enumerate(hotkeys)
        if facts.validator_permit[uid] is True and facts.active[uid] is True
    }
    declared = tuple(dict.fromkeys(args.upgraded_validator))
    # A validator never routes to itself, so a declared recipient votes the
    # legacy split: its stake stays in the total but adds no support.
    recipient = None if destination is None else destination.hotkey
    upgraded = sum(voters.get(hotkey, 0) for hotkey in declared if hotkey != recipient)
    total = sum(voters.values())
    report["upgrade"] = dict(
        evidence="declared versions, finalized stake",
        kappa_u16=kappa,
        declared_validators=list(declared),
        not_active_permitted=[hotkey for hotkey in declared if hotkey not in voters],
        declared_stake_rao=upgraded,
        active_permitted_stake_rao=total,
    )
    if upgraded * _U16_MAX <= kappa * total:
        raise TreasuryConfigError(
            "declared upgraded validators do not hold more than Kappa of "
            f"active permitted stake ({upgraded} of {total} rao)"
        )
    return report


def _recipient_preflight(
    chain: bt.Subtensor,
    netuid: int,
    snapshot: TreasuryMetagraph,
    facts: bt.MetagraphInfo,
    destination: TreasuryDestination,
) -> dict[str, object]:
    """Refuse a recipient validators would not pay, or whose pay would not
    reach the owner validator as custody stake."""
    block, owner_hotkey = snapshot.block, snapshot.owner_hotkey
    uid = treasury_uid(snapshot, destination)
    if uid is None or owner_hotkey is None:
        raise TreasuryConfigError(
            "the treasury hotkey must be registered under the custody coldkey "
            "and be neither owner key"
        )
    owned = [
        hotkey
        for hotkey, coldkey in zip(facts.hotkeys, facts.coldkeys, strict=True)
        if coldkey == destination.coldkey
    ]
    if owned != [destination.hotkey]:
        raise TreasuryConfigError(
            "the custody coldkey must own only the treasury hotkey on this subnet"
        )
    if destination.coldkey in facts.hotkeys:
        raise TreasuryConfigError(
            "the custody coldkey must be a dedicated coldkey, not a hotkey "
            "registered on this subnet"
        )
    if recipient_voted(_CompleteMaps(chain), netuid, uid, destination.hotkey, block):
        raise TreasuryConfigError(
            "the treasury hotkey has set or committed weights, or the chain "
            "can't show it hasn't; validators never pay such a recipient"
        )
    auto_stake = _storage(
        chain, "AutoStakeDestination", [destination.coldkey, netuid], block
    )
    if auto_stake != owner_hotkey:
        raise TreasuryConfigError(
            "the custody coldkey must auto-stake to the owner validator "
            f"{owner_hotkey} on this subnet (set_coldkey_auto_stake_hotkey)"
        )
    lock_share = _storage(chain, "CollateralLockShare", [netuid], block)
    if type(lock_share) is not int or lock_share != 0:
        raise TreasuryConfigError(
            "collateral lock share must be 0: locked collateral stays on the "
            "treasury hotkey instead of reaching the owner validator"
        )
    collateral = read_complete_map(
        chain, "SubtensorModule", "MinerCollateral", [netuid, destination.hotkey], block
    )
    if any(True for _ in collateral):
        raise TreasuryConfigError("the treasury hotkey has a miner collateral row")
    return dict(
        uid=uid,
        validator_permit=facts.validator_permit[uid],
        own_stake_rao=facts.total_stake[uid].rao,
        auto_stake_destination=auto_stake,
        registered_uids=len(facts.hotkeys),
        permit_slots=facts.max_validators,
        permitted_uids=sum(permit is True for permit in facts.validator_permit),
    )


def _storage(
    chain: bt.Subtensor, name: str, params: list[int | str], block: int
) -> object:
    return chain.query_module("SubtensorModule", name, params, block).value


def _require_prepare_authority(
    endpoint: str, args: argparse.Namespace, genesis: str
) -> None:
    if args.action == "read":
        return
    if genesis == MAINNET_GENESIS_HASH:
        if args.netuid != SN30_NETUID:
            raise TreasuryConfigError(
                f"mainnet treasury {args.action} is scoped to netuid {SN30_NETUID}"
            )
        return
    if args.action == "revoke":
        return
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
        f"treasury {args.action} requires mainnet subnet {SN30_NETUID}, "
        f"testnet subnet {TREASURY_TESTNET_NETUID} or an isolated local chain"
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
    except (
        TreasuryReadError,
        SubstrateRequestException,
        OSError,
        ValueError,
        UnprovableStorageMap,
        *SCALE_DECODE_ERRORS,
    ) as error:
        print(f"treasury: {safe_error(error)}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
