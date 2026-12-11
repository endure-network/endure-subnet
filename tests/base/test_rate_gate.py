from __future__ import annotations

import ast
import copy
import threading
from collections.abc import Callable
from dataclasses import dataclass
from itertools import islice
from types import SimpleNamespace
from unittest.mock import MagicMock

import bittensor as bt
import pytest

from endure.base import rate_gate
from endure.base.rate_gate import (
    AdaptiveRpcGate,
    ChainRpcRestartRequired,
    ChainRpcStalled,
    GatedSubtensor,
    PacedSyncConnection,
    RateLimited,
    RpcGenerationAlreadyBound,
    RpcLimiterInstallError,
    RpcMessageLimiter,
    RpcPriority,
    WeightEvidenceLimitExceeded,
    install_rpc_message_limiter,
)
from endure.protocol.chain_evidence import UnprovableStorageMap


@dataclass
class _Clock:
    now: float = 0.0
    sleeps: list[float] | None = None

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        if self.sleeps is None:
            self.sleeps = []
        self.sleeps.append(seconds)
        self.now += seconds


class TestAdaptiveRpcGate:
    def test_stalled_operation_is_abandoned_with_a_typed_error(self) -> None:
        """A hung chain RPC must surface as a failure the validator loop can
        count toward its reconnect streak, not freeze the calling thread
        until the watchdog kills the process (soak incident 2026-08-30)."""
        clock = _Clock()
        gate = AdaptiveRpcGate(
            clock=clock, sleeper=clock.sleep, operation_timeout_seconds=0.05
        )
        release = threading.Event()

        def stalled() -> str:
            release.wait(5)
            return "late"

        with pytest.raises(ChainRpcStalled) as stall:
            gate.call(RpcPriority.ESSENTIAL, stalled)
        assert "0.05" in str(stall.value)
        release.set()

    def test_stalled_generation_rejects_subsequent_calls_before_send(self) -> None:
        clock = _Clock()
        gate = AdaptiveRpcGate(
            clock=clock, sleeper=clock.sleep, operation_timeout_seconds=0.05
        )
        release = threading.Event()
        sends = 0

        def stalled_receive() -> None:
            nonlocal sends
            sends += 1
            release.wait(5)

        close = MagicMock(side_effect=release.set)
        gate.bind_transport_close(close)

        with pytest.raises(ChainRpcStalled):
            gate.call(RpcPriority.ESSENTIAL, stalled_receive, operation_name="recv-a")

        with pytest.raises(ChainRpcStalled, match="recv-a"):
            gate.call(
                RpcPriority.ESSENTIAL,
                lambda: "must-not-send",
                operation_name="send-b",
            )

        assert sends == 1
        assert release.wait(timeout=1)
        close.assert_called_once_with()

    def test_generation_serializes_shared_receivers(self) -> None:
        gate = AdaptiveRpcGate(operation_timeout_seconds=1)
        first_entered = threading.Event()
        release_first = threading.Event()
        second_entered = threading.Event()

        def first_receive() -> str:
            first_entered.set()
            release_first.wait(timeout=1)
            return "first"

        first = threading.Thread(
            target=lambda: gate.call(
                RpcPriority.ESSENTIAL, first_receive, operation_name="recv-first"
            )
        )
        second = threading.Thread(
            target=lambda: gate.call(
                RpcPriority.ESSENTIAL,
                lambda: second_entered.set(),
                operation_name="recv-second",
            )
        )
        first.start()
        assert first_entered.wait(timeout=1)
        second.start()

        assert not second_entered.wait(timeout=0.05)
        release_first.set()
        first.join(timeout=1)
        second.join(timeout=1)
        assert second_entered.is_set()
        assert not first.is_alive()
        assert not second.is_alive()

    def test_replacement_generation_isolated_from_late_completion(self) -> None:
        gate = AdaptiveRpcGate(operation_timeout_seconds=0.05)
        release = threading.Event()
        old_side_effects: list[str] = []

        def late_operation() -> None:
            release.wait(timeout=1)
            old_side_effects.append("old")

        with pytest.raises(ChainRpcStalled):
            gate.call(RpcPriority.ESSENTIAL, late_operation, operation_name="old")

        replacement = gate.replacement()
        assert (
            replacement.call(RpcPriority.ESSENTIAL, lambda: "new", operation_name="new")
            == "new"
        )
        assert old_side_effects == []
        release.set()

    def test_abandoned_generation_cap_requires_process_restart(self) -> None:
        gate = AdaptiveRpcGate(operation_timeout_seconds=0.02)
        release = threading.Event()

        try:
            for generation in range(3):
                with pytest.raises(ChainRpcStalled):
                    gate.call(
                        RpcPriority.ESSENTIAL,
                        lambda: release.wait(5),
                        operation_name=f"stalled-{generation}",
                    )
                gate = gate.replacement()

            with pytest.raises(ChainRpcRestartRequired):
                gate.call(
                    RpcPriority.ESSENTIAL,
                    lambda: "must-not-run",
                    operation_name="over-cap",
                )
            assert gate.snapshot().abandoned_generations == 3
        finally:
            release.set()

    def test_operation_timeout_must_be_positive(self) -> None:
        with pytest.raises(ValueError, match="operation_timeout_seconds"):
            AdaptiveRpcGate(operation_timeout_seconds=0)

    def test_successful_calls_share_zero_burst_pacing(self) -> None:
        clock = _Clock()
        gate = AdaptiveRpcGate(clock=clock, sleeper=clock.sleep)

        first = gate.call(RpcPriority.METAGRAPH, lambda: "first")
        second = gate.call(RpcPriority.BEST_EFFORT, lambda: "paced")

        assert first == "first"
        assert second == "paced"
        assert clock.sleeps == [1.0]

    def test_rate_limit_cooldown_is_authoritative_for_essential_work(
        self,
    ) -> None:
        clock = _Clock()
        gate = AdaptiveRpcGate(clock=clock)
        essential_calls = 0

        def rejected() -> None:
            raise RuntimeError({"code": -32029, "retryAfter": 4})

        with pytest.raises(RateLimited):
            gate.call(RpcPriority.METAGRAPH, rejected)

        def essential() -> int:
            nonlocal essential_calls
            essential_calls += 1
            return 17

        with pytest.raises(RateLimited) as deferred:
            gate.call(RpcPriority.ESSENTIAL, essential)

        assert essential_calls == 0
        assert deferred.value.retry_after_monotonic == 4.0
        assert gate.snapshot().rate_limited_total == 1
        assert gate.snapshot().degraded is True
        clock.now = 4.0
        assert gate.call(RpcPriority.ESSENTIAL, essential) == 17

    def test_success_recovery_shortens_future_pacing_without_bursting(self) -> None:
        clock = _Clock()
        gate = AdaptiveRpcGate(clock=clock, sleeper=clock.sleep)
        initial_rate = gate.snapshot().adaptive_rate

        for _ in range(2):
            with pytest.raises(RateLimited):
                gate.call(
                    RpcPriority.METAGRAPH,
                    lambda: (_ for _ in ()).throw(RuntimeError("429 throttled")),
                )
            clock.now = gate.snapshot().retry_after_monotonic

        storm_rate = gate.snapshot().adaptive_rate
        gate.call(RpcPriority.METAGRAPH, lambda: None)
        recovered_rate = gate.snapshot().adaptive_rate
        gate.call(RpcPriority.METAGRAPH, lambda: None)
        second_recovered_rate = gate.snapshot().adaptive_rate

        assert storm_rate < initial_rate
        assert storm_rate < recovered_rate < initial_rate
        assert second_recovered_rate > recovered_rate
        assert clock.sleeps == [pytest.approx(1.0 / recovered_rate)]
        assert gate.snapshot().rate_limited_total == 2

    def test_repeated_throttles_keep_pacing_delay_bounded(self) -> None:
        clock = _Clock()
        gate = AdaptiveRpcGate(clock=clock)

        for _ in range(10):
            requested_at = clock.now
            with pytest.raises(RateLimited) as limited:
                gate.call(
                    RpcPriority.METAGRAPH,
                    lambda: (_ for _ in ()).throw(RuntimeError("429 throttled")),
                )
            delay = limited.value.retry_after_monotonic - requested_at
            assert 0 < delay <= 60
            clock.now = limited.value.retry_after_monotonic

        assert gate.snapshot().adaptive_rate > 0

    def test_block_number_containing_429_is_not_misclassified_as_rate_limit(
        self,
    ) -> None:
        # Given a non-rate-limit error whose message carries a block number.
        clock = _Clock()
        gate = AdaptiveRpcGate(clock=clock)

        def non_rate_limit_error() -> None:
            raise RuntimeError("storage read failed at block 76729429")

        # When the gate evaluates it.
        with pytest.raises(RuntimeError, match="storage read failed"):
            gate.call(RpcPriority.METAGRAPH, non_rate_limit_error)

        # Then the error propagates unclassified — no deferral, no AIMD penalty.
        assert gate.snapshot().rate_limited_total == 0
        assert gate.snapshot().degraded is False

    def test_pacing_sleep_does_not_block_essential_calls(self) -> None:
        sleep_entered = threading.Event()
        release_sleep = threading.Event()
        paced_finished = threading.Event()
        essential_finished = threading.Event()

        def blocking_sleep(_seconds: float) -> None:
            sleep_entered.set()
            release_sleep.wait(timeout=2)

        gate = AdaptiveRpcGate(sleeper=blocking_sleep)
        gate.call(RpcPriority.METAGRAPH, lambda: None)

        paced_thread = threading.Thread(
            target=lambda: (
                gate.call(RpcPriority.METAGRAPH, lambda: None),
                paced_finished.set(),
            )
        )
        essential_thread = threading.Thread(
            target=lambda: (
                gate.call(RpcPriority.ESSENTIAL, lambda: None),
                essential_finished.set(),
            )
        )
        paced_thread.start()
        assert sleep_entered.wait(timeout=1)
        essential_thread.start()

        essential_completed_without_waiting = essential_finished.wait(timeout=0.2)
        release_sleep.set()
        paced_thread.join(timeout=2)
        essential_thread.join(timeout=2)

        assert essential_completed_without_waiting
        assert paced_finished.is_set()
        assert not paced_thread.is_alive()
        assert not essential_thread.is_alive()

    def test_provider_retry_hint_is_bounded(self) -> None:
        clock = _Clock()
        gate = AdaptiveRpcGate(clock=clock)

        def rejected() -> None:
            raise RuntimeError(f"429 retry after {'9' * 400}")

        with pytest.raises(RateLimited) as limited:
            gate.call(RpcPriority.METAGRAPH, rejected)

        assert limited.value.retry_after_monotonic <= 60

    def test_rate_limit_cooldown_starts_when_failure_is_observed(self) -> None:
        clock = _Clock()
        gate = AdaptiveRpcGate(clock=clock)

        def delayed_rejection() -> None:
            clock.now = 10.0
            raise RuntimeError("429 retry after 4")

        with pytest.raises(RateLimited) as limited:
            gate.call(RpcPriority.METAGRAPH, delayed_rejection)

        assert limited.value.retry_after_monotonic == 14.0

    def test_late_success_does_not_move_a_newer_reservation_backward(self) -> None:
        clock = _Clock()
        gate = AdaptiveRpcGate(clock=clock, sleeper=clock.sleep)
        first_started = threading.Event()
        release_first = threading.Event()

        def first_operation() -> None:
            first_started.set()
            release_first.wait(timeout=2)

        first_thread = threading.Thread(
            target=lambda: gate.call(RpcPriority.METAGRAPH, first_operation)
        )
        first_thread.start()
        assert first_started.wait(timeout=1)

        clock.now = 1.0
        gate.call(RpcPriority.METAGRAPH, lambda: None)
        release_first.set()
        first_thread.join(timeout=2)
        assert not first_thread.is_alive()

        clock.now = 1.1
        gate.call(RpcPriority.METAGRAPH, lambda: None)

        assert clock.sleeps == [pytest.approx(0.9)]


