from __future__ import annotations

import gc
import inspect
import json
import threading
import time
import weakref
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from itertools import count
from types import SimpleNamespace
from unittest.mock import ANY, patch

import bittensor as bt
import pytest
from async_substrate_interface.errors import (
    MaxRetriesExceeded,
    StateDiscardedError,
    SubstrateRequestException,
)
from async_substrate_interface.sync_substrate import SubstrateInterface
from websockets.datastructures import Headers
from websockets.exceptions import ConnectionClosed, InvalidStatus
from websockets.http11 import Response
from websockets.sync.server import ServerConnection, serve

from endure.live.alpha_market_data import (
    CHAIN_GENESIS_MAX_BACKOFF_SECONDS,
    CHAIN_GENESIS_READ_DEADLINE_SECONDS,
    LIVE_MARKET_DATA_MAX_ABANDONED_WORKERS,
    LIVE_MARKET_DATA_RATE_LIMIT_COOLDOWN_SECONDS,
    LIVE_MARKET_DATA_REQUEST_PAUSE_SECONDS,
    LIVE_TIE_SEED_TIMEOUT_SECONDS,
    MAINNET_ARCHIVE_ENDPOINT,
    ArchiveCoolingDown,
    ArchiveNotMainnet,
    ArchiveReadinessUnverified,
    BittensorSubnetInfoFetcher,
    LiveAlphaPriceProvider,
    LiveAlphaPriceProviderConfig,
    read_chain_genesis,
    validate_mainnet_archive,
)
from endure.protocol.consensus_policy import MAINNET_GENESIS_HASH
from endure.protocol.risk_miner import LatestPoolObservation, baseline_risk_bundle
from endure.scoring.assessment_orchestrator import (
    TIE_SEED_READ_FAILURES,
    ResolutionDeadlineExceeded,
    chain_tie_seed,
)
from endure.scoring.duplicates import TIE_SEED_DELAY
from endure.scoring.market_data import (
    AlphaMarketDataError,
    AlphaMarketDataUnavailable,
    ResolutionWindow,
    alpha_snapshot_from_reserves,
)
from endure.scoring.market_sampling import (
    ARCHIVE_FETCH_FAILURES,
    SNAPSHOT_FETCH_FAILURES,
)
from scripts.record_lending_market_fixtures import _row_from_reserves

TIMESTAMP_NOW_STORAGE_KEY = (
    "0xf0c365c3cf59d671eb72da0e7a4113c49f1f0515f462cdcf84e0f1d6045dfcbb"
)


@dataclass(frozen=True, slots=True)
class FakeDynamicInfo:
    tao_in: int
    alpha_in: int


@dataclass(slots=True)
class FakeSubnetFetcher:
    responses: dict[tuple[int, int | None], FakeDynamicInfo]
    current: int = 10_000
    finalized: int = 10_000
    timestamps_by_block: dict[int, int] = field(default_factory=dict)
    transient_failures: int = 0
    persistent_failure: bool = False
    failed_blocks: frozenset[int] = frozenset()
    failure_error: Exception | None = None
    current_failures: int = 0
    calls: list[tuple[int, int | None]] = field(default_factory=list)
    current_calls: int = 0
    genesis: str | None = MAINNET_GENESIS_HASH
    genesis_answers: list[str | None] = field(default_factory=list)
    genesis_calls: int = 0
    timestamp_calls: list[int] = field(default_factory=list)
    hash_calls: list[int] = field(default_factory=list)
    missing_hashes: frozenset[int] = frozenset()

    def subnet(self, *, netuid: int, block: int | None = None) -> FakeDynamicInfo:
        self.calls.append((netuid, block))
        if self.persistent_failure:
            raise OSError("archive unavailable")
        if block in self.failed_blocks:
            raise self.failure_error or OSError("archive block unavailable")
        if self.transient_failures > 0:
            self.transient_failures -= 1
            raise TimeoutError("archive timeout")
        return self.responses[(netuid, block)]

    def current_block(self) -> int:
        self.current_calls += 1
        if self.current_failures > 0:
            self.current_failures -= 1
            raise TimeoutError("archive head unavailable")
        return self.current

    def genesis_hash(self) -> str | None:
        self.genesis_calls += 1
        if self.genesis_answers:
            return self.genesis_answers.pop(0)
        return self.genesis

    def finalized_block(self) -> int:
        return self.finalized

    def timestamp_at_block(self, block: int) -> int:
        self.timestamp_calls.append(block)
        return self.timestamps_by_block[block]

    def block_hash(self, block: int) -> str | None:
        self.hash_calls.append(block)
        if block in self.missing_hashes:
            return None
        # Upper-case hex, as some clients answer; the provider normalizes it.
        return f"0xABCDEF{block:058X}"


@dataclass(slots=True)
class FakeArchiveSubstrate:
    finalized: int
    timestamps_by_block: dict[int, int]
    query_hashes: list[str] = field(default_factory=list)
    closed: bool = False
    genesis: str = MAINNET_GENESIS_HASH
    pending_storage_errors: list[Exception] = field(default_factory=list)

    def get_chain_finalised_head(self) -> str:
        return "finalized"

    def get_block_number(self, block_hash: str) -> int:
        assert block_hash == "finalized"
        return self.finalized

    def get_block_hash(self, block_id: int) -> str:
        return self.genesis if block_id == 0 else f"block-{block_id}"

    def rpc_request(self, method: str, params: list[str] | None) -> dict[str, object]:
        assert method == "state_getStorage"
        assert params is not None
        storage_key, block_hash = params
        assert storage_key == TIMESTAMP_NOW_STORAGE_KEY
        self.query_hashes.append(block_hash)
        if self.pending_storage_errors:
            raise self.pending_storage_errors.pop(0)
        block = (
            0 if block_hash == self.genesis else int(block_hash.removeprefix("block-"))
        )
        timestamp = self.timestamps_by_block.get(block)
        if timestamp is None:
            return {"jsonrpc": "2.0", "result": None}
        return {
            "jsonrpc": "2.0",
            "result": "0x" + timestamp.to_bytes(8, "little").hex(),
        }

    def close(self) -> None:
        self.closed = True


@dataclass(slots=True)
class BlockingSubtensor:
    slow_netuids: frozenset[int] = frozenset()
    slow_current_block: bool = False
    sleep_seconds: float = 0.6
    calls: list[tuple[int, int | None]] = field(default_factory=list)
    closed: bool = False

    def subnet(self, netuid: int, block: int | None = None) -> FakeDynamicInfo:
        self.calls.append((netuid, block))
        if netuid in self.slow_netuids:
            time.sleep(self.sleep_seconds)
        return FakeDynamicInfo(tao_in=5_000_000_000 + netuid, alpha_in=1_000_000_000)

    def get_current_block(self) -> int:
        if self.slow_current_block:
            time.sleep(self.sleep_seconds)
        return 9_999

    def close(self) -> None:
        self.closed = True


@dataclass(slots=True)
class IndefinitelyBlockingSubtensor:
    release: threading.Event
    entered: threading.Event = field(default_factory=threading.Event)

    def subnet(self, netuid: int, block: int | None = None) -> FakeDynamicInfo:
        self.entered.set()
        self.release.wait()
        return FakeDynamicInfo(tao_in=5_000_000_000 + netuid, alpha_in=1_000_000_000)

    def get_current_block(self) -> int:
        self.entered.set()
        self.release.wait()
        return 9_999


@dataclass(slots=True)
class RateLimitedOperationSubtensor:
    calls: int = 0

    def subnet(self, netuid: int, block: int | None = None) -> FakeDynamicInfo:
        self.calls += 1
        raise InvalidStatus(Response(429, "Too Many Requests", Headers()))

    def get_current_block(self) -> int:
        self.calls += 1
        raise InvalidStatus(Response(429, "Too Many Requests", Headers()))


@dataclass(slots=True)
class ThreadRecordingSubtensor:
    constructed_thread_id: int = field(default_factory=threading.get_ident)
    used_thread_ids: set[int] = field(default_factory=set)

    def subnet(self, netuid: int, block: int | None = None) -> FakeDynamicInfo:
        self.used_thread_ids.add(threading.get_ident())
        return FakeDynamicInfo(tao_in=5_000_000_000 + netuid, alpha_in=1_000_000_000)

    def get_current_block(self) -> int:
        self.used_thread_ids.add(threading.get_ident())
        return 9_999


def _responses_for_blocks(
    netuid: int, blocks: tuple[int, ...]
) -> dict[tuple[int, int | None], FakeDynamicInfo]:
    return {
        (netuid, block): FakeDynamicInfo(
            tao_in=(1_000 + index) * 1_000_000_000,
            alpha_in=1_000_000_000,
        )
        for index, block in enumerate(blocks)
    }


def _reveal_close(seconds_after_epoch: int) -> datetime:
    return datetime(2026, 1, 1, tzinfo=UTC) + timedelta(seconds=seconds_after_epoch)


def _timestamp(seconds_after_epoch: int) -> int:
    return 1_767_225_600_000 + seconds_after_epoch * 1_000


def _archive_probe_fetcher() -> FakeSubnetFetcher:
    # Sparse synthetic blocks deliberately do not follow a 12-second estimate.
    timestamps = {block: _timestamp(block * 86_400) for block in range(101)}
    timestamps[100] += 3_600_000
    return FakeSubnetFetcher(
        responses={(30, 70): FakeDynamicInfo(tao_in=5_000, alpha_in=1_000)},
        finalized=100,
        timestamps_by_block=timestamps,
    )


def _archive_probe_provider(
    fetcher: FakeSubnetFetcher, *, max_attempts: int = 1
) -> LiveAlphaPriceProvider:
    # Backoff sleeps advance a virtual clock, so deadline-bounded probe retries
    # finish instantly instead of spinning for the real 120-second budget.
    clock = [0.0]

    def sleep(seconds: Decimal) -> None:
        clock[0] += float(seconds)

    return LiveAlphaPriceProvider(
        config=LiveAlphaPriceProviderConfig(
            endpoint="wss://archive.example/private-key?token=secret",
            request_pause_seconds=Decimal("1"),
            max_attempts=max_attempts,
        ),
        fetcher=fetcher,
        sleep=sleep,
        now_fn=lambda: clock[0],
    )


def test_archive_readiness_reads_the_pool_at_the_thirty_day_boundary() -> None:
    fetcher = _archive_probe_fetcher()

    _archive_probe_provider(fetcher).validate_archive(netuid=30)

    # Scoring's boundary search finds the last block 30 days back, and only
    # that one historical pool is fetched.
    assert fetcher.calls == [(30, 70)]
    assert fetcher.current_calls == 0


@pytest.mark.parametrize(
    "genesis", [MAINNET_GENESIS_HASH.upper(), MAINNET_GENESIS_HASH[2:]]
)
def test_archive_readiness_compares_normalized_genesis(genesis: str) -> None:
    # Given: a node rendering the mainnet genesis in uppercase or without 0x.
    fetcher = _archive_probe_fetcher()
    fetcher.genesis = genesis

    # When / Then: the archive is still recognized as mainnet.
    _archive_probe_provider(fetcher).validate_archive(netuid=30)
    assert fetcher.calls == [(30, 70)]


def test_archive_readiness_retries_a_missing_genesis() -> None:
    # Given: a node that answers no genesis once, then the mainnet genesis.
    fetcher = _archive_probe_fetcher()
    fetcher.genesis_answers = [None]

    # When / Then: the empty answer is retried instead of refusing mainnet.
    _archive_probe_provider(fetcher, max_attempts=3).validate_archive(netuid=30)
    assert fetcher.genesis_calls == 2
    assert fetcher.calls == [(30, 70)]


@pytest.mark.parametrize(
    ("genesis", "genesis_calls"), [("0xwrong-chain", 1), (None, 3)]
)
def test_archive_readiness_rejects_wrong_or_missing_genesis(
    genesis: str | None, genesis_calls: int
) -> None:
    # Given: a different chain (refused at once) or a node that never answers
    # a genesis (refused once its retries are spent).
    fetcher = _archive_probe_fetcher()
    fetcher.genesis = genesis

    with pytest.raises(AlphaMarketDataUnavailable):
        _archive_probe_provider(fetcher, max_attempts=3).validate_archive(netuid=30)

    assert fetcher.genesis_calls == genesis_calls
    assert fetcher.calls == []
    assert fetcher.timestamp_calls == []


def test_live_provider_reads_nothing_from_an_archive_on_another_chain() -> None:
    # Given: a scoring provider whose archive answers another chain's genesis.
    fetcher = _archive_probe_fetcher()
    fetcher.genesis = "0xwrong-chain"
    provider = _archive_probe_provider(fetcher)

    # When / Then: boundary, tie seed and pool reads all refuse before reading,
    # with an error that scoring neither defers, resolves nor voids from.
    with pytest.raises(ArchiveNotMainnet):
        provider.block_for_reveal_close(_reveal_close(20), now=_reveal_close(10_000))
    with pytest.raises(ArchiveNotMainnet):
        provider.tie_seed_reads().finalized_block()
    with pytest.raises(ArchiveNotMainnet):
        provider.latest_pool_observation(30)
    assert fetcher.timestamp_calls == []
    assert fetcher.calls == []
    assert not issubclass(
        ArchiveNotMainnet, (*TIE_SEED_READ_FAILURES, *SNAPSHOT_FETCH_FAILURES)
    )


