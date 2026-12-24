"""Network and release selection for treasury routing."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Final

from endure.protocol.consensus_policy import (
    MAINNET_GENESIS_HASH,
    SN30_NETUID,
    SN30_OWNER_HOTKEY,
    TESTNET_GENESIS_HASH,
    ChainClass,
    OwnerVoteNetwork,
    normalize_genesis_hash,
)
from endure.protocol.version_contract import CURRENT_VERSION_KEY, TREASURY_LEASE_KEY

TREASURY_TESTNET_NETUID: Final = 504


@dataclass(frozen=True, slots=True)
class TreasuryDeployment:
    chain: ChainClass
    genesis: str
    netuid: int
    owner_vote_network: OwnerVoteNetwork | None
    serving_stage: str
    local_rehearsal: bool
    owner_hotkey: str | None


def treasury_deployment_enabled(deployment: TreasuryDeployment) -> bool:
    """Allow reads only on the leased release's exact public deployments.

    Mainnet needs SN30, its pinned owner hotkey, and the serving acknowledgement;
    testnet needs subnet 504. The local rehearsal flag never opens a public chain.
    """
    if not deployment.genesis or deployment.owner_vote_network is None:
        return False
    genesis = normalize_genesis_hash(deployment.genesis)
    leased = CURRENT_VERSION_KEY == TREASURY_LEASE_KEY
    if deployment.owner_vote_network == "mainnet":
        return (
            leased
            and genesis == MAINNET_GENESIS_HASH
            and deployment.chain == "mainnet"
            and deployment.netuid == SN30_NETUID
            and deployment.serving_stage == "mainnet"
            and deployment.owner_hotkey == SN30_OWNER_HOTKEY
            and not deployment.local_rehearsal
        )
    if genesis == MAINNET_GENESIS_HASH or deployment.chain == "mainnet":
        return False
    if genesis != TESTNET_GENESIS_HASH:
        return deployment.chain == "dev" and deployment.local_rehearsal
    return (
        leased
        and deployment.chain == "testnet"
        and deployment.netuid == TREASURY_TESTNET_NETUID
        and deployment.serving_stage == "testnet"
    )