class LiteralRuntime:
    """A runtime whose storage maps hold Python literals.

    A map takes ``params(name)`` leading keys and is iterated over one more.
    A raw key carries an eight-byte hash before the encoded key, as
    ``Twox64Concat`` does; keys and values encode as their ``repr``, which
    the codec reads back with ``ast.literal_eval``. Each decode records how
    many blobs it read.
    """

    implements_scaleinfo = True

    def __init__(self, params: Callable[[str], int]) -> None:
        self.decoded: list[int] = []

        def storage_function(name: str) -> SimpleNamespace:
            count = params(name)
            return SimpleNamespace(
                get_value_type_string=lambda: "Value",
                get_params_type_string=lambda: ["Param"] * count + ["Key"],
                get_param_hashers=lambda: ["Twox64Concat"] * (count + 1),
            )

        pallet = SimpleNamespace(get_storage_function=storage_function)
        self.metadata = SimpleNamespace(get_metadata_pallet=lambda _module: pallet)
        self.runtime_config = SimpleNamespace(batch_decode=self._decode)

    def _decode(self, _types: list[str], blobs: list[bytes]) -> list[object]:
        self.decoded.append(len(blobs))
        return [ast.literal_eval(blob.decode()) for blob in blobs]


def literal_key(prefix: str, index: int, key: object) -> str:
    """The raw key of entry ``index``; raw keys sort in entry order."""
    return f"{prefix}{index:016x}{repr(key).encode().hex()}"


