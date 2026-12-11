import contextlib
from dataclasses import replace
from decimal import Decimal
from types import SimpleNamespace
from typing import NoReturn
from unittest.mock import MagicMock

import bittensor as bt
import pytest

from endure.base.rate_gate import (
    AdaptiveRpcGate,
    ChainRpcRestartRequired,
    ChainRpcStalled,
    RateLimited,
)
from endure.protocol.consensus_policy import TESTNET_GENESIS_HASH
from endure.runtime.treasury_emission import TreasuryEmissionBlocked
from endure.scoring.emission_policy import EmissionBlocked
from endure.scoring.weight_processing import chain_weight_vector
from endure.scoring.weights import normalize_weights
from endure.storage.repository import Storage
from tests.neurons.test_emission_health import _client
from tests.neurons.test_owner_vote_emission import (
    EARNED,
    OWNER_VOTE_176,
    ReplayValidator,
    publish_burn,
    record_resolved_scores,
)
from tests.neurons.test_treasury_emission import (
    ROUTED_8000,
    TreasuryReplayChain,
    _start,
)
from tests.neurons.test_treasury_emission import (
    enabled as enabled,
)


def test_positive_blended_prediction_disqualifies_even_at_zero_pooled_weight(
    storage: Storage,
    mock_validator_config: bt.Config,
    enabled: None,
) -> None:
    chain = TreasuryReplayChain(storage)
    voter_one, voter_two, recipient = (chain.hotkeys[i] for i in (1, 2, 5))
    blended = {voter_one: Decimal(1), voter_two: Decimal(1), recipient: Decimal("0.01")}
    pool = (voter_one, voter_two, recipient)
    pooled = normalize_weights(blended, pools=(pool,))
    validator = _start(chain, mock_validator_config)
    validator._vertical_runtime = SimpleNamespace(
        round_program=SimpleNamespace(
            weights=lambda: pooled, blended_scores=lambda: blended
        ),
        pools=lambda: (pool,),
    )
    chain.finalize(chain.update_text(200, 9800))

    validator.set_weights()

    assert validator.scores[5] == Decimal(0)
    assert chain.chain_weights == ((1, 65535), (2, 65535))
    assert validator._emission_allocation["config_status"] == "recipient_ineligible"


@pytest.mark.parametrize(
    "problem",
    [
        "voted",
        "custody_missing",
        "history_malformed",
        "owner_changed",
        "payer_migrated",
    ],
)
def test_recipient_ineligibility_is_distinct_from_unknown_chain_facts(
    storage: Storage,
    mock_validator_config: bt.Config,
    enabled: None,
    problem: str,
) -> None:
    chain = TreasuryReplayChain(storage)
    record_resolved_scores(storage, chain)
    validator = _start(chain, mock_validator_config)
    if problem == "voted":
        chain.histories[0]["LastUpdate"] = chain.registered_at + 1
    elif problem == "history_malformed":
        chain.histories[0]["Weights"] = "not-a-row"
    proposal = chain.update_text(200, 8000)
    if problem == "payer_migrated":
        chain.owner_coldkey = chain.coldkeys[176] = "successor-coldkey"
    chain.finalize(proposal)
    assert chain.finalized_info is not None
    if problem == "custody_missing":
        chain.finalized_info.coldkeys[5] = ""
    elif problem == "owner_changed":
        chain.owner_coldkey = chain.coldkeys[176] = "head-owner-coldkey"

    validator.set_weights()

    if problem == "custody_missing":
        assert not chain.submissions
        assert validator._emission_blocked_reason == "treasury_snapshot_inconsistent"
    else:
        assert chain.submissions == [EARNED]
        assert validator._emission_allocation["config_status"] == (
            "recipient_ineligible"
            if problem in ("voted", "history_malformed")
            else "owner_changed"
        )


