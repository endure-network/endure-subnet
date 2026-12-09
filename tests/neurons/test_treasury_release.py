from dataclasses import replace

import bittensor as bt
import pytest

from endure.protocol.consensus_policy import MAINNET_GENESIS_HASH, TESTNET_GENESIS_HASH
from endure.runtime import treasury_release
from endure.runtime.treasury_release import (
    TreasuryDeployment,
    treasury_deployment_enabled,
)
from endure.storage.repository import Storage
from tests.neurons.test_owner_vote_emission import EARNED, record_resolved_scores
from tests.neurons.test_treasury_emission import TreasuryReplayChain, _start

STAGING = TreasuryDeployment(
    "testnet", TESTNET_GENESIS_HASH, 504, "testnet", "testnet", False
)


def test_previous_protocol_cannot_route_on_public_testnet(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(treasury_release, "CURRENT_VERSION_KEY", 2045)
    assert not treasury_deployment_enabled(STAGING)
    assert not treasury_deployment_enabled(replace(STAGING, local_rehearsal=True))


@pytest.mark.parametrize(
    "deployment",
    [
        replace(STAGING, netuid=503),
        replace(
            STAGING, chain="mainnet", genesis=MAINNET_GENESIS_HASH, local_rehearsal=True
        ),
        replace(
            STAGING, chain="dev", genesis=MAINNET_GENESIS_HASH, local_rehearsal=True
        ),
        replace(STAGING, chain="dev", local_rehearsal=True),
        replace(STAGING, genesis="0xunknown"),
        replace(STAGING, serving_stage="mainnet"),
        replace(STAGING, owner_vote_network=None),
    ],
)
def test_compiled_lease_only_allows_the_selected_testnet_deployment(
    deployment: TreasuryDeployment,
) -> None:
    assert not treasury_deployment_enabled(deployment)


def test_staging_release_votes_legacy_until_finalized_owner_activation(
    storage: Storage,
    mock_validator_config: bt.Config,
) -> None:
    chain = TreasuryReplayChain(storage, TESTNET_GENESIS_HASH)
    chain.netuid = 504
    record_resolved_scores(storage, chain)
    validator = _start(chain, mock_validator_config, "test")
    validator.config.endure.serving_stage = "testnet"

    chain.finalize(None)
    validator.set_weights()
    assert chain.submissions == [EARNED]
    chain.confirm_and_pace()
    chain.finalize(chain.update_text(200, 9800))
    validator.set_weights()

    assert chain.chain_weights == ((1, 1189), (2, 149), (5, 65535))
    assert chain.submissions[-1][2] == 2046
