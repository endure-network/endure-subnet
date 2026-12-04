"""Network and release selection for treasury routing; never selects mainnet."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Final

from endure.protocol.consensus_policy import (
    MAINNET_GENESIS_HASH,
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


def treasury_deployment_enabled(deployment: TreasuryDeployment) -> bool:
    if not deployment.genesis or deployment.owner_vote_network != "testnet":
        return False
    genesis = normalize_genesis_hash(deployment.genesis)
    if genesis == MAINNET_GENESIS_HASH or deployment.chain == "mainnet":
        return False
    if genesis != TESTNET_GENESIS_HASH:
        return deployment.chain == "dev" and deployment.local_rehearsal
    return (
        CURRENT_VERSION_KEY == TREASURY_LEASE_KEY
        and deployment.chain == "testnet"
        and deployment.netuid == TREASURY_TESTNET_NETUID
        and deployment.serving_stage == "testnet"
    )