def test_voter_only_score_does_not_read_treasury_configuration(
    storage: Storage,
    mock_validator_config: bt.Config,
    enabled: None,
) -> None:
    chain = TreasuryReplayChain(storage)
    chain.hotkeys[0], chain.hotkeys[1] = chain.hotkeys[1], chain.hotkeys[0]
    record_resolved_scores(storage, chain)
    chain.hotkeys[0], chain.hotkeys[1] = chain.hotkeys[1], chain.hotkeys[0]
    chain.coldkeys[2] = chain.owner_coldkey
    validator = _start(chain, mock_validator_config)
    chain.finalize(chain.update_text(0, 10_000))
    chain.read_error = True

    validator.set_weights()

    assert chain.submissions == [((0,), (65535,), EARNED[2])]
    assert not chain.reads
    assert validator._emission_allocation["config_status"] == "no_eligible_scores"


@pytest.mark.parametrize("stage", ["planning", "submission"])
def test_treasury_vote_refuses_unknown_earned_miner_custody(
    storage: Storage,
    mock_validator_config: bt.Config,
    enabled: None,
    stage: str,
) -> None:
    chain = TreasuryReplayChain(storage)
    record_resolved_scores(storage, chain)
    validator = _start(chain, mock_validator_config)
    chain.finalize(chain.update_text(200, 9800))

    def lose_custody() -> None:
        chain.coldkeys[1] = ""

    if stage == "planning":
        lose_custody()
    else:
        chain.before_prepare = lose_custody
    validator.set_weights()

    assert not chain.submissions
    assert validator._emission_blocked_reason == "treasury_snapshot_inconsistent"


@pytest.mark.parametrize("future", [False, True])
def test_future_write_height_blocks_even_when_the_payload_is_malformed(
    storage: Storage,
    mock_validator_config: bt.Config,
    enabled: None,
    future: bool,
) -> None:
    chain = TreasuryReplayChain(storage)
    record_resolved_scores(storage, chain)
    validator = _start(chain, mock_validator_config)
    chain.finalize("malformed")
    if future:
        assert isinstance(chain.record, dict)
        chain.record["block"] = chain.finalized + 1

    validator.set_weights()

    if future:
        assert not chain.submissions
        assert validator._emission_blocked_reason == "treasury_snapshot_inconsistent"
    else:
        assert chain.submissions == [EARNED]
        assert validator._emission_allocation["config_status"] == "invalid"


def _off_policy(chain: TreasuryReplayChain, revoked: bool) -> str | None:
    return (
        f"endure.treasury.v1:{chain.owner_hotkey}:{chain.owner_coldkey}:revoke"
        if revoked
        else None
    )


@pytest.mark.parametrize("revoked", [False, True])
def test_off_policy_needs_no_treasury_registration(
    storage: Storage,
    mock_validator_config: bt.Config,
    *,
    revoked: bool,
) -> None:
    chain = TreasuryReplayChain(storage, TESTNET_GENESIS_HASH)
    chain.netuid = 504
    chain.hotkeys[5], chain.coldkeys[5] = "unrelated-hotkey", ""
    publish_burn(chain, 9800)
    record_resolved_scores(storage, chain)
    validator = _start(chain, mock_validator_config, "test")
    validator.config.endure.serving_stage = "testnet"
    chain.finalize(_off_policy(chain, revoked))

    validator.set_weights()

    assert chain.chain_weights == ((1, 1189), (2, 149), (176, 65535))
    report = validator._emission_allocation
    assert report["config_status"] == ("revoked" if revoked else "absent")
    assert report["treasury_hotkey"] is None


@pytest.mark.parametrize("revoked", [False, True])
@pytest.mark.parametrize("stage", ["planning", "submission"])
def test_missing_paid_custody_skips_only_the_attempt_not_the_off_policy(
    storage: Storage,
    mock_validator_config: bt.Config,
    stage: str,
    *,
    revoked: bool,
) -> None:
    chain = TreasuryReplayChain(storage, TESTNET_GENESIS_HASH)
    chain.netuid = 504
    publish_burn(chain, 9800)
    record_resolved_scores(storage, chain)
    validator = _start(chain, mock_validator_config, "test")
    validator.config.endure.serving_stage = "testnet"
    chain.finalize(_off_policy(chain, revoked))
    owner_record = chain.record
    custody = chain.coldkeys[1]
    if stage == "planning":
        chain.coldkeys[1] = ""
    else:
        chain.before_prepare = lambda: chain.coldkeys.__setitem__(1, "")

    validator.set_weights()

    assert not chain.submissions
    assert validator._emission_blocked_reason == "treasury_snapshot_inconsistent"
    chain.before_prepare = None
    chain.coldkeys[1] = custody
    chain.block += 1
    validator.set_weights()

    assert chain.record == owner_record
    assert chain.chain_weights == ((1, 1189), (2, 149), (176, 65535))
    assert validator._emission_allocation["config_status"] == (
        "revoked" if revoked else "absent"
    )


