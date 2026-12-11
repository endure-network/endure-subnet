"""Treasury history reads through the production RPC gate, page by page."""

from __future__ import annotations

import threading
from types import SimpleNamespace
from typing import Final

import bittensor as bt
import pytest
from scalecodec.exceptions import RemainingScaleBytesNotEmptyException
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
        # A finalized storage read that raises, by storage name.
        self.read_error: tuple[str, Exception] | None = None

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
        if self.read_error is not None and self.read_error[0] == name:
            raise self.read_error[1]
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


def _gate() -> AdaptiveRpcGate:
    # Pacing advances a virtual clock; a stalled page still meets a real deadline.
    clock = _VirtualClock()
    return AdaptiveRpcGate(
        clock=clock, sleeper=clock.sleep, operation_timeout_seconds=1
    )


def _read(chain: _TreasuryChain, gate: AdaptiveRpcGate | None = None) -> bool | None:
    record = read_treasury_record(
        GatedSubtensor(chain, gate or _gate()), NETUID, (BLOCK, HEAD)
    )
    assert record.status == "active"
    return record.recipient_voted


@pytest.mark.parametrize(
    ("commits", "served", "voted", "starts"),
    [
        pytest.param(_commits(), None, False, [None], id="empty-map"),
        # Only an empty page or a missing cursor ends the map.
        pytest.param(_commits(VALIDATOR), None, False, [None, "0"], id="short-page"),
        pytest.param(
            _commits(*[VALIDATOR] * 3), None, False, [None, "1", "2"], id="pages"
        ),
        # A one-record page with a cursor is not the last: page two is read.
        pytest.param(
            _commits(VALIDATOR, RECIPIENT),
            1,
            True,
            [None, "0"],
            id="recipient-after-a-short-page",
        ),
        # Found on the second page: the third is never read.
        pytest.param(
            _commits(VALIDATOR, VALIDATOR, RECIPIENT, VALIDATOR, VALIDATOR),
            None,
            True,
            [None, "1"],
            id="recipient-on-a-later-page",
        ),
        # Four epochs exceed a bound of three: two pages, never the whole map.
        pytest.param(
            _commits(*[VALIDATOR] * 10), None, True, [None, "1"], id="past-the-bound"
        ),
    ],
)
def test_recipient_history_pages_run_on_the_gate_worker(
    monkeypatch: pytest.MonkeyPatch,
    commits: list[tuple[object, object]],
    served: int | None,
    voted: bool,
    starts: list[str | None],
) -> None:
    monkeypatch.setattr(rate_gate, "_QUERY_MAP_PAGE_SIZE", 2)
    monkeypatch.setattr(treasury_config, "_MAX_COMMIT_EPOCHS", 3)
    chain = _TreasuryChain(commits)
    chain.substrate.served_per_page = served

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


@pytest.mark.parametrize(
    ("page_size", "stall", "starts"),
    [
        pytest.param(1, False, [None, "0", "1"], id="page-backstop"),
        # Refused at the first repeated cursor, before the backstop.
        pytest.param(2, True, [None, "1"], id="stalled-cursor"),
    ],
)
def test_a_commit_map_it_cannot_read_to_its_end_counts_as_a_vote(
    monkeypatch: pytest.MonkeyPatch,
    page_size: int,
    stall: bool,
    starts: list[str | None],
) -> None:
    monkeypatch.setattr(rate_gate, "_QUERY_MAP_PAGE_SIZE", page_size)
    monkeypatch.setattr(rate_gate, "_MAX_QUERY_MAP_PAGES", 3)
    chain = _TreasuryChain(_commits(*[VALIDATOR] * 5))
    chain.substrate.stall_cursor = stall

    assert _read(chain) is True
    assert [start for _name, start in chain.substrate.reads] == starts
    assert chain.substrate.gated()