def test_live_provider_confirms_mainnet_once() -> None:
    # Given: a scoring provider on a mainnet archive.
    fetcher = _archive_probe_fetcher()
    provider = _archive_probe_provider(fetcher)

    # When: it maps two timestamps to blocks.
    provider.block_for_reveal_close(_reveal_close(20), now=_reveal_close(10_000))
    provider.last_finalized_block_at_or_before(
        _reveal_close(40), now=_reveal_close(10_000)
    )

    # Then: the genesis was read once, before the first of those reads.
    assert fetcher.genesis_calls == 1


@pytest.mark.parametrize("missing_block", [70, 100])
def test_archive_readiness_rejects_pruned_or_missing_timestamp_history(
    missing_block: int,
) -> None:
    fetcher = _archive_probe_fetcher()
    del fetcher.timestamps_by_block[missing_block]

    with pytest.raises(AlphaMarketDataUnavailable):
        _archive_probe_provider(fetcher).validate_archive(netuid=30)

    assert fetcher.calls == []


@pytest.mark.parametrize(
    ("tao", "alpha"), [(0, 1_000), (5_000, 0), (-1, 1_000), (5_000, -1)]
)
def test_archive_readiness_rejects_nonpositive_reserves(tao: int, alpha: int) -> None:
    fetcher = _archive_probe_fetcher()
    fetcher.responses[(30, 70)] = FakeDynamicInfo(tao_in=tao, alpha_in=alpha)

    with pytest.raises(AlphaMarketDataUnavailable):
        _archive_probe_provider(fetcher).validate_archive(netuid=30)


def test_archive_readiness_rejects_missing_historical_pool() -> None:
    fetcher = _archive_probe_fetcher()
    fetcher.responses.clear()

    with pytest.raises(AlphaMarketDataUnavailable):
        _archive_probe_provider(fetcher).validate_archive(netuid=30)


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (LookupError("historical state discarded"), AlphaMarketDataUnavailable),
        (TimeoutError("archive timed out"), ArchiveReadinessUnverified),
        (
            OSError("archive wss://archive.example/private-key?token=secret down"),
            ArchiveReadinessUnverified,
        ),
        (
            SubstrateRequestException(
                {"code": -32000, "message": "State already discarded"}
            ),
            AlphaMarketDataUnavailable,
        ),
    ],
)
def test_archive_readiness_classifies_unavailable_historical_reserves(
    error: Exception, expected: type[Exception]
) -> None:
    # Given: the historical pool read fails with missing history or an outage.
    fetcher = _archive_probe_fetcher()
    fetcher.failed_blocks = frozenset({70})
    fetcher.failure_error = error

    # When / Then: missing history refuses the archive; an outage that lasts
    # until the deadline leaves it unverified. Neither leaks the endpoint.
    with pytest.raises(expected) as caught:
        _archive_probe_provider(fetcher).validate_archive(netuid=30)

    assert "secret" not in str(caught.value)
    assert "private-key" not in str(caught.value)
    assert caught.value.__suppress_context__


@pytest.mark.parametrize(
    ("error", "prompt"),
    [
        (
            SubstrateRequestException(
                {
                    "code": 4003,
                    "message": "Client error: UnknownBlock: State already "
                    "discarded for 0x4f1e5d3c8a",
                }
            ),
            True,
        ),
        (StateDiscardedError("0x4f1e5d3c8a"), True),
        (LookupError("historical state discarded"), True),
        (TimeoutError("archive timed out"), False),
    ],
)
def test_archive_probe_refuses_a_pruned_node_promptly(
    error: Exception, prompt: bool
) -> None:
    # Given: a pruned node's real discarded-state RPC error versus an outage.
    clock = [0.0]

    def sleep(seconds: Decimal) -> None:
        clock[0] += float(seconds)

    fetcher = _archive_probe_fetcher()
    fetcher.failed_blocks = frozenset({70})
    fetcher.failure_error = error
    provider = LiveAlphaPriceProvider(
        config=LiveAlphaPriceProviderConfig(endpoint="mock://archive"),
        fetcher=fetcher,
        sleep=sleep,
        now_fn=lambda: clock[0],
    )

    # When / Then: missing history fails within the normal retry ladder, while
    # a transport outage is retried until the probe deadline and leaves the
    # archive unverified.
    expected = AlphaMarketDataUnavailable if prompt else ArchiveReadinessUnverified
    with pytest.raises(expected):
        provider.validate_archive(netuid=30)
    assert (clock[0] < 10.0) is prompt
    assert (clock[0] >= 120.0) is not prompt


def test_archive_readiness_enforces_probe_deadline() -> None:
    fetcher = _archive_probe_fetcher()
    ticks = iter([0.0, 121.0])
    provider = LiveAlphaPriceProvider(
        config=LiveAlphaPriceProviderConfig(max_attempts=1),
        fetcher=fetcher,
        now_fn=lambda: next(ticks),
    )

    with pytest.raises(ArchiveReadinessUnverified):
        provider.validate_archive(netuid=30)

    assert fetcher.calls == []
    assert fetcher.timestamp_calls == []


@pytest.mark.parametrize(
    "info",
    [
        None,
        object(),
        SimpleNamespace(tao_in=None, alpha_in=1_000),
        SimpleNamespace(tao_in="invalid", alpha_in=1_000),
    ],
)
def test_archive_readiness_rejects_malformed_pool_response(
    monkeypatch: pytest.MonkeyPatch, info: object
) -> None:
    fetcher = _archive_probe_fetcher()
    monkeypatch.setattr(FakeSubnetFetcher, "subnet", lambda _self, **_kwargs: info)

    with pytest.raises(AlphaMarketDataUnavailable):
        _archive_probe_provider(fetcher).validate_archive(netuid=30)


@pytest.mark.parametrize("failure", [None, "identity"])
def test_archive_probe_releases_scoped_clients(
    monkeypatch: pytest.MonkeyPatch, failure: str | None
) -> None:
    source = _archive_probe_fetcher()
    substrate = FakeArchiveSubstrate(
        finalized=source.finalized,
        timestamps_by_block=source.timestamps_by_block,
        genesis="0xwrong-chain" if failure == "identity" else MAINNET_GENESIS_HASH,
    )
    subtensor = BlockingSubtensor()

    def make_fetcher(endpoint: str) -> BittensorSubnetInfoFetcher:
        fetcher = BittensorSubnetInfoFetcher(
            endpoint, subtensor=subtensor, min_request_interval_seconds=0.0
        )
        fetcher._make_substrate = lambda: substrate
        return fetcher

    monkeypatch.setattr(
        "endure.live.alpha_market_data.BittensorSubnetInfoFetcher", make_fetcher
    )

    if failure is None:
        validate_mainnet_archive("mock://archive", netuid=30)
    else:
        with pytest.raises(AlphaMarketDataUnavailable):
            validate_mainnet_archive("mock://archive", netuid=30)

    assert substrate.closed
    assert subtensor.closed is (failure is None)
    assert subtensor.calls == ([(30, 70)] if failure is None else [])


def test_archive_probe_waits_out_a_handshake_rate_limit_within_its_deadline() -> None:
    # Given: a coordinated restart whose first archive handshake is throttled
    # (HTTP 429 arms the 60-second cooldown) and a healthy archive afterwards.
    clock = [0.0]
    source = _archive_probe_fetcher()
    substrate = FakeArchiveSubstrate(
        finalized=source.finalized,
        timestamps_by_block=source.timestamps_by_block,
        genesis=MAINNET_GENESIS_HASH,
    )
    handshakes: list[float] = []

    def handshake() -> FakeArchiveSubstrate:
        handshakes.append(clock[0])
        if len(handshakes) == 1:
            raise InvalidStatus(Response(429, "Too Many Requests", Headers()))
        return substrate

    fetcher = BittensorSubnetInfoFetcher(
        "mock://archive",
        subtensor=BlockingSubtensor(),
        now_fn=lambda: clock[0],
        min_request_interval_seconds=0.0,
    )
    fetcher._make_substrate = handshake

    def sleep(seconds: Decimal) -> None:
        clock[0] += float(seconds)

    provider = LiveAlphaPriceProvider(
        config=LiveAlphaPriceProviderConfig(endpoint="mock://archive"),
        fetcher=fetcher,
        sleep=sleep,
        now_fn=lambda: clock[0],
    )

    # When: the startup probe runs.
    provider.validate_archive(netuid=30)

    # Then: it retried past max_attempts, waited out the cooldown, and passed
    # well inside the 120-second probe deadline.
    assert len(handshakes) == 2
    assert 60.0 <= handshakes[1] < 70.0
    fetcher.close()


def test_archive_probe_stays_unverified_while_timestamp_reads_are_throttled() -> None:
    # Given: a mainnet archive that throttles every timestamp read in-band.
    clock = [0.0]
    source = _archive_probe_fetcher()
    substrate = FakeArchiveSubstrate(
        finalized=source.finalized,
        timestamps_by_block=source.timestamps_by_block,
        genesis=MAINNET_GENESIS_HASH,
        pending_storage_errors=[
            SubstrateRequestException("Historical work rate limit exceeded")
            for _ in range(10)
        ],
    )
    fetcher = BittensorSubnetInfoFetcher(
        "mock://archive",
        subtensor=BlockingSubtensor(),
        now_fn=lambda: clock[0],
        min_request_interval_seconds=0.0,
    )
    fetcher._make_substrate = lambda: substrate

    def sleep(seconds: Decimal) -> None:
        clock[0] += float(seconds)

    provider = LiveAlphaPriceProvider(
        config=LiveAlphaPriceProviderConfig(endpoint="mock://archive"),
        fetcher=fetcher,
        sleep=sleep,
        now_fn=lambda: clock[0],
    )

    # When / Then: the check ends unverified at its deadline, never refused.
    with pytest.raises(ArchiveReadinessUnverified):
        provider.validate_archive(netuid=30)
    fetcher.close()


@pytest.mark.parametrize("stored", [{}, {5: 0}])
def test_timestamp_read_refuses_a_missing_or_zero_time_after_genesis(
    stored: dict[int, int],
) -> None:
    # Given: genesis, which stores no timestamp, and a later block that
    # answers no value or zero.
    substrate = FakeArchiveSubstrate(finalized=10, timestamps_by_block=stored)
    fetcher = BittensorSubnetInfoFetcher(
        "mock://archive", min_request_interval_seconds=0.0
    )
    fetcher._make_substrate = lambda: substrate

    # When / Then: genesis reads as zero, and the later block is a failed read.
    assert fetcher.timestamp_at_block(0) == 0
    with pytest.raises(SubstrateRequestException):
        fetcher.timestamp_at_block(5)
    fetcher.close()


def test_a_failed_read_naming_a_block_with_429_in_it_arms_no_cooldown() -> None:
    # Given: an archive with no timestamp at block 1,429.
    substrate = FakeArchiveSubstrate(
        finalized=2_000, timestamps_by_block={1_428: _timestamp(1)}
    )
    fetcher = BittensorSubnetInfoFetcher(
        "mock://archive", min_request_interval_seconds=0.0
    )
    fetcher._make_substrate = lambda: substrate

    # When / Then: that read fails, and the next read goes out at once
    # instead of waiting out an HTTP 429 cooldown.
    with pytest.raises(SubstrateRequestException, match="block=1429"):
        fetcher.timestamp_at_block(1_429)
    assert fetcher.timestamp_at_block(1_428) == _timestamp(1)
    fetcher.close()


@dataclass(slots=True)
class ScriptedSocket:
    replies: dict[str, dict[str, object]]
    sent: list[dict[str, object]] = field(default_factory=list)

    def send(self, message: str) -> None:
        self.sent.append(json.loads(message))

    def recv(self, timeout: float | None = None, decode: bool = False) -> bytes:
        request = self.sent[-1]
        reply = {"jsonrpc": "2.0", "id": request["id"]}
        return json.dumps({**reply, **self.replies[str(request["method"])]}).encode()