def test_finality_advancing_past_planning_head_replans_on_same_attempt(
    storage: Storage,
    mock_validator_config: bt.Config,
    enabled: None,
) -> None:
    chain = TreasuryReplayChain(storage)
    record_resolved_scores(storage, chain)
    validator = _start(chain, mock_validator_config)
    old_head = chain.block

    def advance() -> None:
        chain.block += 2
        chain.finalize(chain.update_text(200, 8000))

    chain.before_finality = advance

    validator.set_weights()

    assert chain.chain_weights == ((1, 1456), (2, 182), (5, 65535), (176, 14745))
    assert validator._emission_allocation["finalized_config_block"] == old_head + 2


def test_encoded_zero_earned_bucket_falls_back_and_reports_requested_split(
    storage: Storage,
    mock_validator_config: bt.Config,
    enabled: None,
) -> None:
    chain = TreasuryReplayChain(storage)
    validator = _start(chain, mock_validator_config)
    miners = {chain.hotkeys[uid]: Decimal(1) for uid in range(10, 30)}
    validator._vertical_runtime = SimpleNamespace(
        round_program=SimpleNamespace(
            weights=lambda: normalize_weights(miners), blended_scores=lambda: miners
        ),
        pools=tuple,
    )
    chain.finalize(chain.update_text(1, 9800))

    validator.set_weights()

    assert chain.chain_weights == tuple((uid, 65535) for uid in range(10, 30))
    report = validator._emission_allocation
    assert (
        report is not None
        and report["source"] == "legacy"
        and report["config_status"] == "unencodable"
    )
    assert (report["requested_earned_bps"], report["requested_treasury_bps"]) == (
        1,
        9800,
    )
    assert (report["earned_bps"], report["encoded_treasury_u16"]) == (10_000, 0)


def test_owner_vote_without_scores_withholds_entire_pool(
    storage: Storage,
    mock_validator_config: bt.Config,
    enabled: None,
) -> None:
    chain = TreasuryReplayChain(storage)
    record_resolved_scores(storage, chain)
    chain.coldkeys[1] = chain.coldkeys[2] = chain.owner_coldkey
    validator = _start(chain, mock_validator_config)
    chain.finalize(chain.update_text(0, 10_000))

    validator.set_weights()

    assert chain.submissions == [OWNER_VOTE_176]
    assert not chain.reads


@pytest.mark.parametrize("earned_units", [0, 20_000])
def test_anomalous_prepared_encoding_never_broadcasts(
    storage: Storage,
    mock_validator_config: bt.Config,
    enabled: None,
    monkeypatch: pytest.MonkeyPatch,
    earned_units: int,
) -> None:
    chain = TreasuryReplayChain(storage)
    record_resolved_scores(storage, chain)
    validator = _start(chain, mock_validator_config)
    chain.finalize(chain.update_text(200, 9800))

    def alter(*args, **kwargs):
        vector = chain_weight_vector(*args, **kwargs)
        return replace(
            vector,
            uint_uids=(1, 5) if earned_units else (5,),
            uint_weights=(earned_units, 65535) if earned_units else (65535,),
        )

    monkeypatch.setattr("endure.base.validator.chain_weight_vector", alter)

    validator.set_weights()

    assert chain.submissions == []
    assert validator._emission_blocked_reason == "owner_vote_vector_invalid"
    assert validator._emission_allocation is None