def literal_value(value: object) -> str:
    return f"0x{repr(value).encode().hex()}"


class PagedStorageMap:
    """Serve one storage map over the node RPCs a paged read makes.

    The node lists entry ``n`` under ``literal_key(prefix, n, key)``, after
    the start key and up to the page size, and answers a storage query with
    each listed key's ``literal_value``; ``runtime`` decodes both. Each key
    listing records its thread and the entry it starts after: None for the
    first page, "99" for the page after entry 99.
    """

    def __init__(
        self, entries: list[tuple[object, object]], *, params: int = 1
    ) -> None:
        self.entries = entries
        self.params = params
        self.runtime = LiteralRuntime(lambda _name: self.params)
        self.reads: list[tuple[str, str | None]] = []
        # Thread of each storage query for a page's values, and the block
        # hash of every listing and storage query.
        self.value_reads: list[str] = []
        self.block_hashes: set[str] = set()
        self.queries: set[tuple[str, str, tuple[int | str, ...], str]] = set()
        self.before_page: Callable[[int], None] | None = None
        # A node may list fewer keys than asked for. A broken one may list
        # the start key again as a page's last key, or, from some page on,
        # list keys but send none of their values; it may leave out the
        # values of some listed entries, or answer one with another entry
        # under a key it did not list.
        self.served_per_page: int | None = None
        self.stall_cursor = False
        self.values_missing_from_page: int | None = None
        self.values_withheld: set[int] = set()
        self.values_swapped: dict[int, tuple[object, object]] = {}
        # Rewrites the raw key listing, or the raw [key, value] changes, a
        # node sends for the page that starts at the given entry offset.
        self.rewrite_listing: Callable[[int, list[str]], object] | None = None
        self.rewrite_changes: Callable[[int, list[list[str | None]]], object] | None = (
            None
        )
        self._prefix = ""

    def init_runtime(
        self, block_hash: str | None = None, block_id: int | None = None
    ) -> LiteralRuntime:
        assert block_hash is not None and block_id is None
        return self.runtime

    def create_storage_key(
        self,
        pallet: str,
        storage_function: str,
        params: list[int | str] | None = None,
        block_hash: str | None = None,
    ) -> SimpleNamespace:
        assert block_hash is not None
        self.queries.add((pallet, storage_function, tuple(params or ()), block_hash))
        prefix = f"0x{pallet}.{storage_function}"
        return SimpleNamespace(to_hex=lambda: prefix)

    def _index(self, key: str) -> int:
        return int(key[len(self._prefix) : len(self._prefix) + 16], 16)

    def rpc_request(
        self, method: str, params: list[object] | None
    ) -> dict[str, object]:
        assert params is not None
        if method == "state_getKeysPaged":
            prefix, count, start_key, block_hash = params
            assert isinstance(prefix, str) and prefix.startswith("0x")
            assert isinstance(count, int) and isinstance(start_key, str)
            assert isinstance(block_hash, str)
            return self._list_keys(prefix, count, start_key, block_hash)
        assert method == "state_queryStorageAt"
        keys, block_hash = params
        assert isinstance(keys, list) and isinstance(block_hash, str)
        return self._query_storage([str(key) for key in keys], block_hash)

    def _list_keys(
        self, prefix: str, count: int, start_key: str, block_hash: str
    ) -> dict[str, object]:
        self._prefix = prefix
        self.block_hashes.add(block_hash)
        first = start_key == prefix
        offset = 0 if first else self._index(start_key) + 1
        page_number = len(self.reads)
        self.reads.append(
            (threading.current_thread().name, None if first else str(offset - 1))
        )
        if self.before_page is not None:
            self.before_page(page_number)
        served = min(count, self.served_per_page or count)
        listed = [
            literal_key(prefix, index, self.entries[index][0])
            for index in range(offset, min(offset + served, len(self.entries)))
        ]
        if self.stall_cursor and not first and listed:
            listed[-1] = start_key
        rewrite = self.rewrite_listing
        return {"result": listed if rewrite is None else rewrite(offset, listed)}

    def _query_storage(self, keys: list[str], block_hash: str) -> dict[str, object]:
        self.value_reads.append(threading.current_thread().name)
        self.block_hashes.add(block_hash)
        changes: list[list[str | None]] = []
        for key in keys:
            index = self._index(key)
            if index in self.values_withheld:
                continue
            if index in self.values_swapped:
                swapped_key, value = self.values_swapped[index]
                key = literal_key(self._prefix, index, swapped_key)
            else:
                value = self.entries[index][1]
            changes.append([key, literal_value(value)])
        missing = self.values_missing_from_page
        if missing is not None and len(self.reads) - 1 >= missing:
            changes = []
        rewrite = self.rewrite_changes
        offset = self._index(keys[0]) if keys else 0
        answer = changes if rewrite is None else rewrite(offset, changes)
        return {"result": [{"block": block_hash, "changes": answer}]}

    def gated(self) -> bool:
        """Every key listing and storage query ran on the gate's worker."""
        threads = [name for name, _start in self.reads] + self.value_reads
        return all(name.startswith("chain-rpc-generation") for name in threads)


