from collections.abc import Callable
from types import SimpleNamespace

import bittensor as bt
import pytest
from async_substrate_interface.errors import StorageFunctionNotFound
from bittensor_wallet import Keypair

from endure.assessment.schemas.subnet_alpha_risk import RISK_SCHEMA_ID
from endure.protocol.consensus_policy import MAINNET_GENESIS_HASH
from endure.runtime.treasury_config import TREASURY_CHANNEL
from endure.storage.repository import Storage
from tests.neurons.test_owner_vote_emission import (
    EARNED,
    OWNER_VOTE_176,
    ReplayChain,
    ReplayValidator,
    advance_past_startup_fence,
    publish_burn,
    record_identical_reveals,
    record_resolved_scores,
    replay_validator,
)


class TreasuryReplayChain(ReplayChain):
    def __init__(self, storage: Storage, genesis: str = "0x" + "23" * 32) -> None:
        super().__init__(storage, genesis=genesis)
        self.hotkeys[5] = Keypair.create_from_uri("//TreasuryTestHotkey").ss58_address
        self.coldkeys[5] = Keypair.create_from_uri("//TreasuryTestColdkey").ss58_address
        self.finalized = 0
        self.finalized_info: SimpleNamespace | None = None
        self.record: object = None
        self.payer = self.owner_coldkey
        self.reads: list[tuple[str, int]] = []
        self.before_prepare: Callable[[], None] | None = None
        self.read_error = False
        self.channel_supported = True
        self.stale_hash = False
        self.before_finality: Callable[[], None] | None = None

    def update_text(self, earned: int, treasury: int) -> str:
        keys = f"{self.hotkeys[5]}:{self.coldkeys[5]}" if treasury else "-:-"
        return f"endure.treasury.v1:{self.owner_hotkey}:{self.owner_coldkey}:{earned}:{treasury}:{keys}"

    def finalize(self, text: str | None) -> None:
        self.finalized = self.block
        self.finalized_info = super().get_metagraph_info(
            self.netuid, selected_indices=[0, 5, 6, 7, 52, 53, 57], block=self.block
        )
        self.record = (
            None
            if text is None
            else {
                "block": self.finalized,
                "deposit": 0,
                "info": {"fields": [{"BigRaw": text}]},
            }
        )
        self.payer = self.owner_coldkey
        self.block += 1

    def finalized_head(self) -> tuple[int, str]:
        if self.before_finality is not None:
            advance = self.before_finality
            self.before_finality = None
            advance()
        return self.finalized, f"0x{self.finalized:064x}"

    def get_block_hash(self, block: int) -> str:
        if block == 0:
            return super().get_block_hash(block)
        assert block == self.finalized
        return "0x" + "ff" * 32 if self.stale_hash else self.finalized_head()[1]

    def get_metagraph_info(
        self, netuid: int, *, selected_indices: list[int], block: int
    ) -> SimpleNamespace:
        if block == self.finalized:
            assert netuid == self.netuid and self.finalized_info is not None
            return self.finalized_info
        if (
            selected_indices in ([0, 5, 6, 7, 52, 53], [0, 5, 6, 7, 52, 53, 57])
            and self.before_prepare is not None
        ):
            self.before_prepare()
        return super().get_metagraph_info(
            netuid, selected_indices=selected_indices, block=block
        )

    def query_module(
        self, module: str, name: str, params: list[int | str], block: int
    ) -> SimpleNamespace:
        self.reads.append((name, block))
        assert (
            module == "Commitments"
            and block == self.finalized
            and self.finalized_info is not None
        )
        assert params == [
            self.netuid,
            self.finalized_info.owner_hotkey,
            TREASURY_CHANNEL,
        ]
        if self.read_error:
            raise OSError("finalized storage offline")
        if not self.channel_supported:
            raise StorageFunctionNotFound("pinned localnet has no treasury channel")
        if name == "ChannelCommitmentOf":
            return SimpleNamespace(value=self.record)
        assert name == "ChannelReservePayerOf"
        return SimpleNamespace(value=self.payer)