def _serve_health(validator: ReplayValidator, chain: TreasuryReplayChain) -> None:
    """Give a replay validator the runtime state its /health route reads."""
    validator.rpc_gate = AdaptiveRpcGate()
    validator._service = MagicMock(
        consecutive_universe_failures=0,
        last_universe_error=None,
        consecutive_resolution_failures=0,
        last_resolution_error=None,
        consecutive_empty_scored_rounds=0,
        last_empty_scored_round=None,
    )
    validator._started_monotonic = 0.0
    validator._process_started_at = "2026-09-24T00:00:00Z"
    validator._tick_failures = 0
    validator._last_tick_ok = validator._last_tick_error = None
    validator._last_set_weights_ok = None
    validator.metagraph.validator_permit = chain.permits
    validator._mark_tick_progress()


def test_health_clears_allocation_after_refusal_and_when_disabled(
    storage: Storage,
    mock_validator_config: bt.Config,
    enabled: None,
) -> None:
    chain = TreasuryReplayChain(storage)
    record_resolved_scores(storage, chain)
    validator = _start(chain, mock_validator_config)
    _serve_health(validator, chain)
    with _client(validator) as client:
        chain.finalize(chain.update_text(200, 8000))
        validator.set_weights()
        report = client.get("/health").json()["runtime"]["emission_allocation"]
        assert (report["earned_bps"], report["burn_bps"], report["treasury_bps"]) == (
            200,
            1800,
            8000,
        )
        assert report["encoded_treasury_u16"] == 65535
        chain.confirm_and_pace()
        chain.finalize(chain.update_text(200, 8000))
        chain.before_prepare = lambda: chain.coldkeys.__setitem__(5, "new-coldkey")
        validator.set_weights()
        runtime = client.get("/health").json()["runtime"]
        assert runtime["emission_blocked_reason"] == "chain_snapshot_inconsistent"
        assert "emission_allocation" not in runtime
        chain.before_prepare = None
        chain.coldkeys[5] = chain.finalized_info.coldkeys[5]
        chain.finalize(chain.update_text(200, 8000))
        validator.set_weights()
        assert (
            client.get("/health").json()["runtime"]["emission_allocation"]["source"]
            == "channel"
        )
        validator.config.neuron.disable_set_weights = True
        runtime = client.get("/health").json()["runtime"]
        assert runtime["emission_mode"] == "disabled"
        assert "emission_allocation" not in runtime


def _due_weight_syncs(
    validator: ReplayValidator,
    chain: TreasuryReplayChain,
    monkeypatch: pytest.MonkeyPatch,
) -> list[str]:
    """Make each sync() run only the due weight attempt, at essential priority.

    Returns the reasons the validator records as it blocks emission.
    """
    chain.priority = lambda _priority: contextlib.nullcontext()
    monkeypatch.setattr(validator, "check_registered", lambda: None)
    monkeypatch.setattr(validator, "should_sync_metagraph", lambda: False)
    monkeypatch.setattr(validator, "should_set_weights", lambda: True)
    monkeypatch.setattr(validator, "save_state", lambda: None)
    reasons: list[str] = []
    block_emission = validator._block_emission

    def record(
        blocked: EmissionBlocked | TreasuryEmissionBlocked, block: int | None
    ) -> None:
        reasons.append(blocked.reason)
        block_emission(blocked, block)

    monkeypatch.setattr(validator, "_block_emission", record)
    return reasons


def _gate_signal(name: str) -> Exception:
    if name == "rate_limited":
        return RateLimited(retry_after_monotonic=5.0, provider_limited=True)
    if name == "stalled":
        return ChainRpcStalled(operation_name="query_module", timeout_seconds=90.0)
    return ChainRpcRestartRequired(abandoned_generations=3)


def _sync_through(validator: ReplayValidator, error: Exception) -> None:
    """sync() backs off a throttle; a stall or restart reaches the loop as is."""
    throttles = validator._consecutive_provider_throttles
    if isinstance(error, RateLimited):
        # The throttle is counted, the attempt not.
        validator.sync()
        assert validator._consecutive_provider_throttles == throttles + 1
    else:
        with pytest.raises(type(error)) as raised:
            validator.sync()
        assert raised.value is error


_SIGNALS = ["rate_limited", "stalled", "restart_required"]