class _Substrate(PagedStorageMap):
    def __init__(self) -> None:
        super().__init__(
            [
                ("epoch-1", [("validator", 81, "0x" + ("ab" * 311), 42)]),
                ("epoch-2", [("validator", 89, "beef", 43)]),
            ]
        )

    def get_chain_finalised_head(self) -> str:
        return "finalized-hash"

    def get_block_number(self, block_hash: str) -> int:
        assert block_hash == "finalized-hash"
        return 90

    def get_events(self, block_hash: str):
        if block_hash != "hash-89":
            return []
        return [
            {
                "event": {
                    "module_id": "SubtensorModule",
                    "event_id": "TimelockedWeightsRevealed",
                    "attributes": [1, "validator"],
                }
            }
        ]


class _Delegate(bt.Subtensor):
    def __init__(self) -> None:
        self.close_calls = 0
        self.substrate = _Substrate()

    def thread_name(self) -> str:
        return threading.current_thread().name

    def close(self) -> None:
        self.close_calls += 1

    def get_block_hash(self, block: int | None = None) -> str:
        return f"hash-{block}"

    def commit_reveal_enabled(self, *, netuid: int) -> bool:
        return netuid == 1

    def get_hyperparameter(
        self, *, param_name: str, netuid: int, block: int
    ) -> list[int]:
        assert (param_name, netuid, block) == ("LastUpdate", 1, 90)
        return [80]

    def weights(
        self, *, netuid: int, block: int
    ) -> list[tuple[int, list[tuple[int, int]]]]:
        assert (netuid, block) == (1, 90)
        return [(0, [(4, 65535)])]

    def neurons_lite(self, netuid: int, block: int):
        assert (netuid, block) == (1, 90)
        validator = MagicMock(uid=0, hotkey="validator")
        miner = MagicMock(uid=4, hotkey="miner")
        return [validator, miner]

    def get_timelocked_weight_commits(
        self, *, netuid: int, block: int
    ) -> list[tuple[str, int, str, int]]:
        assert (netuid, block) == (1, 90)
        return [("validator", 81, "abcd", 42)]

    def get_epoch_schedule_state(self, netuid: int, block: int) -> MagicMock:
        assert (netuid, block) == (1, 90)
        return MagicMock(
            last_epoch_block=0,
            pending_epoch_at=0,
            subnet_epoch_index=0,
            tempo=360,
            blocks_since_last_step=90,
            current_block=90,
        )

    def get_subnet_hyperparameters(self, netuid: int, block: int) -> MagicMock:
        assert (netuid, block) == (1, 90)
        return MagicMock(commit_reveal_period=1)


class _RecordingGate(AdaptiveRpcGate):
    def __init__(self) -> None:
        super().__init__()
        self.calls: dict[str, RpcPriority] = {}
        self._calls_lock = threading.Lock()

    def call[T](
        self,
        priority: RpcPriority,
        operation: Callable[[], T],
        *,
        operation_name: str = "chain_rpc",
    ) -> T:
        _ = operation_name
        result = operation()
        with self._calls_lock:
            self.calls[str(result)] = priority
        return result


def test_gated_subtensor_priority_is_context_local_between_threads() -> None:
    gate = _RecordingGate()
    subtensor = GatedSubtensor(_Delegate(), gate)
    essential_entered = threading.Event()
    best_effort_entered = threading.Event()
    essential_called = threading.Event()
    essential_exited = threading.Event()

    def run_essential() -> None:
        with subtensor.priority(RpcPriority.ESSENTIAL):
            essential_entered.set()
            assert best_effort_entered.wait(timeout=1)
            subtensor.thread_name()
            essential_called.set()
        essential_exited.set()

    def run_best_effort() -> None:
        assert essential_entered.wait(timeout=1)
        with subtensor.priority(RpcPriority.BEST_EFFORT):
            best_effort_entered.set()
            assert essential_called.wait(timeout=1)
            assert essential_exited.wait(timeout=1)
            subtensor.thread_name()

    essential_thread = threading.Thread(target=run_essential, name="essential-thread")
    best_effort_thread = threading.Thread(
        target=run_best_effort, name="best-effort-thread"
    )
    essential_thread.start()
    best_effort_thread.start()
    essential_thread.join(timeout=2)
    best_effort_thread.join(timeout=2)

    assert not essential_thread.is_alive()
    assert not best_effort_thread.is_alive()
    assert gate.calls == {
        "essential-thread": RpcPriority.ESSENTIAL,
        "best-effort-thread": RpcPriority.BEST_EFFORT,
    }


