from dataclasses import replace

import bittensor as bt
import pytest

from endure.protocol.consensus_policy import (
    MAINNET_GENESIS_HASH,
    SN30_NETUID,
    SN30_OWNER_HOTKEY,
    TESTNET_GENESIS_HASH,
)
from endure.runtime import treasury_release
from endure.runtime.treasury_release import (
    TreasuryDeployment,
    treasury_deployment_enabled,
)
from endure.storage.repository import Storage
from tests.neurons.test_owner_vote_emission import (
    EARNED,
    publish_burn,
    record_resolved_scores,
)
from tests.neurons.test_treasury_emission import TreasuryReplayChain, _start

STAGING = TreasuryDeployment(
    "testnet", TESTNET_GENESIS_HASH, 504, "testnet", "testnet", False, "test-owner"
)
MAINNET = TreasuryDeployment(
    "mainnet",
    MAINNET_GENESIS_HASH,
    SN30_NETUID,
    "mainnet",
    "mainnet",
    False,
    SN30_OWNER_HOTKEY,
)


def test_compiled_lease_selects_testnet_504_and_pinned_mainnet_sn30() -> None:
    assert treasury_deployment_enabled(STAGING)
    assert treasury_deployment_enabled(MAINNET)


def test_previous_protocol_cannot_route_on_public_networks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(treasury_release, "CURRENT_VERSION_KEY", 2045)
    assert not treasury_deployment_enabled(STAGING)
    assert not treasury_deployment_enabled(replace(STAGING, local_rehearsal=True))
    assert not treasury_deployment_enabled(MAINNET)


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
        replace(STAGING, owner_vote_network="mainnet"),
        replace(STAGING, netuid=SN30_NETUID),
    ],
)
def test_compiled_lease_only_allows_the_selected_testnet_deployment(
    deployment: TreasuryDeployment,
) -> None:
    assert not treasury_deployment_enabled(deployment)


@pytest.mark.parametrize(
    "deployment",
    [
        pytest.param(replace(MAINNET, netuid=31), id="other-netuid"),
        pytest.param(replace(MAINNET, netuid=504), id="testnet-netuid"),
        pytest.param(replace(MAINNET, serving_stage="testnet"), id="testnet-stage"),
        pytest.param(replace(MAINNET, serving_stage=""), id="no-stage"),
        pytest.param(replace(MAINNET, owner_hotkey=None), id="no-owner"),
        pytest.param(replace(MAINNET, owner_hotkey="test-owner"), id="unpinned-owner"),
        pytest.param(replace(MAINNET, local_rehearsal=True), id="rehearsal-flag"),
        pytest.param(replace(MAINNET, chain="dev"), id="dev-class"),
        pytest.param(replace(MAINNET, chain="testnet"), id="testnet-class"),
        pytest.param(replace(MAINNET, chain="unrecognized"), id="unknown-class"),
        pytest.param(
            replace(MAINNET, genesis=TESTNET_GENESIS_HASH), id="testnet-genesis"
        ),
        pytest.param(replace(MAINNET, genesis="0x" + "23" * 32), id="local-genesis"),
        pytest.param(replace(MAINNET, genesis=""), id="no-genesis"),
        pytest.param(replace(MAINNET, owner_vote_network="testnet"), id="testnet-vote"),
        pytest.param(replace(MAINNET, owner_vote_network=None), id="no-owner-vote"),
    ],
)
def test_mainnet_requires_genesis_sn30_pinned_owner_and_mainnet_stage(
    deployment: TreasuryDeployment,
) -> None:
    assert not treasury_deployment_enabled(deployment)


@pytest.mark.parametrize("network", ["testnet", "mainnet"])
def test_release_routes_through_an_outside_permit_and_returns_on_revoke(
    storage: Storage, mock_validator_config: bt.Config, network: str
) -> None:
    testnet = network == "testnet"
    chain = TreasuryReplayChain(
        storage, TESTNET_GENESIS_HASH if testnet else MAINNET_GENESIS_HASH
    )
    chain.netuid = 504 if testnet else SN30_NETUID
    publish_burn(chain, 9800)
    record_resolved_scores(storage, chain)
    validator = _start(chain, mock_validator_config, "test" if testnet else "finney")
    validator.config.endure.serving_stage = network
    legacy = ((1, 2, 176), (1189, 149, 65535))
    revoke = f"endure.treasury.v1:{chain.owner_hotkey}:{chain.owner_coldkey}:revoke"
    steps: list[tuple[str | None, str, tuple[tuple[int, ...], tuple[int, ...]]]] = [
        (None, "absent", legacy),
        (chain.update_text(200, 9800), "active", ((1, 2, 5), (1189, 149, 65535))),
        (
            chain.update_text(200, 8000),
            "active",
            ((1, 2, 5, 176), (1456, 182, 65535, 14745)),
        ),
        (revoke, "revoked", legacy),
        (
            chain.update_text(200, 8000).replace(".v1:", ".v2:"),
            "unknown_version",
            legacy,
        ),
        (None, "absent", legacy),
    ]

    for step, (text, status, vote) in enumerate(steps):
        if step == 2:
            # Someone else's stake gives the never-voting recipient a permit.
            chain.permits[5] = True
        chain.finalize(text)
        validator.set_weights()

        assert chain.submissions[-1] == (*vote, 2046)
        report = validator._emission_allocation
        assert report is not None and report["config_status"] == status
        assert report["finalized_config_block"] == chain.finalized
        chain.confirm_and_pace()

    assert len(chain.submissions) == len(steps)


@pytest.mark.parametrize("stage", ["testnet", ""])
def test_mainnet_without_the_serving_acknowledgement_never_reads_the_channel(
    storage: Storage, mock_validator_config: bt.Config, stage: str
) -> None:
    chain = TreasuryReplayChain(storage, MAINNET_GENESIS_HASH)
    record_resolved_scores(storage, chain)
    validator = _start(chain, mock_validator_config, "finney")
    validator.config.endure.serving_stage = stage
    chain.finalize(chain.update_text(200, 8000))

    validator.set_weights()

    assert chain.submissions == [EARNED]
    assert not chain.reads
    assert getattr(validator, "_emission_allocation", None) is None