@pytest.mark.parametrize(
    ("commits", "voted", "starts"),
    [
        # The recipient's commit is on the page whose values never arrive.
        pytest.param(
            _commits(VALIDATOR, VALIDATOR, RECIPIENT),
            True,
            [None, "1"],
            id="keys-without-values",
        ),
        # No keys and no cursor: a genuinely empty map still routes.
        pytest.param(_commits(), False, [None], id="empty-map"),
    ],
)
def test_a_history_page_of_keys_without_values_counts_as_a_vote(
    monkeypatch: pytest.MonkeyPatch,
    commits: list[tuple[object, object]],
    voted: bool,
    starts: list[str | None],
) -> None:
    monkeypatch.setattr(rate_gate, "_QUERY_MAP_PAGE_SIZE", 2)
    chain = _TreasuryChain(commits)
    chain.substrate.values_missing_from_page = 1

    assert _read(chain) is voted
    assert [start for _name, start in chain.substrate.reads] == starts
    assert chain.substrate.gated()


@pytest.mark.parametrize(
    ("commits", "withheld", "swapped", "voted", "starts"),
    [
        # Only the first value of a two-key page arrives; the second key holds
        # the recipient's commit.
        pytest.param(
            _commits(VALIDATOR, RECIPIENT),
            {1},
            {},
            True,
            [None],
            id="recipient-value-withheld",
        ),
        # Only the second value arrives; the first key holds the commit.
        pytest.param(
            _commits(RECIPIENT, VALIDATOR),
            {0},
            {},
            True,
            [None],
            id="recipient-first-value-withheld",
        ),
        # Both values arrive, but the recipient's listed commit is answered
        # by another validator's under a key the node did not list.
        pytest.param(
            _commits(VALIDATOR, RECIPIENT),
            set(),
            {1: (7, [(VALIDATOR, 951, "0x02", 9)])},
            True,
            [None],
            id="recipient-value-under-an-unlisted-key",
        ),
        # Every listed key has its value: complete pages and an empty map route.
        pytest.param(
            _commits(*[VALIDATOR] * 3),
            set(),
            {},
            False,
            [None, "1", "2"],
            id="complete-multi-key-pages",
        ),
        pytest.param(_commits(), set(), {}, False, [None], id="empty-map"),
    ],
)
def test_a_history_page_missing_a_listed_value_counts_as_a_vote(
    monkeypatch: pytest.MonkeyPatch,
    commits: list[tuple[object, object]],
    withheld: set[int],
    swapped: dict[int, tuple[object, object]],
    voted: bool,
    starts: list[str | None],
) -> None:
    monkeypatch.setattr(rate_gate, "_QUERY_MAP_PAGE_SIZE", 2)
    chain = _TreasuryChain(commits)
    chain.substrate.values_withheld = withheld
    chain.substrate.values_swapped = swapped

    assert _read(chain) is voted
    assert [start for _name, start in chain.substrate.reads] == starts
    assert chain.substrate.gated()


@pytest.mark.parametrize("storage_name", ["LastUpdate", "TimelockedWeightCommits"])
def test_a_decode_error_naming_type_429_is_a_vote_not_a_throttle(
    storage_name: str,
) -> None:
    # SCALE errors name runtime type ids: type 429 is not an HTTP 429.
    error = RemainingScaleBytesNotEmptyException(
        "Decoding <scale_info::429> - Current offset: 8 / length: 9"
    )
    chain = _TreasuryChain(_commits(VALIDATOR))

    def undecodable_page(_page: int) -> None:
        raise error

    if storage_name == "TimelockedWeightCommits":
        chain.substrate.before_page = undecodable_page
    else:
        chain.read_error = (storage_name, error)
    gate = _gate()

    assert _read(chain, gate) is True
    assert gate.snapshot().rate_limited_total == 0


def test_the_page_backstop_outlasts_the_commit_epoch_bound() -> None:
    # A full-page node reaches the epoch bound before the page backstop.
    assert (
        rate_gate._QUERY_MAP_PAGE_SIZE * rate_gate._MAX_QUERY_MAP_PAGES
        > treasury_config._MAX_COMMIT_EPOCHS
    )