def test_gated_subtensor_close_bypasses_provider_cooldown() -> None:
    clock = _Clock()
    gate = AdaptiveRpcGate(clock=clock)
    delegate = _Delegate()
    subtensor = GatedSubtensor(delegate, gate)

    with pytest.raises(RateLimited):
        gate.call(
            RpcPriority.METAGRAPH,
            lambda: (_ for _ in ()).throw(RuntimeError("429 retry after 4")),
        )

    subtensor.close()

    assert delegate.close_calls == 1


def test_gated_subtensor_reads_finalized_weight_evidence() -> None:
    subtensor = GatedSubtensor(_Delegate(), AdaptiveRpcGate())

    assert subtensor.get_block_hash(0) == "hash-0"
    assert subtensor.commit_reveal_enabled(netuid=1) is True
    assert subtensor.finalized_block() == 90
    assert subtensor.finalized_head() == (90, "finalized-hash")
    assert subtensor.last_updates_at(netuid=1, block=90) == (80,)
    assert subtensor.weights_at(netuid=1, block=90) == ((0, ((4, 65535),)),)
    assert subtensor.hotkeys_at(netuid=1, block=90) == (
        (0, "validator"),
        (4, "miner"),
    )
    assert subtensor.timelocked_weight_commits_at(netuid=1, block=90) == (
        ("validator", 81, "0x" + ("ab" * 311), 42),
        ("validator", 89, "beef", 43),
    )
    assert subtensor.timelocked_weight_reveals_between(
        netuid=1,
        validator_hotkey="validator",
        start_block=88,
        end_block=90,
    ) == (89,)
    assert (
        subtensor.cr4_reveal_deadline_at(netuid=1, block=90, finality_margin_blocks=12)
        == 732
    )


def test_gated_subtensor_caches_only_a_successful_genesis_read() -> None:
    delegate = _Delegate()
    reads: list[int | None] = []
    results: list[str | None | Exception] = [
        OSError("socket closed"),
        None,
        "0xgenesis",
    ]

    def block_hash(block: int | None = None) -> str | None:
        reads.append(block)
        if block != 0:
            return f"hash-{block}"
        result = results.pop(0)
        if isinstance(result, Exception):
            raise result
        return result

    delegate.get_block_hash = block_hash
    subtensor = GatedSubtensor(delegate, AdaptiveRpcGate())

    with pytest.raises(OSError, match="socket closed"):
        subtensor.get_block_hash(0)
    # A None read keeps its pre-cache rendering and is retried next time.
    assert subtensor.get_block_hash(0) == "None"
    assert [subtensor.get_block_hash(0) for _ in range(3)] == ["0xgenesis"] * 3
    # Other block hashes can be reorged away and are never cached.
    assert subtensor.get_block_hash(90) == subtensor.get_block_hash(90) == "hash-90"
    assert reads == [0, 0, 0, 90, 90]


def _virtual_gate(*, operation_timeout_seconds: float = 90) -> AdaptiveRpcGate:
    """A gate whose pacing advances a virtual clock instead of sleeping."""
    clock = _Clock()
    return AdaptiveRpcGate(
        clock=clock,
        sleeper=clock.sleep,
        operation_timeout_seconds=operation_timeout_seconds,
    )


def test_gated_subtensor_rejects_truncated_commitment_evidence() -> None:
    delegate = _Delegate()
    delegate.substrate.entries = [(f"epoch-{epoch}", []) for epoch in range(101)]
    subtensor = GatedSubtensor(delegate, _virtual_gate())

    with pytest.raises(WeightEvidenceLimitExceeded, match="commitment evidence"):
        subtensor.timelocked_weight_commits_at(netuid=1, block=90)

    assert [start for _name, start in delegate.substrate.reads] == [None, "99"]
    assert delegate.substrate.gated()


def test_gated_subtensor_accepts_complete_100_epoch_commitment_evidence() -> None:
    delegate = _Delegate()
    delegate.substrate.entries = [(f"epoch-{epoch}", []) for epoch in range(100)]
    subtensor = GatedSubtensor(delegate, _virtual_gate())

    assert subtensor.timelocked_weight_commits_at(netuid=1, block=90) == ()
    # A full page needs one more (gated) read to show it was the last.
    assert [start for _name, start in delegate.substrate.reads] == [None, "99"]
    assert delegate.substrate.gated()