def _start(
    chain: TreasuryReplayChain, config: bt.Config, network: str = "local"
) -> ReplayValidator:
    validator = replay_validator(chain.storage, config, chain, network=network)
    validator.config.endure.devnet_owner_vote = network == "local"
    advance_past_startup_fence(validator, chain)
    return validator


@pytest.fixture
def enabled(mock_validator_config: bt.Config) -> None:
    mock_validator_config.endure.devnet_treasury_routing = True


def test_one_validator_applies_successive_finalized_splits_and_revocation(
    storage: Storage, mock_validator_config: bt.Config, enabled: None
) -> None:
    chain = TreasuryReplayChain(storage)
    publish_burn(chain, 9800)
    record_resolved_scores(storage, chain)
    validator = _start(chain, mock_validator_config)
    initial_scores = list(validator.scores)
    chain.finalize(None)
    validator.set_weights()
    assert chain.chain_weights == ((1, 1189), (2, 149), (176, 65535))
    assert validator._emission_allocation["config_status"] == "absent"
    chain.confirm_and_pace()
    for earned, treasury, burn, uids, weights, encoded in (
        (200, 9_800, 0, (1, 2, 5), (1189, 149, 65535), (1338, 0, 65535)),
        (
            200,
            8_000,
            1_800,
            (1, 2, 5, 176),
            (1456, 182, 65535, 14745),
            (1638, 14745, 65535),
        ),
        (200, 0, 9_800, (1, 2, 176), (1189, 149, 65535), (1338, 65535, 0)),
        (10_000, 0, 0, (1, 2), (65535, 8192), (73727, 0, 0)),
        (0, 10_000, 0, (5,), (65535,), (0, 0, 65535)),
        (0, 0, 10_000, (176,), (65535,), (0, 65535, 0)),
    ):
        chain.finalize(chain.update_text(earned, treasury))
        validator.set_weights()

        assert chain.submissions[-1] == (uids, weights, EARNED[2])
        report = validator._emission_allocation
        assert report is not None
        assert (report["earned_bps"], report["burn_bps"], report["treasury_bps"]) == (
            earned,
            burn,
            treasury,
        )
        assert (
            report["encoded_earned_u16"],
            report["encoded_burn_u16"],
            report["encoded_treasury_u16"],
        ) == encoded
        assert (
            report["source"] == "channel"
            and report["finalized_config_block"] == chain.finalized
        )
        assert validator.scores == initial_scores
        batch, *_ = storage.weight_emission_history(RISK_SCHEMA_ID)
        for row in batch["rows"]:
            if row["uid"] in (5, 176):
                assert row["blended_score_text"] is None
        chain.confirm_and_pace()

    chain.finalize(
        f"endure.treasury.v1:{chain.owner_hotkey}:{chain.owner_coldkey}:revoke"
    )
    validator.set_weights()

    assert chain.submissions[-1][:2] == ((1, 2, 176), (1189, 149, 65535))
    assert validator._emission_allocation["config_status"] == "revoked"
    assert len(set(chain.commitment_reads)) == len(chain.submissions)


def test_invalid_or_rotated_records_choose_legacy_not_the_previous_treasury_setting(
    storage: Storage, mock_validator_config: bt.Config, enabled: None
) -> None:
    chain = TreasuryReplayChain(storage)
    record_resolved_scores(storage, chain)
    validator = _start(chain, mock_validator_config)
    proposal = chain.update_text(200, 8000)
    for text, status in (
        (None, "absent"),
        (None, "unsupported"),
        (proposal.replace(".v1:", ".v2:"), "unknown_version"),
        (proposal.replace(":200:", ":-200:"), "invalid"),
        (proposal.replace(":200:", ":2001:"), "invalid"),
        (proposal.replace(chain.owner_hotkey, "old-owner-hotkey"), "owner_changed"),
        (
            proposal.replace(
                chain.coldkeys[5], Keypair.create_from_uri("//OldCustody").ss58_address
            ),
            "recipient_ineligible",
        ),
        (proposal, "owner_changed"),
    ):
        chain.finalize(text)
        chain.channel_supported = status != "unsupported"
        if text == proposal:
            chain.payer = "previous-owner-coldkey"

        validator.set_weights()

        assert chain.submissions[-1] == EARNED
        assert validator._emission_allocation["config_status"] == status
        chain.confirm_and_pace()