def test_sdk_timestamp_read_raises_an_in_band_throttle(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Given: the real SDK client on an archive that throttles the storage read
    # in-band, a reply SubstrateInterface.query decodes as a zero timestamp.
    socket = ScriptedSocket(
        replies={
            "chain_getBlockHash": {"result": "0x" + "ab" * 32},
            "state_getStorage": {
                "error": {
                    "code": -32004,
                    "message": "Historical work rate limit exceeded",
                }
            },
        }
    )
    substrate = SubstrateInterface(url="mock://archive", _mock=True)
    monkeypatch.setattr(substrate, "connect", lambda init=False: socket)
    fetcher = BittensorSubnetInfoFetcher(
        "mock://archive", min_request_interval_seconds=0.0
    )
    fetcher._make_substrate = lambda: substrate

    # When / Then: the read raises the throttle, which arms the cooldown.
    with pytest.raises(SubstrateRequestException, match="rate limit"):
        fetcher.timestamp_at_block(5)
    with pytest.raises(ArchiveCoolingDown):
        fetcher.timestamp_at_block(5)
    fetcher.close()


# SCALE-encoded V14 runtime metadata with one type, ``u8``, and no pallets.
EMPTY_RUNTIME_METADATA = "0x6d6574610e040000000503000000040000"


@dataclass(slots=True)
class UpgradingArchive:
    """An archive whose runtime is upgraded each time it fails ``failing_read``.

    It answers that read with the runtime-version error ``failures`` times, and
    to any client that has not read the current runtime version. With
    ``history_only`` it fails that read only for blocks before its head. It
    answers the next ``empty_hashes`` block hash lookups with nothing.
    """

    failing_read: tuple[str, object]
    failures: float
    cause: str = ""
    code: int = 4003
    history_only: bool = False
    block_spacing_ms: int = 0
    empty_hashes: float = 0
    requests: list[str] = field(default_factory=list)
    spec_version: int = 1
    reads: int = 0

    def connect(self, _url: str, **_kwargs: object) -> UpgradingArchiveSocket:
        return UpgradingArchiveSocket(self)

    def answer(
        self, client: UpgradingArchiveSocket, method: str, params: list[object]
    ) -> dict[str, object]:
        self.requests.append(method)

        def hash_of(block: int) -> str:
            return f"0x{block:032x}{self.spec_version:032x}"

        head = hash_of(100)
        # The block a request names is in its last parameter.
        named = str(params[-1]) if params else ""
        block = int(named[2:34], 16) if len(named) == len(head) else 100
        if method == "chain_getBlockHash":
            block = int(named)
            if block and self.empty_hashes > 0:
                self.empty_hashes -= 1
                return {"result": None}
            return {"result": hash_of(block) if block else MAINNET_GENESIS_HASH}
        if (method, params[0] if params else None) == self.failing_read and (
            block != 100 or not self.history_only
        ):
            self.reads += 1
            if self.failures > 0:
                self.failures -= 1
                self.spec_version += 1
            if client.spec_version != self.spec_version:
                message = f"Client error: Failed to get runtime version{self.cause}"
                return {"error": {"code": self.code, "message": message}}
        if method == "state_getRuntimeVersion":
            client.spec_version = self.spec_version
        results: dict[str, object] = {
            "system_chain": "Bittensor",
            "chain_getHead": head,
            "chain_getFinalizedHead": head,
            "chain_getHeader": {"parentHash": hash_of(block), "number": hex(block)},
            "state_getRuntimeVersion": {"specVersion": self.spec_version},
            "state_call": "0x00",
            "state_getMetadata": EMPTY_RUNTIME_METADATA,
            "state_getStorage": "0x"
            + (100 + block * self.block_spacing_ms).to_bytes(8, "little").hex(),
        }
        return {"result": results[method]}


@dataclass(slots=True)
class UpgradingArchiveSocket:
    archive: UpgradingArchive
    spec_version: int = 0
    close_code: int | None = None
    request: dict[str, object] = field(default_factory=dict)

    def send(self, message: str) -> None:
        self.request = json.loads(message)

    def recv(self, timeout: float | None = None, decode: bool = False) -> bytes:
        answer = self.archive.answer(
            self, str(self.request["method"]), list(self.request["params"])
        )
        return json.dumps({"id": self.request["id"], **answer}).encode()

    def close(self) -> None:
        self.close_code = 1000


TIMESTAMP_READ = ("state_getStorage", TIMESTAMP_NOW_STORAGE_KEY)
HEAD_READ = ("chain_getHeader", None)
RUNTIME_READ = ("state_getRuntimeVersion", ANY)
FINALIZED_HEAD_READ = ("chain_getFinalizedHead", None)
STATE_DISCARDED = ": UnknownBlock: State already discarded"
DAY_MS = 86_400_000


def _upgrading_archive_provider(
    monkeypatch: pytest.MonkeyPatch, archive: UpgradingArchive, clock: list[float]
) -> LiveAlphaPriceProvider:
    monkeypatch.setattr(
        "async_substrate_interface.sync_substrate.connect", archive.connect
    )

    def sleep(seconds: Decimal) -> None:
        clock.append(clock[-1] + float(seconds))

    return LiveAlphaPriceProvider(
        config=LiveAlphaPriceProviderConfig(endpoint="mock://archive", max_attempts=6),
        fetcher=BittensorSubnetInfoFetcher(
            "mock://archive",
            now_fn=lambda: clock[-1],
            min_request_interval_seconds=0.0,
        ),
        sleep=sleep,
        now_fn=lambda: clock[-1],
    )


@pytest.mark.parametrize("failing_read", [TIMESTAMP_READ, HEAD_READ])
@pytest.mark.parametrize("failures", [3, float("inf")])
def test_a_runtime_version_error_is_retried_only_by_the_provider(
    monkeypatch: pytest.MonkeyPatch, failing_read: tuple[str, object], failures: float
) -> None:
    # Given: the real SDK clients, which would repeat this error themselves, on
    # an archive whose runtime moves on at every failure of one read.
    archive = UpgradingArchive(failing_read, failures)
    clock = [0.0]
    provider = _upgrading_archive_provider(monkeypatch, archive, clock)

    # When: that read is made through the archive or the reserve client.
    def read() -> int:
        if failing_read == TIMESTAMP_READ:
            return provider._timestamp_at_block(42)
        return provider._current_block()

    if failures == 3:
        assert read() == 100
    else:
        with pytest.raises(ConnectionError, match="Failed to get runtime version"):
            read()

    # Then: every request was one attempt of the provider's own ladder, paced by
    # its backoff, and the attempt after the last failure read the new runtime.
    assert archive.reads == (4 if failures == 3 else 6)
    assert len(clock) == archive.reads
    provider._fetcher.close()


@pytest.mark.parametrize("failing_read", [TIMESTAMP_READ, HEAD_READ])
@pytest.mark.parametrize(
    ("code", "cause"),
    [(4003, ": Historical work rate limit exceeded"), (-32029, "")],
)
def test_a_throttled_runtime_version_error_still_replaces_the_client(
    monkeypatch: pytest.MonkeyPatch,
    failing_read: tuple[str, object],
    code: int,
    cause: str,
) -> None:
    # Given: an archive that names throttling as the cause of its three errors,
    # in their text or only in their code.
    archive = UpgradingArchive(failing_read, 3, cause=cause, code=code)
    clock = [0.0]
    provider = _upgrading_archive_provider(monkeypatch, archive, clock)

    # When: a read goes through the archive or the reserve client.
    if failing_read == TIMESTAMP_READ:
        assert provider._timestamp_at_block(42) == 100
    else:
        assert provider._current_block() == 100

    # Then: each retry waited out the cooldown, and the last one read the new
    # runtime instead of repeating on the throttled client.
    assert archive.reads == 4
    assert clock[-1] >= 3 * LIVE_MARKET_DATA_RATE_LIMIT_COOLDOWN_SECONDS
    provider._fetcher.close()


@pytest.mark.parametrize("cause", ["", ": UnknownBlock", STATE_DISCARDED])
@pytest.mark.parametrize(
    "failing_read", [TIMESTAMP_READ, RUNTIME_READ, FINALIZED_HEAD_READ]
)
def test_archive_probe_stays_unverified_on_runtime_version_errors(
    monkeypatch: pytest.MonkeyPatch, failing_read: tuple[str, object], cause: str
) -> None:
    # Given: an archive that always fails the finalized head, its timestamp, or
    # the runtime reads a client makes while it connects, with the
    # runtime-version error, even one whose cause reads like a pruned node's.
    archive = UpgradingArchive(failing_read, float("inf"), cause=cause)
    clock = [0.0]
    provider = _upgrading_archive_provider(monkeypatch, archive, clock)

    # When / Then: the check retries it to the deadline and ends unverified,
    # never refused, with one request per attempt.
    with pytest.raises(ArchiveReadinessUnverified):
        provider.validate_archive(netuid=30)
    assert clock[-1] >= 120.0
    assert archive.reads == len(clock) - 1
    provider._fetcher.close()


def test_archive_probe_stays_unverified_when_the_reserve_client_cannot_connect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Given: an archive that starts to fail runtime reads, naming discarded
    # state, as the reserve client connects to read a historical pool.
    archive = UpgradingArchive(
        ("", None), float("inf"), cause=STATE_DISCARDED, block_spacing_ms=DAY_MS
    )
    clock = [0.0]
    provider = _upgrading_archive_provider(monkeypatch, archive, clock)
    make_reserve_client = provider._fetcher._make_subtensor

    def connect() -> object:
        archive.failing_read = RUNTIME_READ
        return make_reserve_client()

    provider._fetcher._make_subtensor = connect

    # When / Then: connecting reads the head, so the check ends unverified.
    with pytest.raises(ArchiveReadinessUnverified):
        provider.validate_archive(netuid=30)
    assert clock[-1] >= 120.0
    assert archive.reads == len(clock) - 1
    provider._fetcher.close()


@pytest.mark.parametrize("failing_read", [TIMESTAMP_READ, RUNTIME_READ])
@pytest.mark.parametrize(
    ("cause", "refused"),
    [(STATE_DISCARDED, True), (": UnknownBlock", False), ("", False)],
)
def test_archive_probe_refuses_only_history_a_runtime_version_error_calls_discarded(
    monkeypatch: pytest.MonkeyPatch,
    failing_read: tuple[str, object],
    cause: str,
    refused: bool,
) -> None:
    # Given: an archive whose head is healthy and which answers timestamp or
    # runtime reads of older blocks with the runtime-version error.
    archive = UpgradingArchive(
        failing_read,
        float("inf"),
        cause=cause,
        history_only=True,
        block_spacing_ms=DAY_MS,
    )
    clock = [0.0]
    provider = _upgrading_archive_provider(monkeypatch, archive, clock)

    # When / Then: discarded history is refused as promptly as a pruned node's
    # own error; any other cause leaves the archive unverified.
    with pytest.raises(
        AlphaMarketDataUnavailable if refused else ArchiveReadinessUnverified
    ):
        provider.validate_archive(netuid=30)
    assert (archive.reads == 6) is refused
    assert (clock[-1] < 10.0) is refused
    assert (clock[-1] >= 120.0) is not refused

    # And: outside the check, the same reads are an outage, never a gap.
    if failing_read == TIMESTAMP_READ:
        with pytest.raises(ConnectionError, match="Failed to get runtime version"):
            provider._timestamp_at_block(70)
    else:
        result = provider._snapshot_at(netuid=30, block=70, current_block=100)
        assert result.snapshot is None
        assert not result.connection_available
    provider._fetcher.close()


def test_archive_probe_never_reads_the_head_for_a_pool_block_without_a_hash(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Given: once the reserve client is connected, the archive has no hash for
    # the historical block, its head moves on, and runtime reads there fail with
    # the runtime-version error, naming discarded state.
    archive = UpgradingArchive(
        ("", None), float("inf"), cause=STATE_DISCARDED, block_spacing_ms=DAY_MS
    )
    clock = [0.0]
    provider = _upgrading_archive_provider(monkeypatch, archive, clock)
    make_reserve_client = provider._fetcher._make_subtensor
    pool_reads: list[list[str]] = []

    def connect() -> object:
        archive.failing_read, archive.requests = ("", None), []
        client = make_reserve_client()
        archive.failing_read, archive.requests = RUNTIME_READ, []
        archive.empty_hashes = float("inf")
        archive.spec_version += 1
        pool_reads.append(archive.requests)
        return client

    provider._fetcher._make_subtensor = connect

    # When / Then: the check ends unverified, and every pool read asked a fresh
    # client for the hash and sent nothing else.
    with pytest.raises(ArchiveReadinessUnverified):
        provider.validate_archive(netuid=30)
    assert clock[-1] >= 120.0
    assert len(pool_reads) == len(clock) - 1
    assert all(requests == ["chain_getBlockHash"] for requests in pool_reads)
    provider._fetcher.close()


@pytest.mark.parametrize("empty_hashes", [1, float("inf")])
def test_a_pool_block_without_a_hash_never_takes_the_heads_reserves(
    monkeypatch: pytest.MonkeyPatch, empty_hashes: float
) -> None:
    # Given: the real SDK clients on an archive that has no hash for an older
    # block, once or always, and whose pool reserves equal the block number.
    archive = UpgradingArchive(("", None), 0, empty_hashes=empty_hashes)
    clock = [0.0]
    provider = _upgrading_archive_provider(monkeypatch, archive, clock)

    def runtime_call(
        _client: object, _api: str, _method: str, _params: list[int], at: str | None
    ) -> dict[str, int]:
        block = 100 if at is None else int(at[2:34], 16)
        return {"tao_in": block, "alpha_in": 1_000}

    monkeypatch.setattr(SubstrateInterface, "runtime_call", runtime_call)

    # When: scoring reads that block's pool.
    result = provider._snapshot_at(netuid=30, block=70, current_block=100)

    # Then: a retry that gets the hash reads that block's own reserves; without
    # one the read is an outage and nothing is recorded.
    lookups = archive.requests.count("chain_getBlockHash") - 1  # less the genesis
    if empty_hashes == 1:
        assert result.snapshot is not None
        assert result.snapshot.tao_reserve_rao == 70
        assert lookups == 2
    else:
        assert result.snapshot is None
        assert not result.connection_available
        assert provider._snapshots == {}
        assert lookups == 6
    provider._fetcher.close()


def test_live_provider_uses_first_block_at_or_after_reveal_close() -> None:
    # Given: finalized timestamps straddle the reveal close, including a repeated timestamp.
    substrate = FakeArchiveSubstrate(
        finalized=6,
        timestamps_by_block={
            0: _timestamp(0),
            1: _timestamp(10),
            2: _timestamp(20),
            3: _timestamp(20),
            4: _timestamp(31),
            5: _timestamp(42),
            6: _timestamp(53),
        },
    )
    fetcher = BittensorSubnetInfoFetcher(
        endpoint="mock://archive", min_request_interval_seconds=0.0
    )
    fetcher._make_substrate = lambda: substrate
    provider = LiveAlphaPriceProvider(
        config=LiveAlphaPriceProviderConfig(request_pause_seconds=Decimal("0")),
        fetcher=fetcher,
    )

    # When: resolution maps a close exactly at the repeated timestamp.
    block = provider.block_for_reveal_close(
        _reveal_close(20), now=_reveal_close(10_000)
    )

    # Then: it selects the first matching block, not an estimate or later duplicate.
    assert block == 2


def test_live_provider_maps_misaligned_reveal_close_to_next_block() -> None:
    # Given: a reveal close falls between two finalized millisecond timestamps.
    fetcher = FakeSubnetFetcher(
        responses={},
        finalized=4,
        timestamps_by_block={
            0: _timestamp(0),
            1: _timestamp(9),
            2: _timestamp(21),
            3: _timestamp(33),
            4: _timestamp(45),
        },
    )
    provider = LiveAlphaPriceProvider(
        config=LiveAlphaPriceProviderConfig(request_pause_seconds=Decimal("0")),
        fetcher=fetcher,
    )

    # When: resolution maps the misaligned close.
    block = provider.block_for_reveal_close(_reveal_close(10), now=_reveal_close(9_999))

    # Then: it selects the smallest block whose timestamp has reached the close.
    assert block == 2


def test_live_provider_reveal_close_mapping_ignores_cached_heads_and_tick_time() -> (
    None
):
    # Given: validators have different best-head caches and execute at different times.
    timestamps = {
        0: _timestamp(0),
        1: _timestamp(12),
        2: _timestamp(24),
        3: _timestamp(36),
        4: _timestamp(48),
    }
    first_fetcher = FakeSubnetFetcher(
        responses={}, current=5, finalized=4, timestamps_by_block=timestamps
    )
    second_fetcher = FakeSubnetFetcher(
        responses={}, current=50_000, finalized=4, timestamps_by_block=timestamps
    )
    first = LiveAlphaPriceProvider(
        config=LiveAlphaPriceProviderConfig(request_pause_seconds=Decimal("0")),
        fetcher=first_fetcher,
        now_fn=lambda: 0.0,
    )
    second = LiveAlphaPriceProvider(
        config=LiveAlphaPriceProviderConfig(request_pause_seconds=Decimal("0")),
        fetcher=second_fetcher,
        now_fn=lambda: 1_000_000.0,
    )
    first._head_cache = (0.0, 1)
    second._head_cache = (1_000_000.0, 49_000)

    # When: both validators resolve the same close.
    first_block = first.block_for_reveal_close(_reveal_close(25), now=_reveal_close(26))
    second_block = second.block_for_reveal_close(
        _reveal_close(25), now=_reveal_close(99_999)
    )

    # Then: finalized chain data alone determines the selected block.
    assert first_block == second_block == 3


def test_live_provider_defers_reveal_close_beyond_finalized_head() -> None:
    # Given: the finalized head has not yet reached the reveal close.
    fetcher = FakeSubnetFetcher(
        responses={},
        finalized=3,
        timestamps_by_block={
            0: _timestamp(0),
            1: _timestamp(12),
            2: _timestamp(24),
            3: _timestamp(36),
        },
    )
    provider = LiveAlphaPriceProvider(
        config=LiveAlphaPriceProviderConfig(request_pause_seconds=Decimal("0")),
        fetcher=fetcher,
    )

    # When / Then: resolution defers rather than estimating an unfinalized block.
    with pytest.raises(AlphaMarketDataError, match="finalized"):
        provider.block_for_reveal_close(_reveal_close(37), now=_reveal_close(38))


def _hash_fetcher(finalized: int) -> FakeSubnetFetcher:
    return FakeSubnetFetcher(
        responses={},
        finalized=finalized,
        timestamps_by_block={
            0: _timestamp(0),
            1: _timestamp(9),
            2: _timestamp(21),
            3: _timestamp(33),
            4: _timestamp(45),
        },
    )


def _seed_close(seconds_after_epoch: int) -> datetime:
    """The reveal close whose tie seed is due ``seconds_after_epoch`` into 2026."""
    return _reveal_close(seconds_after_epoch) - TIE_SEED_DELAY


def test_live_tie_seed_is_the_first_finalized_block_hash_at_or_after_its_time() -> None:
    # Given: finalized timestamps on either side of the seed's time.
    fetcher = _hash_fetcher(finalized=4)
    provider = LiveAlphaPriceProvider(
        config=LiveAlphaPriceProviderConfig(request_pause_seconds=Decimal("0")),
        fetcher=fetcher,
    )

    # When / Then: the first block stamped at or after it, as lower-case hex.
    assert chain_tie_seed(provider.tie_seed_reads(), _seed_close(10)) == (
        f"0xabcdef{2:058x}"
    )
    assert fetcher.hash_calls == [2]


def test_live_tie_seed_is_unknown_until_the_finalized_head_reaches_it() -> None:
    # Given: the finalized head is still stamped before the seed's time.
    fetcher = _hash_fetcher(finalized=3)
    provider = LiveAlphaPriceProvider(
        config=LiveAlphaPriceProviderConfig(request_pause_seconds=Decimal("0")),
        fetcher=fetcher,
    )

    # When / Then: nothing is known until the head passes it.
    assert chain_tie_seed(provider.tie_seed_reads(), _seed_close(34)) is None
    assert fetcher.hash_calls == []
    fetcher.finalized = 4
    assert chain_tie_seed(provider.tie_seed_reads(), _seed_close(34)) == (
        f"0xabcdef{4:058x}"
    )


def test_live_tie_seed_reads_keep_their_own_deadline() -> None:
    # Given: the tick's resolution budget is already exhausted.
    clock = [0.0]
    provider = LiveAlphaPriceProvider(
        config=LiveAlphaPriceProviderConfig(request_pause_seconds=Decimal("0")),
        fetcher=_hash_fetcher(finalized=4),
        now_fn=lambda: clock[0],
        deadline_exceeded_fn=lambda: True,
    )

    # When / Then: a seed still reads, and the tick's deadline returns after.
    reads = provider.tie_seed_reads()
    assert chain_tie_seed(reads, _seed_close(10)) == f"0xabcdef{2:058x}"
    with pytest.raises(ResolutionDeadlineExceeded):
        provider.last_finalized_block_at_or_before(
            _reveal_close(10), now=_reveal_close(11)
        )
    # A seed's reads stop at its own deadline; the next seed starts a new one.
    clock[0] = LIVE_TIE_SEED_TIMEOUT_SECONDS
    with pytest.raises(ResolutionDeadlineExceeded):
        reads.timestamp_at_block(4)
    assert provider.tie_seed_reads().timestamp_at_block(4) == _timestamp(45)


def test_live_tie_seed_reads_raise_and_log_what_the_archive_cannot_answer() -> None:
    # Given: an archive that cannot read the head's timestamp or one block's hash.
    fetcher = _hash_fetcher(finalized=4)
    fetcher.missing_hashes = frozenset({2})
    provider = LiveAlphaPriceProvider(
        config=LiveAlphaPriceProviderConfig(
            request_pause_seconds=Decimal("0"), max_attempts=2
        ),
        fetcher=fetcher,
    )

    # When / Then: each read raises a failure that leaves the seed unknown.
    with patch.object(bt.logging, "warning") as warning:
        with pytest.raises(TIE_SEED_READ_FAILURES):
            chain_tie_seed(provider.tie_seed_reads(), _seed_close(10))
        del fetcher.timestamps_by_block[4]
        with pytest.raises(TIE_SEED_READ_FAILURES):
            chain_tie_seed(provider.tie_seed_reads(), _seed_close(10))
    assert fetcher.hash_calls == [2, 2]
    logged = [call.args[0] for call in warning.call_args_list]
    assert sum("tie seed read failed" in line for line in logged) == 2  # noqa: PLR2004


def test_live_provider_derives_wall_clock_window_from_finalized_timestamps() -> None:
    # Given: non-uniform finalized block timestamps and validators with different heads.
    timestamps = {
        0: _timestamp(0),
        1: _timestamp(9),
        2: _timestamp(20),
        3: _timestamp(33),
        4: _timestamp(45),
    }
    first = LiveAlphaPriceProvider(
        config=LiveAlphaPriceProviderConfig(request_pause_seconds=Decimal("0")),
        fetcher=FakeSubnetFetcher(
            responses={}, current=5, finalized=4, timestamps_by_block=timestamps
        ),
    )
    second = LiveAlphaPriceProvider(
        config=LiveAlphaPriceProviderConfig(request_pause_seconds=Decimal("0")),
        fetcher=FakeSubnetFetcher(
            responses={}, current=50_000, finalized=4, timestamps_by_block=timestamps
        ),
    )

    # When: both map the (reveal_close, reveal_close + horizon] interval.
    close = _reveal_close(20)
    end = _reveal_close(35)
    first_window = ResolutionWindow(
        start_block=first.block_for_reveal_close(close, now=_reveal_close(40)),
        horizon_blocks=first.last_finalized_block_at_or_before(
            end, now=_reveal_close(40)
        )
        - first.block_for_reveal_close(close, now=_reveal_close(40)),
    )
    second_window = ResolutionWindow(
        start_block=second.block_for_reveal_close(close, now=_reveal_close(99_999)),
        horizon_blocks=second.last_finalized_block_at_or_before(
            end, now=_reveal_close(99_999)
        )
        - second.block_for_reveal_close(close, now=_reveal_close(99_999)),
    )

    # Then: the start excludes the close block and the end includes the last block <= end.
    assert (
        first_window
        == second_window
        == ResolutionWindow(start_block=2, horizon_blocks=1)
    )
    assert (
        first.last_finalized_block_at_or_before(
            _reveal_close(45), now=_reveal_close(40)
        )
        == 4
    )


def test_live_provider_defers_window_end_beyond_finalized_head() -> None:
    # Given: finalization covers the reveal close but not its horizon end.
    provider = LiveAlphaPriceProvider(
        config=LiveAlphaPriceProviderConfig(request_pause_seconds=Decimal("0")),
        fetcher=FakeSubnetFetcher(
            responses={},
            finalized=3,
            timestamps_by_block={
                0: _timestamp(0),
                1: _timestamp(12),
                2: _timestamp(24),
                3: _timestamp(36),
            },
        ),
    )

    # When / Then: no end-block estimate is permitted before finalization.
    with pytest.raises(AlphaMarketDataUnavailable, match="finalized"):
        provider.last_finalized_block_at_or_before(
            _reveal_close(37), now=_reveal_close(38)
        )


def test_live_provider_uses_explicit_five_day_window_at_five_day_head() -> None:
    # Given: only the 5d archive blocks exist at the first production resolution time.
    blocks = tuple(range(1_600, 1_600 + 20 * 600, 600))
    fetcher = FakeSubnetFetcher(
        responses=_responses_for_blocks(44, blocks), current=blocks[-1]
    )
    provider = LiveAlphaPriceProvider(
        config=LiveAlphaPriceProviderConfig(request_pause_seconds=Decimal("0")),
        fetcher=fetcher,
    )

    # When: the resolver requests only the due 5d horizon window.
    series = provider.price_series(
        44, window=ResolutionWindow(start_block=1_000, horizon_blocks=12_000)
    )

    # Then: no future 30d blocks are fetched, so the 5d signal remains live.
    assert series is not None
    assert tuple(snapshot.block for snapshot in series.snapshots) == blocks


def test_live_provider_assembles_series_at_canonical_cadence() -> None:
    # Given: three archive snapshots spaced by the R3 canonical 600-block cadence.
    fetcher = FakeSubnetFetcher(
        responses={
            (44, 1_600): FakeDynamicInfo(tao_in=2_000_000_000, alpha_in=1_000_000_000),
            (44, 2_200): FakeDynamicInfo(tao_in=3_000_000_000, alpha_in=1_000_000_000),
            (44, 2_800): FakeDynamicInfo(tao_in=4_000_000_000, alpha_in=1_000_000_000),
        }
    )
    provider = LiveAlphaPriceProvider(
        config=LiveAlphaPriceProviderConfig(request_pause_seconds=Decimal("0")),
        fetcher=fetcher,
    )
    # When: the validator asks for the netuid's resolution series.
    series = provider.price_series(
        44, window=ResolutionWindow(start_block=1_000, horizon_blocks=1_800)
    )

    # Then: only canonical in-window blocks are fetched and serialized.
    assert series is not None
    assert tuple(snapshot.block for snapshot in series.snapshots) == (
        1_600,
        2_200,
        2_800,
    )
    assert fetcher.calls == [(44, 1_600), (44, 2_200), (44, 2_800)]
    assert series.source.endswith("netuid_44_live_1600_2800")


def test_live_provider_defers_boundary_lookup_when_the_deadline_expires() -> None:
    # Given: a boundary bisection whose deadline expires after two archive
    # operations (finalized head + head timestamp), before the search ends.
    fetcher = FakeSubnetFetcher(
        responses={},
        finalized=10_000,
        timestamps_by_block={block: block * 12_000 for block in range(0, 10_001)},
    )
    operations = {"n": 0}

    def count_operation() -> bool:
        operations["n"] += 1
        return operations["n"] > 2

    provider = LiveAlphaPriceProvider(
        config=LiveAlphaPriceProviderConfig(request_pause_seconds=Decimal("0")),
        fetcher=fetcher,
        deadline_exceeded_fn=count_operation,
    )

    with pytest.raises(ResolutionDeadlineExceeded):
        provider.first_finalized_block_at_or_after(
            datetime.fromtimestamp(5_000 * 12, tz=UTC),
            now=datetime.now(tz=UTC),
        )


def test_live_provider_defers_mid_series_when_the_tick_deadline_expires() -> None:
    # Given: a three-snapshot series whose deadline expires after the first
    # fetch; the deadline callback flips permanently like a real exhausted
    # tick budget.
    fetcher = FakeSubnetFetcher(
        responses={
            (44, 1_600): FakeDynamicInfo(tao_in=2_000_000_000, alpha_in=1_000_000_000),
            (44, 2_200): FakeDynamicInfo(tao_in=3_000_000_000, alpha_in=1_000_000_000),
            (44, 2_800): FakeDynamicInfo(tao_in=4_000_000_000, alpha_in=1_000_000_000),
        }
    )
    fetches_before_deadline = 1
    provider = LiveAlphaPriceProvider(
        config=LiveAlphaPriceProviderConfig(request_pause_seconds=Decimal("0")),
        fetcher=fetcher,
        deadline_exceeded_fn=lambda: len(fetcher.calls) >= fetches_before_deadline,
    )

    # When: the series fetch crosses the deadline mid-window.
    with pytest.raises(ResolutionDeadlineExceeded):
        provider.price_series(
            44, window=ResolutionWindow(start_block=1_000, horizon_blocks=1_800)
        )

    # Then: exactly one snapshot was fetched, it stays cached, and a resume
    # with the deadline cleared completes without refetching it.
    assert fetcher.calls == [(44, 1_600)]
    fetches_before_deadline = 10
    series = provider.price_series(
        44, window=ResolutionWindow(start_block=1_000, horizon_blocks=1_800)
    )
    assert series is not None
    assert tuple(snapshot.block for snapshot in series.snapshots) == (
        1_600,
        2_200,
        2_800,
    )
    assert fetcher.calls == [(44, 1_600), (44, 2_200), (44, 2_800)]


def test_live_provider_never_fetches_past_a_misaligned_window_end() -> None:
    # Given: the archive already has a cadence point after the requested window.
    fetcher = FakeSubnetFetcher(
        responses={
            (44, 602): FakeDynamicInfo(tao_in=2_000_000_000, alpha_in=1_000_000_000),
            (44, 1_202): FakeDynamicInfo(tao_in=3_000_000_000, alpha_in=1_000_000_000),
            (44, 1_802): FakeDynamicInfo(tao_in=4_000_000_000, alpha_in=1_000_000_000),
        },
        current=1_802,
    )
    provider = LiveAlphaPriceProvider(
        config=LiveAlphaPriceProviderConfig(request_pause_seconds=Decimal("0")),
        fetcher=fetcher,
    )

    # When: the end block is not aligned to the 600-block sampling cadence.
    series = provider.price_series(
        44, window=ResolutionWindow(start_block=2, horizon_blocks=1_201)
    )

    # Then: the next cadence point is neither fetched nor included in the hash.
    assert series is not None
    assert tuple(snapshot.block for snapshot in series.snapshots) == (602, 1_202)
    assert fetcher.calls == [(44, 602), (44, 1_202)]


def test_live_provider_matches_recorder_decimal_derivation() -> None:
    # Given: the same reserve pair sent through the live helper and fixture recorder.
    snapshot = alpha_snapshot_from_reserves(
        netuid=8,
        block=7_402_800,
        tao_rao=1_000_000_000,
        alpha_rao=3_000_000_000,
    )

    # When: the recorder row is built with the shared helper.
    recorded = _row_from_reserves(
        netuid=8,
        block=7_402_800,
        tao_rao=1_000_000_000,
        alpha_rao=3_000_000_000,
    )

    # Then: both paths use the exact same half-even Decimal quantum.
    assert str(snapshot.price_tao_per_alpha) == recorded.price == "0.333333333"


def test_live_provider_retries_with_exponential_backoff() -> None:
    # Given: a transient archive timeout before a successful fetch.
    sleeps: list[Decimal] = []
    fetcher = FakeSubnetFetcher(
        responses={
            (44, 1_600): FakeDynamicInfo(tao_in=2, alpha_in=1),
            (44, 2_200): FakeDynamicInfo(tao_in=3, alpha_in=1),
        },
        transient_failures=1,
    )
    provider = LiveAlphaPriceProvider(
        config=LiveAlphaPriceProviderConfig(),
        fetcher=fetcher,
        sleep=sleeps.append,
    )
    # When: the first archive call fails once.
    series = provider.price_series(
        44, window=ResolutionWindow(start_block=1_000, horizon_blocks=1_200)
    )

    # Then: the call is retried after the configured polite pause.
    assert series is not None
    assert sleeps == [LIVE_MARKET_DATA_REQUEST_PAUSE_SECONDS]
    assert fetcher.calls == [(44, 1_600), (44, 1_600), (44, 2_200)]


def test_live_provider_raises_transient_error_on_persistent_failure() -> None:
    # Given: an archive endpoint that never returns subnet state.
    fetcher = FakeSubnetFetcher(responses={}, persistent_failure=True)
    provider = LiveAlphaPriceProvider(
        config=LiveAlphaPriceProviderConfig(
            max_attempts=2, request_pause_seconds=Decimal("0")
        ),
        fetcher=fetcher,
        sleep=lambda seconds: None,
    )
    # When / Then: an unavailable archive defers instead of fabricating a gap.
    with pytest.raises(AlphaMarketDataUnavailable):
        provider.price_series(
            44, window=ResolutionWindow(start_block=1_000, horizon_blocks=600)
        )


def test_live_provider_short_circuits_series_after_consecutive_archive_failures() -> (
    None
):
    # Given: one usable snapshot followed by an archive-wide connection outage.
    blocks = tuple(range(1_600, 1_600 + 5 * 600, 600))
    fetcher = FakeSubnetFetcher(
        responses=_responses_for_blocks(44, blocks[:1]),
        current=blocks[-1],
        failed_blocks=frozenset(blocks[1:]),
    )
    provider = LiveAlphaPriceProvider(
        config=LiveAlphaPriceProviderConfig(
            max_attempts=2, request_pause_seconds=Decimal("0")
        ),
        fetcher=fetcher,
        sleep=lambda seconds: None,
    )
    window = ResolutionWindow(start_block=1_000, horizon_blocks=3_000)

    # When: consecutive archive failures follow a successful canonical block.
    with pytest.raises(AlphaMarketDataUnavailable):
        provider.price_series(44, window=window)

    # Then: the first two failed blocks exhaust their own retry budgets, and
    # the remaining historical blocks are unavailable for this tick.
    assert fetcher.calls == [
        (44, blocks[0]),
        (44, blocks[1]),
        (44, blocks[1]),
        (44, blocks[2]),
        (44, blocks[2]),
    ]
    assert not provider._series

    # And: a later tick retries the outage rather than reusing the partial series.
    with pytest.raises(AlphaMarketDataUnavailable):
        provider.price_series(44, window=window)
    assert fetcher.calls[-4:] == [
        (44, blocks[1]),
        (44, blocks[1]),
        (44, blocks[2]),
        (44, blocks[2]),
    ]


def test_live_provider_defers_one_unavailable_archive_block() -> None:
    # Given: a healthy 25-cadence window with one permanently missing archive block.
    blocks = tuple(range(1_600, 1_600 + 25 * 600, 600))
    missing = blocks[12]
    fetcher = FakeSubnetFetcher(
        responses=_responses_for_blocks(
            44, tuple(block for block in blocks if block != missing)
        ),
        current=blocks[-1],
        failed_blocks=frozenset((missing,)),
    )
    provider = LiveAlphaPriceProvider(
        config=LiveAlphaPriceProviderConfig(
            max_attempts=2, request_pause_seconds=Decimal("0")
        ),
        fetcher=fetcher,
        sleep=lambda seconds: None,
    )

    # When / Then: a transient archive failure defers instead of creating a gap verdict.
    with pytest.raises(AlphaMarketDataUnavailable):
        provider.price_series(
            44, window=ResolutionWindow(start_block=1_000, horizon_blocks=15_000)
        )


def test_live_provider_gap_skips_sdk_retry_exhaustion_errors() -> None:
    # Given: one block whose fetch dies with the SDK's own MaxRetriesExceeded,
    # observed live 2026-07-07 when a transient DNS outage crashed resolution.
    blocks = tuple(range(1_600, 1_600 + 25 * 600, 600))
    missing = blocks[7]
    fetcher = FakeSubnetFetcher(
        responses=_responses_for_blocks(
            44, tuple(block for block in blocks if block != missing)
        ),
        current=blocks[-1],
        failed_blocks=frozenset((missing,)),
        failure_error=MaxRetriesExceeded(),
    )
    provider = LiveAlphaPriceProvider(
        config=LiveAlphaPriceProviderConfig(
            max_attempts=2, request_pause_seconds=Decimal("0")
        ),
        fetcher=fetcher,
        sleep=lambda seconds: None,
    )

    # When: the resolver requests the window covering the poisoned block.
    # Then: the SDK error defers the horizon rather than creating a gap verdict.
    with pytest.raises(AlphaMarketDataUnavailable):
        provider.price_series(
            44, window=ResolutionWindow(start_block=1_000, horizon_blocks=15_000)
        )


def test_live_provider_caches_series_per_netuid_window() -> None:
    # Given: a one-block window already fetched once.
    fetcher = FakeSubnetFetcher(
        responses={
            (44, 1_600): FakeDynamicInfo(tao_in=2, alpha_in=1),
            (44, 2_200): FakeDynamicInfo(tao_in=3, alpha_in=1),
        }
    )
    provider = LiveAlphaPriceProvider(
        config=LiveAlphaPriceProviderConfig(request_pause_seconds=Decimal("0")),
        fetcher=fetcher,
    )
    # When: two resolution attempts ask for the same block.
    window = ResolutionWindow(start_block=1_000, horizon_blocks=1_200)
    first = provider.price_series(44, window=window)
    second = provider.price_series(44, window=window)

    # Then: the second attempt reuses the immutable in-process series.
    assert first is not None
    assert second is not None
    assert first is second
    assert fetcher.current_calls == 1
    assert fetcher.calls == [(44, 1_600), (44, 2_200)]


def test_live_provider_does_not_memoize_future_truncated_series() -> None:
    # Given: the archive head initially covers only the first block in a window.
    ticks = iter((0.0, 31.0))
    fetcher = FakeSubnetFetcher(
        responses={
            (44, 1_600): FakeDynamicInfo(tao_in=2, alpha_in=1),
            (44, 2_200): FakeDynamicInfo(tao_in=3, alpha_in=1),
        },
        current=1_600,
    )
    provider = LiveAlphaPriceProvider(
        config=LiveAlphaPriceProviderConfig(request_pause_seconds=Decimal("0")),
        fetcher=fetcher,
        now_fn=lambda: next(ticks),
    )
    window = ResolutionWindow(start_block=1_000, horizon_blocks=1_200)

    # When: the head advances and the same window is retried after the head TTL.
    with pytest.raises(AlphaMarketDataUnavailable):
        provider.price_series(44, window=window)
    fetcher.current = 2_200
    second = provider.price_series(44, window=window)

    # Then: the second call rebuilds after finalization and returns the full window.
    assert second is not None
    assert tuple(snapshot.block for snapshot in second.snapshots) == (1_600, 2_200)


def test_live_provider_bounds_series_and_snapshot_caches() -> None:
    # Given: many distinct windows for one process-lifetime provider.
    window_count = 370
    blocks = tuple(1_600 + index * 600 for index in range(window_count))
    fetcher = FakeSubnetFetcher(
        responses=_responses_for_blocks(44, blocks), current=blocks[-1]
    )
    provider = LiveAlphaPriceProvider(
        config=LiveAlphaPriceProviderConfig(request_pause_seconds=Decimal("0")),
        fetcher=fetcher,
    )

    # When: each window is assembled successfully.
    for index in range(window_count):
        provider.price_series(
            44,
            window=ResolutionWindow(
                start_block=1_000 + index * 600,
                horizon_blocks=600,
            ),
        )

    # Then: both in-memory caches remain bounded deterministically.
    assert len(provider._series) <= 64
    assert len(provider._snapshots) <= 362


def test_live_provider_memoizes_head_probe_across_windows_within_ttl() -> None:
    ticks = count()
    blocks = tuple(range(1_600, 1_600 + 4 * 600, 600))
    fetcher = FakeSubnetFetcher(
        responses=_responses_for_blocks(44, blocks), current=blocks[-1]
    )
    provider = LiveAlphaPriceProvider(
        config=LiveAlphaPriceProviderConfig(request_pause_seconds=Decimal("0")),
        fetcher=fetcher,
        now_fn=lambda: next(ticks),
    )

    provider.price_series(
        44, window=ResolutionWindow(start_block=1_000, horizon_blocks=600)
    )
    provider.price_series(
        44, window=ResolutionWindow(start_block=1_000, horizon_blocks=1_200)
    )

    assert fetcher.current_calls == 1


def test_live_provider_head_probe_failure_raises_without_series_memo() -> None:
    blocks = (1_600, 2_200)
    fetcher = FakeSubnetFetcher(
        responses=_responses_for_blocks(44, blocks),
        current=blocks[-1],
        current_failures=1,
    )
    provider = LiveAlphaPriceProvider(
        config=LiveAlphaPriceProviderConfig(
            max_attempts=1, request_pause_seconds=Decimal("0")
        ),
        fetcher=fetcher,
    )
    window = ResolutionWindow(start_block=1_000, horizon_blocks=1_200)

    with pytest.raises(AlphaMarketDataUnavailable, match="archive head"):
        provider.price_series(44, window=window)
    assert not provider._series

    series = provider.price_series(44, window=window)

    assert series is not None
    assert tuple(snapshot.block for snapshot in series.snapshots) == blocks


def test_live_provider_defers_cached_series_when_head_regresses() -> None:
    ticks = iter((0.0, 31.0, 62.0))
    blocks = (1_600, 2_200)
    fetcher = FakeSubnetFetcher(
        responses=_responses_for_blocks(44, blocks), current=blocks[-1]
    )
    provider = LiveAlphaPriceProvider(
        config=LiveAlphaPriceProviderConfig(request_pause_seconds=Decimal("0")),
        fetcher=fetcher,
        now_fn=lambda: next(ticks),
    )
    window = ResolutionWindow(start_block=1_000, horizon_blocks=1_200)

    first = provider.price_series(44, window=window)
    fetcher.current = blocks[0]
    with pytest.raises(AlphaMarketDataUnavailable):
        provider.price_series(44, window=window)
    fetcher.current = blocks[-1]
    second = provider.price_series(44, window=window)

    assert first is not None
    assert second is not None
    assert tuple(snapshot.block for snapshot in first.snapshots) == blocks
    assert tuple(snapshot.block for snapshot in second.snapshots) == blocks


def test_latest_pool_observation_uses_current_dynamic_info() -> None:
    # Given: a current-block DynamicInfo response for the miner baseline assembler.
    fetcher = FakeSubnetFetcher(
        responses={
            (8, None): FakeDynamicInfo(tao_in=5_000_000_000, alpha_in=2_000_000_000)
        },
        current=9_999,
    )
    provider = LiveAlphaPriceProvider(
        config=LiveAlphaPriceProviderConfig(request_pause_seconds=Decimal("0")),
        fetcher=fetcher,
    )

    # When: the miner asks for the latest pool state.
    observation = provider.latest_pool_observation(8)

    # Then: price/depth are derived from current mainnet reserves.
    assert observation == LatestPoolObservation(
        price_rao=2_500_000_000,
        tao_reserve_rao=5_000_000_000,
    )
    assert fetcher.calls == [(8, None)]


def test_baseline_risk_bundle_skips_timed_out_netuids_without_wedging() -> None:
    # Given: a timed-out netuid's connection is abandoned, so recovery must use
    # a freshly built connection rather than reuse the wedged one.
    request_timeout = 0.2
    connections: list[BlockingSubtensor] = []

    def make_subtensor() -> BlockingSubtensor:
        connection = BlockingSubtensor(
            slow_netuids=frozenset((1,)) if not connections else frozenset(),
            sleep_seconds=0.6,
        )
        connections.append(connection)
        return connection

    fetcher = BittensorSubnetInfoFetcher(
        endpoint="mock://archive",
        request_timeout_seconds=request_timeout,
        subtensor_factory=make_subtensor,
        min_request_interval_seconds=0.0,
    )
    fetcher._make_substrate = lambda: FakeArchiveSubstrate(
        finalized=1, timestamps_by_block={}
    )
    provider = LiveAlphaPriceProvider(
        config=LiveAlphaPriceProviderConfig(
            max_attempts=1,
            request_pause_seconds=Decimal("0"),
            request_timeout_seconds=request_timeout,
        ),
        fetcher=fetcher,
    )

    started = time.monotonic()
    bundle = baseline_risk_bundle(
        round_id="2026-07-07",
        netuids=(1, 2),
        latest_observation=provider.latest_pool_observation,
    )
    elapsed = time.monotonic() - started

    assert elapsed < request_timeout * 2.5
    assert tuple(asset.netuid for asset in bundle.assets) == (2,)


def test_latest_pool_observation_returns_none_when_current_block_times_out() -> None:
    request_timeout = 0.2
    fetcher = BittensorSubnetInfoFetcher(
        endpoint="mock://archive",
        request_timeout_seconds=request_timeout,
        subtensor=BlockingSubtensor(slow_current_block=True, sleep_seconds=0.6),
        min_request_interval_seconds=0.0,
    )
    provider = LiveAlphaPriceProvider(
        config=LiveAlphaPriceProviderConfig(
            max_attempts=1,
            request_pause_seconds=Decimal("0"),
            request_timeout_seconds=request_timeout,
        ),
        fetcher=fetcher,
    )

    assert provider.latest_pool_observation(2) is None


def test_fetcher_rebuilds_connection_after_subnet_timeout() -> None:
    request_timeout = 0.2
    connections: list[BlockingSubtensor] = []

    def make_subtensor() -> BlockingSubtensor:
        connection = BlockingSubtensor(
            slow_netuids=frozenset((9,)) if not connections else frozenset(),
            sleep_seconds=0.6,
        )
        connections.append(connection)
        return connection

    fetcher = BittensorSubnetInfoFetcher(
        endpoint="mock://archive",
        request_timeout_seconds=request_timeout,
        subtensor_factory=make_subtensor,
        min_request_interval_seconds=0.0,
    )

    with pytest.raises(TimeoutError, match="archive request timed out"):
        fetcher.subnet(netuid=9)
    result = fetcher.subnet(netuid=9)

    assert int(result.tao_in) == 5_000_000_009
    assert len(connections) == 2
    assert connections[0] is not connections[1]
    assert connections[0].calls == [(9, None)]
    assert connections[1].calls == [(9, None)]


def test_fetcher_bounds_indefinitely_timed_out_archive_workers() -> None:
    # Given: every new archive connection blocks until the test releases it.
    request_timeout = 0.05
    release = threading.Event()
    connections: list[IndefinitelyBlockingSubtensor] = []

    def make_subtensor() -> IndefinitelyBlockingSubtensor:
        connection = IndefinitelyBlockingSubtensor(release=release)
        connections.append(connection)
        return connection

    fetcher = BittensorSubnetInfoFetcher(
        endpoint="mock://archive",
        request_timeout_seconds=request_timeout,
        subtensor_factory=make_subtensor,
        min_request_interval_seconds=0.0,
    )

    try:
        # When: every active worker times out and cannot be cancelled by Python.
        for _ in range(LIVE_MARKET_DATA_MAX_ABANDONED_WORKERS):
            with pytest.raises(TimeoutError, match="archive request timed out"):
                fetcher.subnet(netuid=9)
        assert all(connection.entered.wait(timeout=1) for connection in connections)

        # Then: the cap rejects further work without creating another blocked worker.
        with pytest.raises(ConnectionError, match="timed-out workers at capacity"):
            fetcher.subnet(netuid=9)
        assert len(connections) == LIVE_MARKET_DATA_MAX_ABANDONED_WORKERS
        assert fetcher._abandoned_workers == LIVE_MARKET_DATA_MAX_ABANDONED_WORKERS
    finally:
        release.set()

    with fetcher._abandoned_workers_condition:
        assert fetcher._abandoned_workers_condition.wait_for(
            lambda: fetcher._abandoned_workers == 0, timeout=1
        )


def test_repeated_archive_checks_share_one_bound_on_hung_requests(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Given: a scoring fetcher whose pool reads hang until released, and a
    # check deadline short enough for several checks.
    monkeypatch.setattr(
        "endure.live.alpha_market_data.LIVE_MARKET_DATA_ARCHIVE_PROBE_TIMEOUT_SECONDS",
        0.3,
    )
    release = threading.Event()
    connections: list[IndefinitelyBlockingSubtensor] = []

    def make_subtensor() -> IndefinitelyBlockingSubtensor:
        connection = IndefinitelyBlockingSubtensor(release=release)
        connections.append(connection)
        return connection

    source = _archive_probe_fetcher()
    fetcher = BittensorSubnetInfoFetcher(
        "mock://archive",
        request_timeout_seconds=0.05,
        subtensor_factory=make_subtensor,
        min_request_interval_seconds=0.0,
    )
    fetcher._make_substrate = lambda: FakeArchiveSubstrate(
        finalized=source.finalized, timestamps_by_block=source.timestamps_by_block
    )

    try:
        # When: more checks run on it than its bound admits hung requests.
        for _ in range(LIVE_MARKET_DATA_MAX_ABANDONED_WORKERS + 2):
            with pytest.raises(ArchiveReadinessUnverified):
                validate_mainnet_archive("mock://archive", netuid=30, fetcher=fetcher)

        # Then: the hung requests never outgrow that one bound.
        assert len(connections) == LIVE_MARKET_DATA_MAX_ABANDONED_WORKERS
        assert fetcher._abandoned_workers == LIVE_MARKET_DATA_MAX_ABANDONED_WORKERS
    finally:
        release.set()
        fetcher.close()


def test_fetcher_connects_lazily_and_never_blocks_init_on_a_hanging_factory() -> None:
    # Given: a connect that hangs longer than the request timeout.
    request_timeout = 0.2
    factory_calls = 0

    def make_subtensor() -> BlockingSubtensor:
        nonlocal factory_calls
        factory_calls += 1
        time.sleep(0.6)
        return BlockingSubtensor()

    # When: the fetcher is constructed.
    started = time.monotonic()
    fetcher = BittensorSubnetInfoFetcher(
        endpoint="mock://archive",
        request_timeout_seconds=request_timeout,
        subtensor_factory=make_subtensor,
        min_request_interval_seconds=0.0,
    )
    init_elapsed = time.monotonic() - started

    # Then: __init__ never touches the hanging factory on the main thread.
    assert factory_calls == 0
    assert init_elapsed < request_timeout

    # And: the hanging connect is wall-clock bounded on first use.
    started = time.monotonic()
    with pytest.raises(TimeoutError, match="archive request timed out"):
        fetcher.subnet(netuid=1)
    assert factory_calls == 1
    assert time.monotonic() - started < request_timeout * 2.5


def test_fetcher_recovers_when_reconnect_raises_after_timeout() -> None:
    # Given: after a timeout, the reconnect itself fails once before healing.
    request_timeout = 0.2
    connections: list[BlockingSubtensor] = []
    attempts = count()

    def make_subtensor() -> BlockingSubtensor:
        index = next(attempts)
        if index == 1:
            raise ConnectionError("archive reconnect failed")
        connection = BlockingSubtensor(
            slow_netuids=frozenset((9,)) if index == 0 else frozenset(),
            sleep_seconds=0.6,
        )
        connections.append(connection)
        return connection

    fetcher = BittensorSubnetInfoFetcher(
        endpoint="mock://archive",
        request_timeout_seconds=request_timeout,
        subtensor_factory=make_subtensor,
        min_request_interval_seconds=0.0,
    )

    # When: an operation times out, then the reconnect raises.
    with pytest.raises(TimeoutError, match="archive request timed out"):
        fetcher.subnet(netuid=9)
    with pytest.raises(ConnectionError):
        fetcher.subnet(netuid=9)

    # Then: the failed reconnect never wedges the executor (the #49 regression
    # raised RuntimeError 'cannot schedule new futures after shutdown'); the
    # next call reconnects cleanly.
    result = fetcher.subnet(netuid=9)
    assert int(result.tao_in) == 5_000_000_009
    assert len(connections) == 2


def test_fetcher_recovers_when_reconnect_hangs_after_timeout() -> None:
    # Given: after a timeout, the reconnect itself hangs once before healing.
    request_timeout = 0.2
    attempts = count()

    def make_subtensor() -> BlockingSubtensor:
        index = next(attempts)
        if index == 1:
            time.sleep(0.6)
        return BlockingSubtensor(
            slow_netuids=frozenset((9,)) if index == 0 else frozenset(),
            sleep_seconds=0.6,
        )

    fetcher = BittensorSubnetInfoFetcher(
        endpoint="mock://archive",
        request_timeout_seconds=request_timeout,
        subtensor_factory=make_subtensor,
        min_request_interval_seconds=0.0,
    )

    # When: an operation times out, then the reconnect hangs.
    with pytest.raises(TimeoutError, match="archive request timed out"):
        fetcher.subnet(netuid=9)
    started = time.monotonic()
    with pytest.raises(TimeoutError, match="archive request timed out"):
        fetcher.subnet(netuid=9)

    # Then: the hung reconnect is bounded and a later good reconnect succeeds.
    assert time.monotonic() - started < request_timeout * 2.5
    result = fetcher.subnet(netuid=9)
    assert int(result.tao_in) == 5_000_000_009


def test_fetcher_constructs_and_uses_one_connection_on_a_single_worker_thread() -> None:
    # Given: a connection that records the thread it is built and used on.
    main_thread = threading.get_ident()
    built: list[ThreadRecordingSubtensor] = []

    def make_subtensor() -> ThreadRecordingSubtensor:
        connection = ThreadRecordingSubtensor()
        built.append(connection)
        return connection

    fetcher = BittensorSubnetInfoFetcher(
        endpoint="mock://archive",
        request_timeout_seconds=5.0,
        subtensor_factory=make_subtensor,
        min_request_interval_seconds=0.0,
    )

    # When: several archive calls run without any timeout.
    fetcher.subnet(netuid=7)
    fetcher.subnet(netuid=8)
    block = fetcher.current_block()

    # Then: one connection is built off the main thread and every call runs on
    # the exact single-worker thread that constructed it.
    assert block == 9_999
    assert len(built) == 1
    connection = built[0]
    assert connection.constructed_thread_id != main_thread
    assert connection.used_thread_ids == {connection.constructed_thread_id}


def test_fetcher_backs_off_after_archive_rate_limit_429() -> None:
    # Given: the archive proxy rejects the WebSocket handshake with HTTP 429.
    clock = [0.0]
    connects: list[int] = []

    def make_subtensor() -> BlockingSubtensor:
        connects.append(1)
        raise InvalidStatus(Response(429, "Too Many Requests", Headers()))

    fetcher = BittensorSubnetInfoFetcher(
        endpoint="mock://archive",
        request_timeout_seconds=5.0,
        subtensor_factory=make_subtensor,
        now_fn=lambda: clock[0],
        min_request_interval_seconds=0.0,
    )

    # When: the first fetch hits the 429, it arms a cooldown.
    with pytest.raises(ConnectionError):
        fetcher.subnet(netuid=9)
    assert len(connects) == 1

    # Then: within the cooldown window the archive is not hammered again.
    clock[0] = LIVE_MARKET_DATA_RATE_LIMIT_COOLDOWN_SECONDS - 1
    with pytest.raises(ConnectionError):
        fetcher.subnet(netuid=9)
    assert len(connects) == 1

    # And: once the cooldown expires a fresh probe is allowed through.
    clock[0] = LIVE_MARKET_DATA_RATE_LIMIT_COOLDOWN_SECONDS + 1
    with pytest.raises(ConnectionError):
        fetcher.subnet(netuid=9)
    assert len(connects) == 2


def test_fetcher_backs_off_after_operation_rate_limit_429() -> None:
    # Given: a cached archive connection that is rate-limited during subnet().
    clock = [0.0]
    connections: list[RateLimitedOperationSubtensor] = []

    def make_subtensor() -> RateLimitedOperationSubtensor:
        connection = RateLimitedOperationSubtensor()
        connections.append(connection)
        return connection

    fetcher = BittensorSubnetInfoFetcher(
        endpoint="mock://archive",
        request_timeout_seconds=5.0,
        subtensor_factory=make_subtensor,
        now_fn=lambda: clock[0],
        min_request_interval_seconds=0.0,
    )

    # When: the cached connection receives a 429 after it has connected.
    with pytest.raises(ConnectionError):
        fetcher.subnet(netuid=9)
    assert connections[0].calls == 1

    # Then: the operation arms the same cooldown and drops the cached connection.
    clock[0] = LIVE_MARKET_DATA_RATE_LIMIT_COOLDOWN_SECONDS - 1
    with pytest.raises(ConnectionError):
        fetcher.subnet(netuid=9)
    assert len(connections) == 1

    # And: a new connection is attempted once the guarded cooldown expires.
    clock[0] = LIVE_MARKET_DATA_RATE_LIMIT_COOLDOWN_SECONDS + 1
    with pytest.raises(ConnectionError):
        fetcher.subnet(netuid=9)
    assert len(connections) == 2
    assert connections[1].calls == 1


def test_fetcher_paces_consecutive_archive_operations() -> None:
    # Given: a fetcher with a fake clock where operations complete instantly.
    clock = [0.0]
    sleeps: list[float] = []

    def pace_sleep(seconds: float) -> None:
        sleeps.append(seconds)
        clock[0] += seconds

    fetcher = BittensorSubnetInfoFetcher(
        endpoint="mock://archive",
        request_timeout_seconds=5.0,
        subtensor=BlockingSubtensor(),
        now_fn=lambda: clock[0],
        min_request_interval_seconds=0.5,
        pace_sleep=pace_sleep,
    )

    # When: two operations run back-to-back and a third after a long idle gap.
    fetcher.subnet(netuid=7)
    fetcher.subnet(netuid=8)
    clock[0] += 10.0
    fetcher.subnet(netuid=9)

    # Then: only the back-to-back operation waits, for the remaining interval.
    assert sleeps == [0.5]


@dataclass(slots=True)
class InBandThrottledSubtensor:
    error: Exception
    failures: int = 1
    calls: int = 0

    def subnet(self, netuid: int, block: int | None = None) -> FakeDynamicInfo:
        self.calls += 1
        if self.calls <= self.failures:
            raise self.error
        return FakeDynamicInfo(tao_in=5_000_000_000 + netuid, alpha_in=1_000_000_000)

    def get_current_block(self) -> int:
        return 9_999


@pytest.mark.parametrize(
    "error",
    [
        SubstrateRequestException(
            {
                "jsonrpc": "2.0",
                "error": {"code": -32029, "message": "Rate limit exceeded"},
            }
        ),
        SubstrateRequestException("Historical work rate limit exceeded"),
        SubstrateRequestException("Too Many Requests"),
    ],
)
def test_fetcher_backs_off_but_keeps_connection_after_in_band_rate_limit(
    error: Exception,
) -> None:
    # Given: a cached connection whose operation answers an in-band rate limit.
    connections: list[InBandThrottledSubtensor] = []

    def make_subtensor() -> InBandThrottledSubtensor:
        connection = InBandThrottledSubtensor(error=error)
        connections.append(connection)
        return connection

    clock = [0.0]
    fetcher = BittensorSubnetInfoFetcher(
        endpoint="mock://archive",
        request_timeout_seconds=5.0,
        subtensor_factory=make_subtensor,
        now_fn=lambda: clock[0],
        min_request_interval_seconds=0.0,
    )
    with pytest.raises((type(error), ConnectionError)):
        fetcher.subnet(netuid=9)

    # When: the next operations run inside the cooldown, then after it.
    with pytest.raises(ArchiveCoolingDown):
        fetcher.subnet(netuid=9)
    clock[0] = LIVE_MARKET_DATA_RATE_LIMIT_COOLDOWN_SECONDS + 1
    result = fetcher.subnet(netuid=9)

    # Then: nothing reached the archive during the cooldown, and the healthy
    # connection is reused afterwards instead of being voided.
    assert result.tao_in == 5_000_000_009
    assert len(connections) == 1
    assert connections[0].calls == 2


def test_live_provider_waits_out_a_throttle_cooldown_without_spending_attempts() -> (
    None
):
    # Given: an archive that throttles the first read in-band, then answers,
    # and a provider allowed only two attempts per read.
    clock = [0.0]
    connection = InBandThrottledSubtensor(
        error=SubstrateRequestException("Historical work rate limit exceeded")
    )
    fetcher = BittensorSubnetInfoFetcher(
        endpoint="mock://archive",
        subtensor=connection,
        now_fn=lambda: clock[0],
        min_request_interval_seconds=0.0,
    )
    fetcher._make_substrate = lambda: FakeArchiveSubstrate(
        finalized=1, timestamps_by_block={}
    )

    def sleep(seconds: Decimal) -> None:
        clock[0] += float(seconds)

    provider = LiveAlphaPriceProvider(
        config=LiveAlphaPriceProviderConfig(endpoint="mock://archive", max_attempts=2),
        fetcher=fetcher,
        sleep=sleep,
        now_fn=lambda: clock[0],
    )

    # When: a miner reads the latest pool.
    observation = provider.latest_pool_observation(9)

    # Then: the second attempt waited for the cooldown to end, so the read
    # succeeds with only two requests sent.
    assert observation is not None
    assert connection.calls == 2
    assert clock[0] >= LIVE_MARKET_DATA_RATE_LIMIT_COOLDOWN_SECONDS
    fetcher.close()


@dataclass(slots=True)
class FakeReserveSubstrate:
    runtime_calls: list[tuple[str, str, object, str | None]] = field(
        default_factory=list
    )
    hashed_blocks: list[int] = field(default_factory=list)

    def get_block_hash(self, block_id: int) -> str:
        self.hashed_blocks.append(block_id)
        return f"0x{block_id:064x}"

    def get_block_number(self, block_hash: str | None) -> int:
        assert block_hash is None
        return 9_999

    def runtime_call(
        self,
        api: str,
        method: str,
        params: object = None,
        block_hash: str | None = None,
    ) -> object:
        self.runtime_calls.append((api, method, params, block_hash))
        return {"tao_in": 5_000_000_007, "alpha_in": 1_000_000_000, "subnet_name": []}

    def close(self) -> None:
        return None


def test_fetcher_reads_pool_reserves_with_one_runtime_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Given: the production factory over an SDK that answers dynamic info and
    # has no other subnet read.
    sdk = FakeReserveSubstrate()
    monkeypatch.setattr(
        "endure.live.alpha_market_data._ClosingSubstrateInterface",
        lambda **_kwargs: sdk,
    )
    fetcher = BittensorSubnetInfoFetcher(
        "mock://archive", min_request_interval_seconds=0.0
    )

    # When: a historical snapshot, the head pool and the head block are read.
    reserves = fetcher.subnet(netuid=7, block=4_200)
    fetcher.subnet(netuid=7)
    head = fetcher.current_block()

    # Then: one dynamic-info runtime call per read, at the block's hash or at
    # the head, yields the pool reserves.
    assert (int(reserves.tao_in), int(reserves.alpha_in)) == (
        5_000_000_007,
        1_000_000_000,
    )
    assert sdk.hashed_blocks == [4_200]
    assert sdk.runtime_calls == [
        ("SubnetInfoRuntimeApi", "get_dynamic_info", [7], f"0x{4_200:064x}"),
        ("SubnetInfoRuntimeApi", "get_dynamic_info", [7], None),
    ]
    assert head == 9_999  # noqa: PLR2004
    fetcher.close()


def test_reserve_client_is_bittensors_own_with_one_bounded_sdk_attempt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Given: bittensor and the fetcher both build their SDK client through a
    # recorder.
    built: list[dict[str, object]] = []

    def record(**kwargs: object) -> FakeReserveSubstrate:
        built.append(kwargs)
        return FakeReserveSubstrate()

    monkeypatch.setattr("bittensor.core.subtensor.SubstrateInterface", record)
    monkeypatch.setattr(
        "endure.live.alpha_market_data._ClosingSubstrateInterface", record
    )
    endpoint = "wss://archive.invalid:443"
    bt.Subtensor(network=endpoint)
    fetcher = BittensorSubnetInfoFetcher(
        endpoint, request_timeout_seconds=7.0, min_request_interval_seconds=0.0
    )

    # When: the fetcher opens its reserve client.
    fetcher.subnet(netuid=7)
    fetcher.close()

    # Then: it is the client bittensor builds for an endpoint without
    # fallbacks, making one SDK attempt bounded by the request timeout.
    bittensor_client, reserve_client = built
    ss58_default = inspect.signature(SubstrateInterface).parameters["ss58_format"]
    assert bittensor_client.pop("ss58_format") == ss58_default.default
    assert bittensor_client.pop("_mock") is False
    assert reserve_client == {
        **bittensor_client,
        "max_retries": 1,
        "retry_timeout": 7.0,
    }


@dataclass(slots=True)
class SilentArchive:
    """A websocket endpoint that reads every request and never answers."""

    endpoint: str = ""
    accepted: int = 0
    connections: set[ServerConnection] = field(default_factory=set)
    changed: threading.Condition = field(default_factory=threading.Condition)

    def ignore_requests(self, connection: ServerConnection) -> None:
        with self.changed:
            self.accepted += 1
            self.connections.add(connection)
        try:
            with suppress(ConnectionClosed):
                for _request in connection:
                    pass
        finally:
            with self.changed:
                self.connections.discard(connection)
                self.changed.notify_all()

    def all_closed_within(self, timeout: float) -> bool:
        with self.changed:
            return self.changed.wait_for(lambda: not self.connections, timeout)


@contextmanager
def _silent_archive() -> Iterator[SilentArchive]:
    # The cycle collector is off, so only an explicit close ends a client's
    # connection.
    archive = SilentArchive()
    gc.disable()
    try:
        with serve(archive.ignore_requests, "127.0.0.1", 0) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            host, port = server.socket.getsockname()[:2]
            archive.endpoint = f"ws://{host}:{port}"
            try:
                yield archive
            finally:
                for connection in list(archive.connections):
                    connection.close()
                server.shutdown()
                thread.join(timeout=5)
    finally:
        gc.enable()


def test_timed_out_archive_reads_free_their_workers_and_connections() -> None:
    # Given: an archive that accepts connections and never answers.
    with _silent_archive() as archive:
        fetcher = BittensorSubnetInfoFetcher(
            archive.endpoint,
            request_timeout_seconds=0.2,
            min_request_interval_seconds=0.0,
        )
        try:
            # When: reads through both archive clients fill every worker slot.
            for netuid in range(LIVE_MARKET_DATA_MAX_ABANDONED_WORKERS - 1):
                with pytest.raises(ARCHIVE_FETCH_FAILURES):
                    fetcher.subnet(netuid=netuid)
            with pytest.raises(ARCHIVE_FETCH_FAILURES):
                fetcher.genesis_hash()

            # Then: the SDK gives up within about one timeout on its own, so no
            # worker slot stays held, and every client closes its connection.
            with fetcher._abandoned_workers_condition:
                assert fetcher._abandoned_workers_condition.wait_for(
                    lambda: fetcher._abandoned_workers == 0, timeout=2
                )
            assert archive.accepted >= LIVE_MARKET_DATA_MAX_ABANDONED_WORKERS
            assert archive.all_closed_within(2)
        finally:
            fetcher.close()


@pytest.mark.parametrize("read", ["current_block", "finalized_block"])
def test_a_closed_archive_client_is_released(
    monkeypatch: pytest.MonkeyPatch, read: str
) -> None:
    # Given: the real SDK client on a scripted archive. The SDK's class-wide
    # method caches hold every client that has read a block's runtime.
    block_hash = "0x" + "ab" * 32
    header = {"parentHash": "0x" + "cd" * 32, "number": "0x64"}
    replies: dict[str, dict[str, object]] = {
        "system_chain": {"result": "Bittensor"},
        "chain_getHead": {"result": block_hash},
        "chain_getFinalizedHead": {"result": block_hash},
        "chain_getHeader": {"result": header},
        "state_getRuntimeVersion": {"result": {"specVersion": 1}},
        "state_call": {"result": "0x00"},
        "state_getMetadata": {"result": EMPTY_RUNTIME_METADATA},
    }
    clients: weakref.WeakSet[SubstrateInterface] = weakref.WeakSet()

    def connect(client: SubstrateInterface, init: bool = False) -> ScriptedSocket:
        clients.add(client)
        return ScriptedSocket(replies)

    monkeypatch.setattr(SubstrateInterface, "connect", connect)
    fetcher = BittensorSubnetInfoFetcher(
        "mock://archive", min_request_interval_seconds=0.0
    )
    assert getattr(fetcher, read)() == 0x64
    assert len(clients) == 1

    # When: the fetcher closes the client.
    fetcher.close()

    # Then: nothing keeps it, or the runtime metadata it holds, in memory.
    gc.collect()
    assert not clients


def test_fetcher_voids_connection_for_transport_errors_mentioning_rate_limits() -> None:
    # Given: a transport-level error whose text happens to mention rate limits.
    connections: list[InBandThrottledSubtensor] = []

    def make_subtensor() -> InBandThrottledSubtensor:
        connection = InBandThrottledSubtensor(
            error=ConnectionError("socket closed by proxy rate limiter: rate limit"),
            failures=1 if not connections else 0,
        )
        connections.append(connection)
        return connection

    fetcher = BittensorSubnetInfoFetcher(
        endpoint="mock://archive",
        request_timeout_seconds=5.0,
        subtensor_factory=make_subtensor,
        now_fn=lambda: 0.0,
        min_request_interval_seconds=0.0,
    )
    with pytest.raises(ConnectionError):
        fetcher.subnet(netuid=9)

    # When: the next operation runs.
    result = fetcher.subnet(netuid=9)

    # Then: the possibly-poisoned connection was voided and rebuilt.
    assert result.tao_in == 5_000_000_009
    assert len(connections) == 2


def test_market_data_endpoint_default_is_mainnet_archive() -> None:
    # Given / When: no operator override is supplied.
    config = LiveAlphaPriceProviderConfig()

    # Then: Alpha market data defaults to mainnet archive, not --subtensor.*.
    assert config.endpoint == MAINNET_ARCHIVE_ENDPOINT


def test_live_provider_redacts_endpoint_credentials_after_retry_exhaustion() -> None:
    credential_url = "".join(
        ("wss://user:password", "@rpc.example.invalid/ws?token=secret")
    )
    provider = LiveAlphaPriceProvider(
        config=LiveAlphaPriceProviderConfig(
            max_attempts=1, request_pause_seconds=Decimal("0")
        ),
        fetcher=FakeSubnetFetcher(responses={}),
    )

    def fail() -> int:
        raise RuntimeError(f"archive unavailable: {credential_url}")

    with pytest.raises(ConnectionError) as error_info:
        provider._with_retry(fail)

    rendered = str(error_info.value)
    assert "password" not in rendered
    assert "secret" not in rendered
    assert "archive unavailable: <redacted-endpoint>" in rendered

    def missing() -> int:
        raise LookupError("block missing")

    with pytest.raises(LookupError, match="block missing"):
        provider._with_retry(missing)


def test_live_provider_marks_progress_per_retry_attempt() -> None:
    # Given: a progress recorder and an operation that fails twice, then succeeds.
    marks: list[int] = []
    provider = LiveAlphaPriceProvider(
        config=LiveAlphaPriceProviderConfig(
            max_attempts=3, request_pause_seconds=Decimal("0")
        ),
        fetcher=FakeSubnetFetcher(responses={}),
        progress_fn=lambda: marks.append(1),
    )
    attempts = iter((ConnectionError("drop"), ConnectionError("drop"), 7))

    def flaky() -> int:
        outcome = next(attempts)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    # When: the retry loop runs to success.
    assert provider._retry(flaky) == 7

    # Then: liveness is marked once per attempt.
    assert marks == [1, 1, 1]


def test_live_provider_is_window_explicit_and_reentrant() -> None:
    # Given: one provider cache shared by interleaved 5d and 30d requests.
    blocks = tuple(range(1_600, 1_600 + 30 * 600, 600))
    fetcher = FakeSubnetFetcher(
        responses=_responses_for_blocks(44, blocks), current=blocks[-1]
    )
    provider = LiveAlphaPriceProvider(
        config=LiveAlphaPriceProviderConfig(request_pause_seconds=Decimal("0")),
        fetcher=fetcher,
    )

    # When: two different windows are requested back-to-back.
    short = provider.price_series(
        44, window=ResolutionWindow(start_block=1_000, horizon_blocks=3_000)
    )
    long = provider.price_series(
        44, window=ResolutionWindow(start_block=1_000, horizon_blocks=6_000)
    )

    # Then: no mutable provider window exists and each result matches its input window.
    assert not hasattr(provider, "set_resolution_window")
    assert short is not None
    assert long is not None
    assert tuple(snapshot.block for snapshot in short.snapshots) == blocks[:5]
    assert tuple(snapshot.block for snapshot in long.snapshots) == blocks[:10]


@dataclass(slots=True)
class FakeGenesisClient:
    result: str | None | Exception
    closed: bool = False

    def get_block_hash(self, block_id: int) -> str | None:
        assert block_id == 0
        if isinstance(self.result, Exception):
            raise self.result
        return self.result

    def close(self) -> None:
        self.closed = True


def test_chain_genesis_read_retries_transient_failures_and_closes_each_client() -> None:
    # Given: a throttled handshake, a DNS blip, a booting node answering None,
    # then a healthy node.
    clock = [0.0]
    sleeps: list[float] = []
    outcomes: list[str | None | Exception] = [
        OSError("[Errno -3] Temporary failure in name resolution"),
        None,
        MAINNET_GENESIS_HASH,
    ]
    handshakes: list[str] = []
    clients: list[FakeGenesisClient] = []

    def make_client(endpoint: str, timeout: float) -> FakeGenesisClient:
        assert 0 < timeout <= CHAIN_GENESIS_READ_DEADLINE_SECONDS
        handshakes.append(endpoint)
        if len(handshakes) == 1:
            raise InvalidStatus(Response(429, "Too Many Requests", Headers()))
        client = FakeGenesisClient(outcomes[len(clients)])
        clients.append(client)
        return client

    def sleep(seconds: float) -> None:
        sleeps.append(seconds)
        clock[0] += seconds

    # When: startup reads the chain identity.
    genesis = read_chain_genesis(
        "ws://127.0.0.1:9944",
        client_factory=make_client,
        now_fn=lambda: clock[0],
        sleep=sleep,
    )

    # Then: the hash is returned after exponential backoff, and every client
    # that was built was closed.
    assert genesis == MAINNET_GENESIS_HASH
    assert sleeps == [0.5, 1.0, 2.0]
    assert handshakes == ["ws://127.0.0.1:9944"] * 4
    assert len(clients) == 3
    assert all(client.closed for client in clients)


def test_chain_genesis_read_refuses_within_its_deadline_on_persistent_failure() -> None:
    # Given: an endpoint that never answers and a virtual clock.
    clock = [0.0]
    sleeps: list[float] = []
    clients: list[FakeGenesisClient] = []

    def make_client(endpoint: str, timeout: float) -> FakeGenesisClient:
        client = FakeGenesisClient(ConnectionError(f"{endpoint} refused"))
        clients.append(client)
        return client

    def sleep(seconds: float) -> None:
        sleeps.append(seconds)
        clock[0] += seconds

    # When: startup reads the chain identity.
    genesis = read_chain_genesis(
        "wss://node.example:443",
        client_factory=make_client,
        now_fn=lambda: clock[0],
        sleep=sleep,
    )

    # Then: it gives up (caller refuses startup) within the deadline, after
    # several capped-backoff attempts, each on a fresh closed client.
    assert genesis is None
    assert clock[0] <= CHAIN_GENESIS_READ_DEADLINE_SECONDS
    assert len(clients) > 1
    assert len(clients) == len(sleeps) + 1
    assert max(sleeps) == CHAIN_GENESIS_MAX_BACKOFF_SECONDS
    assert all(client.closed for client in clients)


def test_chain_genesis_read_does_not_hang_past_its_deadline() -> None:
    # Given: a connect that blocks until the test releases it.
    release = threading.Event()
    clients: list[FakeGenesisClient] = []

    def make_client(endpoint: str, timeout: float) -> FakeGenesisClient:
        release.wait()
        client = FakeGenesisClient(MAINNET_GENESIS_HASH)
        clients.append(client)
        return client

    # When: startup reads the chain identity with a short deadline.
    started = time.monotonic()
    try:
        genesis = read_chain_genesis(
            "ws://127.0.0.1:9944", deadline_seconds=0.3, client_factory=make_client
        )
        elapsed = time.monotonic() - started
        hung = [
            thread
            for thread in threading.enumerate()
            if thread.name == "chain-genesis-read"
        ]
    finally:
        release.set()

    # Then: the read gives up at the deadline, the wedged attempt cannot keep
    # the process alive, and it closes its client once it unblocks.
    assert genesis is None
    assert elapsed < 2.0
    assert hung
    assert all(thread.daemon for thread in hung)
    for thread in hung:
        thread.join(timeout=2.0)
    assert clients
    assert all(client.closed for client in clients)


def test_a_half_built_genesis_client_is_finalized_when_its_attempt_fails() -> None:
    """A client whose constructor fails after connecting must not outlive the
    attempt waiting for cyclic GC: its finalizer is what closes the socket."""
    finalized = threading.Event()

    class HalfBuiltClient:
        def __init__(self, _endpoint: str, _timeout: float) -> None:
            # The websocket handshake succeeded; the init RPC then times out.
            weakref.finalize(self, finalized.set)
            raise TimeoutError("runtime metadata read timed out")

        def get_block_hash(self, block_id: int) -> str | None:
            raise AssertionError(block_id)

        def close(self) -> None:
            raise AssertionError("never built")

    gc.disable()
    try:
        genesis = read_chain_genesis(
            "ws://node.invalid:9944",
            deadline_seconds=1.0,
            client_factory=HalfBuiltClient,
            sleep=lambda _seconds: None,
        )
        assert genesis is None
        # Reference counting alone must release it once the attempt ends.
        assert finalized.wait(2), "the half-built client waits for cyclic GC"
    finally:
        gc.enable()