@pytest.mark.parametrize(
    ("entries", "served", "starts"),
    [
        pytest.param(0, None, [None], id="empty"),
        # Only an empty page or a missing cursor ends the map.
        pytest.param(1, None, [None, "0"], id="short-first-page"),
        pytest.param(4, None, [None, "1", "3"], id="full-pages"),
        pytest.param(5, None, [None, "1", "3", "4"], id="short-last-page"),
        pytest.param(3, 1, [None, "0", "1", "2"], id="short-nonterminal-pages"),
    ],
)
def test_gated_query_map_reads_every_page_on_the_gate_worker(
    monkeypatch: pytest.MonkeyPatch,
    entries: int,
    served: int | None,
    starts: list[str | None],
) -> None:
    monkeypatch.setattr(rate_gate, "_QUERY_MAP_PAGE_SIZE", 2)
    delegate = _Delegate()
    delegate.substrate.entries = [(f"key-{n}", n) for n in range(entries)]
    delegate.substrate.served_per_page = served
    subtensor = GatedSubtensor(delegate, _virtual_gate())

    records = list(subtensor.query_map("Module", "Map", [7], 90))

    assert records == delegate.substrate.entries
    assert [start for _name, start in delegate.substrate.reads] == starts
    # Each page that lists keys reads their values in one storage query,
    # and every listing and query reads the pinned block hash.
    assert len(delegate.substrate.value_reads) == len(starts) - 1
    assert delegate.substrate.block_hashes == {"hash-90"}
    assert delegate.substrate.queries == {("Module", "Map", (7,), "hash-90")}
    assert delegate.substrate.gated()


def test_gated_query_map_reads_only_the_pages_a_caller_consumes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(rate_gate, "_QUERY_MAP_PAGE_SIZE", 2)
    delegate = _Delegate()
    delegate.substrate.entries = [(f"key-{n}", n) for n in range(5)]
    subtensor = GatedSubtensor(delegate, _virtual_gate())

    assert subtensor.query_map("Module", "Map", [7], 90) is not None
    assert delegate.substrate.reads == []
    assert len(list(islice(subtensor.query_map("Module", "Map", [7], 90), 2))) == 2
    assert len(delegate.substrate.reads) == 1
    assert delegate.substrate.gated()


