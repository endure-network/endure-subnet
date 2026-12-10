"""Treasury history reads through the production RPC gate, page by page."""

from __future__ import annotations

import threading
from types import SimpleNamespace
from typing import Final

import bittensor as bt
import pytest
from scalecodec.utils.ss58 import ss58_encode

from endure.base import rate_gate
from endure.base.rate_gate import (
    AdaptiveRpcGate,
    ChainRpcStalled,
    GatedSubtensor,
    RateLimited,
)
from endure.runtime import treasury_config
from endure.runtime.treasury_config import TREASURY_PREFIX, read_treasury_record
from tests.base.test_rate_gate import PagedStorageMap

NETUID: Final = 504
BLOCK: Final = 1_000
HEAD: Final = "0x" + "ab" * 32
OWNER: Final = ss58_encode("11" * 32, 42)
COLD: Final = ss58_encode("22" * 32, 42)
RECIPIENT: Final = ss58_encode("33" * 32, 42)
CUSTODY: Final = ss58_encode("44" * 32, 42)
VALIDATOR: Final = ss58_encode("55" * 32, 42)
PAYLOAD: Final = f"{TREASURY_PREFIX}:{OWNER}:{COLD}:200:8000:{RECIPIENT}:{CUSTODY}"


def _commits(*signers: str) -> list[tuple[object, object]]:
    """One TimelockedWeightCommits epoch per signer."""
    return [(epoch, [(signer, 950, "0x02", 9)]) for epoch, signer in enumerate(signers)]


class _TreasuryChain(bt.Subtensor):
    """A finalized SDK chain: the recipient at UID 1 registered at 100, never voted."""

    def __init__(self, commits: list[tuple[object, object]]) -> None:
        self.substrate = PagedStorageMap(commits)
        self.read_threads: list[str] = []

    def close(self) -> None:
        return None

    def get_block_hash(self, block: int | None = None) -> str:
        assert block == BLOCK
        return HEAD

    def get_metagraph_info(
        self, netuid: int, *, selected_indices: list[int], block: int
    ) -> SimpleNamespace:
        assert (netuid, block) == (NETUID, BLOCK)
        return SimpleNamespace(
            block=BLOCK,
            owner_hotkey=OWNER,
            owner_coldkey=COLD,
            hotkeys=[OWNER, RECIPIENT, VALIDATOR],
            coldkeys=[COLD, CUSTODY, ss58_encode("66" * 32, 42)],
        )

    def query_module(
        self, module: str, name: str, params: list[int | str], block: int
    ) -> SimpleNamespace:
        assert block == BLOCK
        self.read_threads.append(threading.current_thread().name)
        value = {
            "ChannelCommitmentOf": {
                "block": BLOCK - 1,
                "info": {"fields": [{"BigRaw": PAYLOAD}]},
            },
            "ChannelReservePayerOf": COLD,
            "MechanismCountCurrent": 1,
            "BlockAtRegistration": 100,
            "LastUpdate": [500, 100, 300],
            "Weights": [],
            "WeightCommits": None,
        }[name]
        return SimpleNamespace(value=value)

    # Present for the gate's weight-evidence protocol; treasury reads skip them.
    def commit_reveal_enabled(self, *, netuid: int) -> bool:
        raise AssertionError("not a treasury read")

    def get_hyperparameter(self, *, param_name: str, netuid: int, block: int) -> None:
        raise AssertionError("not a treasury read")

    def weights(self, *, netuid: int, block: int) -> list[object]:
        raise AssertionError("not a treasury read")

    def neurons_lite(self, netuid: int, block: int) -> list[object]:
        raise AssertionError("not a treasury read")

    def get_timelocked_weight_commits(self, *, netuid: int, block: int) -> list[object]:
        raise AssertionError("not a treasury read")


class _VirtualClock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


def _read(chain: _TreasuryChain) -> bool | None:
    # Pacing advances a virtual clock; a stalled page still meets a real deadline.
    clock = _VirtualClock()
    gate = AdaptiveRpcGate(
        clock=clock, sleeper=clock.sleep, operation_timeout_seconds=1
    )
    record = read_treasury_record(GatedSubtensor(chain, gate), NETUID, (BLOCK, HEAD))
    assert record.status == "active"
    return record.recipient_voted


@pytest.mark.parametrize(
    ("commits", "voted", "starts"),
    [
        pytest.param(_commits(), False, [None], id="empty-map"),
        pytest.param(_commits(VALIDATOR), False, [None], id="short-first-page"),
        pytest.param(_commits(*[VALIDATOR] * 3), False, [None, "1"], id="pages"),
        # Found on the second page: the third is never read.
        pytest.param(
            _commits(VALIDATOR, VALIDATOR, RECIPIENT, VALIDATOR, VALIDATOR),
            True,
            [None, "1"],
            id="recipient-on-a-later-page",
        ),
        # Four epochs exceed a bound of three: two pages, never the whole map.
        pytest.param(
            _commits(*[VALIDATOR] * 10), True, [None, "1"], id="past-the-bound"
        ),
    ],
)
def test_recipient_history_pages_run_on_the_gate_worker(
    monkeypatch: pytest.MonkeyPatch,
    commits: list[tuple[object, object]],
    voted: bool,
    starts: list[str | None],
) -> None:
    monkeypatch.setattr(rate_gate, "_QUERY_MAP_PAGE_SIZE", 2)
    monkeypatch.setattr(treasury_config, "_MAX_COMMIT_EPOCHS", 3)
    chain = _TreasuryChain(commits)

    assert _read(chain) is voted
    assert [start for _name, start in chain.substrate.reads] == starts
    assert chain.substrate.queries == {
        ("SubtensorModule", "TimelockedWeightCommits", (NETUID,), HEAD)
    }
    assert chain.substrate.gated()
    assert all(name.startswith("chain-rpc-generation") for name in chain.read_threads)


@pytest.mark.parametrize(
    ("failure", "signal"),
    [("throttled", RateLimited), ("stalled", ChainRpcStalled)],
)
def test_a_failed_later_history_page_propagates_the_gate_signal(
    monkeypatch: pytest.MonkeyPatch,
    failure: str,
    signal: type[Exception],
) -> None:
    monkeypatch.setattr(rate_gate, "_QUERY_MAP_PAGE_SIZE", 2)
    chain = _TreasuryChain(_commits(*[VALIDATOR] * 5))
    release = threading.Event()

    def second_page_fails(page: int) -> None:
        if page == 1 and failure == "throttled":
            raise RuntimeError("HTTP 429 Too Many Requests")
        if page == 1:
            release.wait(timeout=10)

    chain.substrate.before_page = second_page_fails

    try:
        with pytest.raises(signal):
            _read(chain)
    finally:
        release.set()

    assert len(chain.substrate.reads) == 2
    assert chain.substrate.gated()