@pytest.mark.parametrize("read", ["finalized_head", "recipient_history"])
@pytest.mark.parametrize("signal", _SIGNALS)
def test_gate_signal_on_a_treasury_read_clears_the_reported_allocation(
    storage: Storage,
    mock_validator_config: bt.Config,
    enabled: None,
    monkeypatch: pytest.MonkeyPatch,
    read: str,
    signal: str,
) -> None:
    chain = TreasuryReplayChain(storage)
    record_resolved_scores(storage, chain)
    validator = _start(chain, mock_validator_config)
    _serve_health(validator, chain)
    reasons = _due_weight_syncs(validator, chain, monkeypatch)
    error = _gate_signal(signal)

    def gate_signal() -> None:
        raise error

    with _client(validator) as client:
        chain.finalize(chain.update_text(200, 8000))
        validator.sync()
        allocation = client.get("/health").json()["runtime"]["emission_allocation"]
        assert allocation["treasury_bps"] == 8000
        attempted = validator._last_weights_attempt
        chain.confirm_and_pace()
        chain.finalize(chain.update_text(200, 8000))
        if read == "finalized_head":
            chain.before_finality = gate_signal
        else:
            chain.history_error = ("LastUpdate", error)

        _sync_through(validator, error)

        runtime = client.get("/health").json()["runtime"]
        assert "emission_allocation" not in runtime
        assert validator._emission_allocation is None
        assert runtime["emission_blocked_reason"] == "treasury_config_unavailable"
        assert reasons == ["treasury_config_unavailable"]
        assert validator._last_weights_attempt == attempted
        assert chain.submissions == [ROUTED_8000]

        # The retried attempt reads the configuration and reports it again.
        chain.history_error = None
        validator.sync()
        runtime = client.get("/health").json()["runtime"]
        assert runtime["emission_allocation"]["treasury_bps"] == 8000
        assert runtime["emission_blocked_reason"] is None
        assert chain.submissions == [ROUTED_8000, ROUTED_8000]


@pytest.mark.parametrize(
    "read", ["get_current_block", "get_metagraph_info", "recipient_history"]
)
@pytest.mark.parametrize("signal", _SIGNALS)
def test_gate_signal_on_a_finality_refresh_clears_the_reported_allocation(
    storage: Storage,
    mock_validator_config: bt.Config,
    enabled: None,
    monkeypatch: pytest.MonkeyPatch,
    read: str,
    signal: str,
) -> None:
    chain = TreasuryReplayChain(storage)
    record_resolved_scores(storage, chain)
    validator = _start(chain, mock_validator_config)
    _serve_health(validator, chain)
    reasons = _due_weight_syncs(validator, chain, monkeypatch)
    error = _gate_signal(signal)

    def raise_once(*_args: object, **_kwargs: object) -> NoReturn:
        delattr(chain, read)
        raise error

    def advance_past_the_planning_head() -> None:
        # Finality passes the sampled head, so the attempt plans again at a
        # refreshed head; one read of that refresh raises the gate signal.
        chain.block += 2
        chain.finalize(chain.update_text(200, 8000))
        if read == "recipient_history":
            chain.history_error = ("LastUpdate", error)
        else:
            setattr(chain, read, raise_once)

    with _client(validator) as client:
        chain.finalize(chain.update_text(200, 8000))
        validator.sync()
        allocation = client.get("/health").json()["runtime"]["emission_allocation"]
        assert allocation["treasury_bps"] == 8000
        attempted = validator._last_weights_attempt
        chain.confirm_and_pace()
        chain.finalize(chain.update_text(200, 8000))
        chain.before_finality = advance_past_the_planning_head

        _sync_through(validator, error)

        runtime = client.get("/health").json()["runtime"]
        assert "emission_allocation" not in runtime
        assert validator._emission_allocation is None
        assert runtime["emission_blocked_reason"] == "treasury_config_unavailable"
        # Recorded once, by the attempt that asked for the refresh.
        assert reasons == ["treasury_config_unavailable"]
        assert validator._last_weights_attempt == attempted
        assert chain.submissions == [ROUTED_8000]

        # The retried attempt plans at the advanced head and routes again.
        chain.history_error = None
        validator.sync()
        runtime = client.get("/health").json()["runtime"]
        assert runtime["emission_allocation"]["treasury_bps"] == 8000
        assert runtime["emission_blocked_reason"] is None
        assert chain.submissions == [ROUTED_8000, ROUTED_8000]