@pytest.mark.parametrize("failure", ["throttled", "stalled"])
def test_gated_query_map_later_page_failure_surfaces_the_gate_signal(
    monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    monkeypatch.setattr(rate_gate, "_QUERY_MAP_PAGE_SIZE", 2)
    delegate = _Delegate()
    delegate.substrate.entries = [(f"key-{n}", n) for n in range(5)]
    release = threading.Event()

    def second_page_fails(page: int) -> None:
        if page == 1 and failure == "throttled":
            raise RuntimeError("HTTP 429 Too Many Requests")
        if page == 1:
            release.wait(timeout=10)

    delegate.substrate.before_page = second_page_fails
    subtensor = GatedSubtensor(delegate, _virtual_gate(operation_timeout_seconds=1))
    seen: list[tuple[object, object]] = []

    try:
        with pytest.raises(RateLimited if failure == "throttled" else ChainRpcStalled):
            seen.extend(subtensor.query_map("Module", "Map", [7], 90))
    finally:
        release.set()

    assert seen == delegate.substrate.entries[:2]
    assert len(delegate.substrate.reads) == 2
    assert delegate.substrate.gated()


@pytest.mark.parametrize(
    ("page_size", "stall", "missing_from", "error"),
    [
        pytest.param(
            1, False, None, "Module.Map has more than 2 pages", id="page-backstop"
        ),
        pytest.param(
            2, True, None, "Module.Map cursor did not advance", id="stalled-cursor"
        ),
        pytest.param(
            2,
            False,
            1,
            "Module.Map page has a listed key without a value",
            id="missing-values",
        ),
    ],
)
def test_gated_query_map_refuses_a_map_it_cannot_read_to_its_end(
    monkeypatch: pytest.MonkeyPatch,
    page_size: int,
    stall: bool,
    missing_from: int | None,
    error: str,
) -> None:
    monkeypatch.setattr(rate_gate, "_QUERY_MAP_PAGE_SIZE", page_size)
    monkeypatch.setattr(rate_gate, "_MAX_QUERY_MAP_PAGES", 2)
    delegate = _Delegate()
    delegate.substrate.entries = [(f"key-{n}", n) for n in range(5)]
    delegate.substrate.stall_cursor = stall
    delegate.substrate.values_missing_from_page = missing_from
    subtensor = GatedSubtensor(delegate, _virtual_gate())
    seen: list[tuple[object, object]] = []

    with pytest.raises(UnprovableStorageMap, match=error):
        seen.extend(subtensor.query_map("Module", "Map", [7], 90))

    # The refused page's records are never returned.
    assert seen == delegate.substrate.entries[:2]
    assert len(delegate.substrate.reads) == 2
    assert delegate.substrate.gated()


def _repeat_first_value(offset: int, changes: list[list[str | None]]) -> object:
    return [changes[0]] * len(changes) if offset == 2 else changes


def _null_second_value(offset: int, changes: list[list[str | None]]) -> object:
    return [changes[0], [changes[1][0], None]] if offset == 2 else changes


def _unreadable_values(offset: int, changes: list[list[str | None]]) -> object:
    return [[changes[0][0]], changes[1]] if offset == 2 else changes


def _unreadable_listing(offset: int, keys: list[str]) -> object:
    return [*keys[:1], 3] if offset == 2 else keys


def _listing_repeats_a_key(offset: int, keys: list[str]) -> object:
    return [keys[0]] * len(keys) if offset == 2 else keys


def _listing_outside_the_map(offset: int, keys: list[str]) -> object:
    return (
        [keys[0], "0xOther.Map" + keys[1][len("0xModule.Map") :]]
        if offset == 2
        else keys
    )


@pytest.mark.parametrize(
    ("withheld", "swapped", "rewrite_changes", "rewrite_listing", "error"),
    [
        pytest.param(
            {3},
            {},
            None,
            None,
            "page has a listed key without a value",
            id="second-withheld",
        ),
        pytest.param(
            {2},
            {},
            None,
            None,
            "page has a listed key without a value",
            id="first-withheld",
        ),
        # As many values as listed keys, one under a key the node did not list.
        pytest.param(
            set(),
            {3: ("key-x", 3)},
            None,
            None,
            "page has a value for an unlisted key",
            id="unlisted-key-for-a-listed-one",
        ),
        pytest.param(
            set(),
            {},
            _repeat_first_value,
            None,
            "page has two values for one listed key",
            id="value-repeated",
        ),
        pytest.param(
            set(),
            {},
            _null_second_value,
            None,
            "page has a listed key without a value",
            id="null-value",
        ),
        pytest.param(
            set(),
            {},
            _unreadable_values,
            None,
            "page has no readable values",
            id="values-unreadable",
        ),
        pytest.param(
            set(),
            {},
            None,
            _unreadable_listing,
            "page has no readable key listing",
            id="listing-unreadable",
        ),
        pytest.param(
            set(),
            {},
            None,
            _listing_repeats_a_key,
            "page has no readable key listing",
            id="listing-repeats-a-key",
        ),
        pytest.param(
            set(),
            {},
            None,
            _listing_outside_the_map,
            "page has no readable key listing",
            id="listing-outside-the-map",
        ),
    ],
)
def test_gated_query_map_refuses_a_page_unless_its_values_match_its_listing(
    monkeypatch: pytest.MonkeyPatch,
    withheld: set[int],
    swapped: dict[int, tuple[object, object]],
    rewrite_changes: Callable[[int, list[list[str | None]]], object] | None,
    rewrite_listing: Callable[[int, list[str]], object] | None,
    error: str,
) -> None:
    monkeypatch.setattr(rate_gate, "_QUERY_MAP_PAGE_SIZE", 2)
    delegate = _Delegate()
    substrate = delegate.substrate
    substrate.entries = [(f"key-{n}", n) for n in range(5)]
    substrate.values_withheld = withheld
    substrate.values_swapped = swapped
    substrate.rewrite_changes = rewrite_changes
    substrate.rewrite_listing = rewrite_listing
    subtensor = GatedSubtensor(delegate, _virtual_gate())
    seen: list[tuple[object, object]] = []

    with pytest.raises(UnprovableStorageMap, match=f"Module.Map {error}"):
        seen.extend(subtensor.query_map("Module", "Map", [7], 90))

    # Only the first page decodes; the refused page's raw values never do.
    assert seen == substrate.entries[:2]
    assert substrate.runtime.decoded == [4]
    assert [start for _name, start in substrate.reads] == [None, "1"]
    assert substrate.gated()


@pytest.mark.parametrize(
    ("swapped", "error"),
    [
        pytest.param({}, None, id="complete-page"),
        pytest.param(
            {1: ("key-x", 1)},
            "page has a value for an unlisted key",
            id="unlisted-for-listed",
        ),
    ],
)
def test_gated_query_map_matches_raw_keys_before_decoding_a_page(
    swapped: dict[int, tuple[object, object]], error: str | None
) -> None:
    delegate = _Delegate()
    substrate = delegate.substrate
    substrate.entries = [(f"key-{n}", n) for n in range(3)]
    substrate.values_swapped = swapped
    subtensor = GatedSubtensor(delegate, _virtual_gate())
    seen: list[tuple[object, object]] = []

    if error is None:
        seen.extend(subtensor.query_map("Module", "Map", [7], 90))
        assert seen == substrate.entries
        assert substrate.runtime.decoded == [6]
    else:
        # Three values for three listed keys, one under a key the node did
        # not list: nothing decodes and no record is returned.
        with pytest.raises(UnprovableStorageMap, match=error):
            seen.extend(subtensor.query_map("Module", "Map", [7], 90))
        assert seen == []
        assert substrate.runtime.decoded == []
    assert substrate.gated()


def test_deepcopy_gated_subtensor_preserves_live_transport() -> None:
    gate = AdaptiveRpcGate()
    delegate = _Delegate()
    subtensor = GatedSubtensor(delegate, gate)

    cloned = copy.deepcopy(subtensor)

    assert isinstance(cloned, GatedSubtensor)
    assert cloned is not subtensor
    assert cloned._delegate is delegate
    assert cloned._gate is gate


def test_deepcopy_gated_subtensor_memoizes_shared_transport_state() -> None:
    gate = AdaptiveRpcGate()
    delegate = _Delegate()
    subtensor = GatedSubtensor(delegate, gate)
    memo: dict[int, GatedSubtensor | bt.Subtensor | AdaptiveRpcGate] = {}

    cloned_subtensor = copy.deepcopy(subtensor, memo)

    assert cloned_subtensor._delegate is delegate
    assert cloned_subtensor._gate is gate
    assert memo[id(delegate)] is delegate
    assert memo[id(gate)] is gate


def test_gate_generation_rejects_a_different_transport() -> None:
    gate = AdaptiveRpcGate()
    GatedSubtensor(_Delegate(), gate)

    with pytest.raises(RpcGenerationAlreadyBound):
        GatedSubtensor(_Delegate(), gate)


class TestRpcMessageLimiter:
    def test_bursts_then_paces_under_the_ceiling(self) -> None:
        clock = _Clock()
        limiter = RpcMessageLimiter(
            rate_per_second=8.0, burst=6, clock=clock, sleeper=clock.sleep
        )

        times: list[float] = []
        for _ in range(28):
            limiter.acquire()
            times.append(clock.now)

        assert times[:6] == [0.0] * 6
        assert times[6] == pytest.approx(0.125)
        assert times[27] == pytest.approx(2.75)
        for start in times:
            in_window = [moment for moment in times if start <= moment < start + 1.0]
            assert len(in_window) <= 14

    def test_idle_refills_the_burst_allowance(self) -> None:
        clock = _Clock()
        limiter = RpcMessageLimiter(
            rate_per_second=8.0, burst=6, clock=clock, sleeper=clock.sleep
        )

        for _ in range(6):
            limiter.acquire()
        assert clock.sleeps is None

        clock.now += 100.0
        for _ in range(6):
            limiter.acquire()
        assert clock.sleeps is None

    def test_rejects_non_positive_configuration(self) -> None:
        with pytest.raises(ValueError):
            RpcMessageLimiter(rate_per_second=0.0)
        with pytest.raises(ValueError):
            RpcMessageLimiter(burst=0)

    def test_lock_is_released_before_sleeping(self) -> None:
        entered = threading.Event()
        release = threading.Event()

        def blocking_sleep(_seconds: float) -> None:
            entered.set()
            release.wait(timeout=2)

        limiter = RpcMessageLimiter(
            rate_per_second=1.0, burst=1, sleeper=blocking_sleep
        )
        limiter.acquire()
        waiter = threading.Thread(target=limiter.acquire)
        waiter.start()
        assert entered.wait(timeout=1)

        acquired = limiter._lock.acquire(timeout=1)
        assert acquired
        limiter._lock.release()
        release.set()
        waiter.join(timeout=2)
        assert not waiter.is_alive()


class _FakeWsConnection:
    def __init__(self, label: str) -> None:
        self.label = label
        self.sent: list[object] = []
        self.close_code: int | None = None
        self.closed = 0

    def send(self, *args: object, **kwargs: object) -> None:
        self.sent.append(args[0] if args else None)

    def recv(self, *args: object, **kwargs: object) -> str:
        return f"recv-{self.label}"

    def close(self) -> None:
        self.closed += 1


class _FakeSubstrate:
    def __init__(self) -> None:
        self.connections: list[_FakeWsConnection] = [_FakeWsConnection("conn-1")]
        self.ws: object = self.connections[0]

    def connect(self, init: bool = False) -> object:
        if init or getattr(self.ws, "close_code", None):
            conn = _FakeWsConnection(f"conn-{len(self.connections) + 1}")
            self.connections.append(conn)
            self.ws = conn
        return self.ws


class _FakeSubtensor(bt.Subtensor):
    def __init__(self) -> None:
        self.substrate = _FakeSubstrate()


class _NoSubstrateSubtensor(bt.Subtensor):
    def __init__(self) -> None:
        pass


def test_paced_connection_spends_a_permit_and_delegates() -> None:
    permits = {"count": 0}

    class _CountingLimiter(RpcMessageLimiter):
        def acquire(self) -> None:
            permits["count"] += 1

    underlying = _FakeWsConnection("c")
    paced = PacedSyncConnection(underlying, _CountingLimiter())

    paced.send("frame")

    assert permits["count"] == 1
    assert underlying.sent == ["frame"]
    assert paced.recv() == "recv-c"


def test_paced_send_propagates_errors_without_retry() -> None:
    class _Boom(_FakeWsConnection):
        def send(self, *args: object, **kwargs: object) -> None:
            self.sent.append("attempt")
            raise RuntimeError("429 throttled")

    underlying = _Boom("boom")
    paced = PacedSyncConnection(underlying, RpcMessageLimiter())

    with pytest.raises(RuntimeError, match="429"):
        paced.send("x")
    assert underlying.sent == ["attempt"]


def test_install_paces_and_delegates_sends() -> None:
    clock = _Clock()
    limiter = RpcMessageLimiter(
        rate_per_second=8.0, burst=1, clock=clock, sleeper=clock.sleep
    )
    subtensor = _FakeSubtensor()

    install_rpc_message_limiter(subtensor, limiter)

    assert isinstance(subtensor.substrate.ws, PacedSyncConnection)
    ws = subtensor.substrate.connect()
    assert isinstance(ws, PacedSyncConnection)

    ws.send("first")
    ws.send("second")

    assert clock.sleeps == [pytest.approx(0.125)]
    assert subtensor.substrate.connections[-1].sent == ["first", "second"]


def test_install_rewraps_reconnected_connection() -> None:
    clock = _Clock()
    limiter = RpcMessageLimiter(
        rate_per_second=8.0, burst=64, clock=clock, sleeper=clock.sleep
    )
    subtensor = _FakeSubtensor()
    install_rpc_message_limiter(subtensor, limiter)

    first = subtensor.substrate.connect()
    assert isinstance(first, PacedSyncConnection)
    assert len(subtensor.substrate.connections) == 1

    subtensor.substrate.connections[0].close_code = 1006
    reconnected = subtensor.substrate.connect()

    assert isinstance(reconnected, PacedSyncConnection)
    assert isinstance(subtensor.substrate.ws, PacedSyncConnection)
    assert len(subtensor.substrate.connections) == 2

    reconnected.send("after-reconnect")
    assert subtensor.substrate.connections[1].sent == ["after-reconnect"]
    assert subtensor.substrate.connections[0].sent == []


def test_install_is_idempotent() -> None:
    subtensor = _FakeSubtensor()
    limiter = RpcMessageLimiter()

    install_rpc_message_limiter(subtensor, limiter)
    connect_after_first = subtensor.substrate.connect
    install_rpc_message_limiter(subtensor, limiter)

    assert subtensor.substrate.connect is connect_after_first


def test_install_raises_when_transport_surface_missing() -> None:
    with pytest.raises(RpcLimiterInstallError):
        install_rpc_message_limiter(_NoSubstrateSubtensor(), RpcMessageLimiter())


def test_paced_connection_rejects_a_non_sendable_object() -> None:
    with pytest.raises(RpcLimiterInstallError):
        PacedSyncConnection(object(), RpcMessageLimiter())