@pytest.mark.parametrize("change", ["hotkey", "coldkey", "permit"])
def test_recipient_change_after_planning_refuses_the_prepared_vote(
    storage: Storage, mock_validator_config: bt.Config, enabled: None, change: str
) -> None:
    chain = TreasuryReplayChain(storage)
    record_resolved_scores(storage, chain)
    validator = _start(chain, mock_validator_config)
    chain.finalize(chain.update_text(200, 8000))

    def rotate() -> None:
        if change == "hotkey":
            chain.hotkeys[5] = "new-hotkey"
        elif change == "coldkey":
            chain.coldkeys[5] = "new-coldkey"
        else:
            chain.permits[5] = True

    chain.before_prepare = rotate

    validator.set_weights()

    assert not chain.submissions
    assert (
        storage.weight_emission_history(RISK_SCHEMA_ID)[0]["confirmation_state"]
        == "failed"
    )
    assert validator._emission_blocked_reason == "chain_snapshot_inconsistent"


def test_no_eligible_scores_preserves_owner_fallback_without_reading_channel(
    storage: Storage, mock_validator_config: bt.Config, enabled: None
) -> None:
    chain = TreasuryReplayChain(storage)
    validator = _start(chain, mock_validator_config)
    chain.finalize(chain.update_text(0, 10_000))

    validator.set_weights()

    assert chain.submissions == [OWNER_VOTE_176]
    assert not chain.reads


@pytest.mark.parametrize("gated", [False, True])
def test_release_or_public_chain_gate_leaves_legacy_untouched(
    storage: Storage,
    mock_validator_config: bt.Config,
    gated: bool,
) -> None:
    chain = (
        TreasuryReplayChain(storage, MAINNET_GENESIS_HASH)
        if gated
        else TreasuryReplayChain(storage)
    )
    record_resolved_scores(storage, chain)
    validator = _start(chain, mock_validator_config, "finney" if gated else "local")
    validator.config.endure.devnet_treasury_routing = gated
    chain.finalize(chain.update_text(200, 8000))

    validator.set_weights()

    assert chain.submissions == [EARNED]
    assert not chain.reads
    assert getattr(validator, "_emission_allocation", None) is None


@pytest.mark.parametrize("failure", ["rpc", "stale_hash"])
def test_finalized_config_read_failure_blocks_instead_of_falling_back(
    storage: Storage, mock_validator_config: bt.Config, enabled: None, failure: str
) -> None:
    chain = TreasuryReplayChain(storage)
    record_resolved_scores(storage, chain)
    validator = _start(chain, mock_validator_config)
    chain.finalize(chain.update_text(200, 8000))
    chain.read_error = failure == "rpc"
    chain.stale_hash = failure == "stale_hash"

    validator.set_weights()

    assert not chain.submissions
    assert validator._emission_blocked_reason == (
        "treasury_snapshot_inconsistent"
        if chain.stale_hash
        else "treasury_config_unavailable"
    )
    if chain.stale_hash:
        assert not chain.reads


def test_treasury_and_burn_do_not_change_scored_pool_rounding(
    storage: Storage, mock_validator_config: bt.Config, enabled: None
) -> None:
    chain = TreasuryReplayChain(storage)
    record_identical_reveals(storage, chain)
    validator = _start(chain, mock_validator_config)
    chain.finalize(chain.update_text(200, 9800))

    validator.set_weights()

    [(uids, weights, _)] = chain.submissions
    by_uid = dict(zip(uids, weights, strict=True))
    assert set(by_uid) == {1, 2, 3, 5}
    assert sorted((by_uid[1], by_uid[2])) == [334, 335]
    assert (by_uid[3], by_uid[5]) == (669, 65535)
