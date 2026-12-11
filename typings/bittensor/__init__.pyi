"""Minimal hand-curated bittensor type stub.

Covers only the public surface we use in endure/ and neurons/. Extend as
needed. Primary purpose: catch pre-v10 lowercase-API drift
(bt.wallet -> bt.Wallet etc.) at typecheck time.
"""

from collections.abc import Iterable, Mapping
from typing import Any, Self

from . import mock as mock
from .core.types import ExtrinsicResponse
from .utils.btlogging import logging as logging

class Wallet:
    hotkey: Any
    coldkey: Any
    def __init__(self, *args: Any, **kwargs: Any) -> None: ...
    @classmethod
    def add_args(cls, parser: Any) -> None: ...

class _ScaleValue:
    value: object

class _AlphaBalance:
    rao: int

class _ScaleBytes:
    def to_hex(self) -> str: ...

class _ComposedCall:
    data: _ScaleBytes

class _QueryMapPage:
    """One page of decoded (key, value) records; its cursor is the last key."""

    records: list[tuple[object, object]]
    last_key: str | None

class _StorageKey:
    def to_hex(self) -> str | None: ...

class _Substrate:
    def get_chain_finalised_head(self) -> str: ...
    def get_block_number(self, block_hash: str) -> int: ...
    def query_map(
        self,
        module: str,
        storage_function: str,
        params: list[int | str] | None = ...,
        block_hash: str | None = ...,
        max_results: int | None = ...,
        start_key: str | None = ...,
        page_size: int = ...,
    ) -> _QueryMapPage: ...
    def create_storage_key(
        self,
        pallet: str,
        storage_function: str,
        params: list[int | str] | None = ...,
        block_hash: str | None = ...,
    ) -> _StorageKey: ...
    def rpc_request(
        self, method: str, params: list[object] | None
    ) -> dict[str, object]: ...
    def compose_call(
        self,
        *,
        call_module: str,
        call_function: str,
        call_params: Mapping[str, object],
        block_hash: str,
    ) -> _ComposedCall: ...

class Subtensor:
    chain_endpoint: str
    substrate: _Substrate
    def __init__(self, *args: Any, **kwargs: Any) -> None: ...
    @classmethod
    def add_args(cls, parser: Any) -> None: ...
    def metagraph(self, netuid: int) -> "Metagraph": ...
    def get_metagraph_info(
        self,
        netuid: int,
        *,
        selected_indices: list[int] | None = ...,
        block: int | None = ...,
    ) -> "MetagraphInfo | None": ...
    def get_block_hash(self, block: int | None = ...) -> str: ...
    def get_commitment_metadata(
        self, netuid: int, hotkey_ss58: str, block: int | None = ...
    ) -> object: ...
    def get_stake(
        self,
        coldkey_ss58: str,
        hotkey_ss58: str,
        netuid: int,
        block: int | None = ...,
    ) -> _AlphaBalance: ...
    def set_commitment(
        self,
        wallet: Wallet,
        netuid: int,
        data: str,
        *,
        mev_protection: bool = ...,
        period: int | None = ...,
        raise_error: bool = ...,
        wait_for_inclusion: bool = ...,
        wait_for_finalization: bool = ...,
        wait_for_revealed_execution: bool = ...,
    ) -> ExtrinsicResponse: ...
    def serve_axon(self, *args: Any, **kwargs: Any) -> Any: ...
    def subnet(self, netuid: int, block: int | None = ...) -> "DynamicInfo": ...
    def query_runtime_api(
        self,
        runtime_api: str,
        method: str,
        params: list[Any] | dict[str, Any] | None = ...,
        block: int | None = ...,
    ) -> object: ...
    def is_hotkey_registered(self, *args: Any, **kwargs: Any) -> bool: ...
    def get_current_block(self) -> int: ...
    def min_allowed_weights(self, *args: Any, **kwargs: Any) -> int: ...
    def max_weight_limit(self, *args: Any, **kwargs: Any) -> float: ...
    def set_weights(self, *args: Any, **kwargs: Any) -> Any: ...
    def weights(self, netuid: int) -> Any: ...
    def query_module(
        self,
        module: str,
        name: str,
        params: list[int | str] | None = ...,
        block: int | None = ...,
    ) -> _ScaleValue: ...
    # Decoded (key, value) pairs; values are plain Python, not ScaleObj.
    def query_map(
        self,
        module: str,
        name: str,
        params: list[int | str] | None = ...,
        block: int | None = ...,
    ) -> Iterable[tuple[object, object]]: ...
    def close(self) -> None: ...

class MetagraphInfo:
    """Subset of SDK 10.5's chain snapshot used for emission safety."""

    block: int
    owner_hotkey: str | None
    owner_coldkey: str | None
    hotkeys: list[str]
    coldkeys: list[str]
    validator_permit: list[bool]
    last_update: list[int]
    weights_rate_limit: int
    # Devnet cycle evidence only; Balance values are printed, never computed on.
    incentives: list[float]
    emission: list[object]
    # Treasury update preflight: raw u16 Kappa and integer stake in rao.
    kappa: int
    max_validators: int
    active: list[bool]
    total_stake: list[_AlphaBalance]

class Metagraph:
    n: Any
    hotkeys: list[Any]
    axons: list[Any]
    uids: Any
    validator_permit: list[bool]
    last_update: list[int]
    S: Any
    def __init__(self, *args: Any, **kwargs: Any) -> None: ...
    def sync(self, *args: Any, **kwargs: Any) -> None: ...

class DynamicInfo:
    tao_in: Any
    alpha_in: Any
    price: Any

class Axon:
    ip: str
    port: int
    external_ip: str
    external_port: int
    wallet: Wallet
    def __init__(self, *args: Any, **kwargs: Any) -> None: ...
    @classmethod
    def add_args(cls, parser: Any) -> None: ...
    def attach(self, *args: Any, **kwargs: Any) -> "Axon": ...
    def serve(self, *args: Any, **kwargs: Any) -> "Axon": ...
    def start(self) -> "Axon": ...
    def stop(self) -> "Axon": ...

class Dendrite:
    keypair: Any
    def __init__(
        self, wallet: Wallet | None = ..., *args: Any, **kwargs: Any
    ) -> None: ...
    # __call__ delegates to aquery: broadcast a synapse to a list of axons.
    async def __call__(self, *args: Any, **kwargs: Any) -> Any: ...
    async def forward(self, *args: Any, **kwargs: Any) -> Any: ...
    def close_session(self, using_new_loop: bool = ...) -> None: ...
    async def aclose_session(self) -> None: ...
    def preprocess_synapse_for_request(
        self, *args: Any, **kwargs: Any
    ) -> "Synapse": ...

class Synapse:
    # bt.Synapse is an extensible Pydantic model — subclasses add
    # arbitrary fields (dummy_input, dummy_output, ...). Allow any
    # attribute access so pyright doesn't flag scaffold/test subclasses.
    dendrite: Any
    @classmethod
    def from_headers(cls, headers: Mapping[str, str]) -> Self: ...
    def __init__(self, *args: Any, **kwargs: Any) -> None: ...
    def __getattr__(self, name: str) -> Any: ...
    def __setattr__(self, name: str, value: Any) -> None: ...
    def copy(self) -> "Synapse": ...

class AxonInfo:
    ip: str
    port: int
    is_serving: bool
    def __init__(self, *args: Any, **kwargs: Any) -> None: ...

class Config:
    # bt.Config is a dynamic argparse-backed namespace. Let attribute
    # access return Any so callers can read cfg.netuid, cfg.neuron.xxx,
    # cfg.blacklist.xxx, etc. without pyright false positives.
    def __init__(self, *args: Any, **kwargs: Any) -> None: ...
    def __getattr__(self, name: str) -> Any: ...
    # True only when the command line supplied the parameter (not defaulted).
    def is_set(self, param_name: str) -> bool: ...

class MockSubtensor(Subtensor):
    chain_state: dict[str, Any]
    block_number: int
    substrate: Any
    def get_hyperparameter(
        self, param_name: str, netuid: int, block: int | None = ...
    ) -> Any: ...
    def __init__(self, *args: Any, **kwargs: Any) -> None: ...
    def force_register_neuron(
        self,
        *,
        netuid: int,
        hotkey_ss58: str,
        coldkey_ss58: str,
        balance: int,
        stake: int,
    ) -> Any: ...
    def create_subnet(self, netuid: int) -> None: ...
    def do_block_step(self) -> None: ...
    def neurons(self, netuid: int, block: int | None = ...) -> list["NeuronInfo"]: ...
    def weights_rate_limit(self, netuid: int, block: int | None = ...) -> int: ...
    def _get_most_recent_storage(
        self, values: dict[int, Any], block: int | None = ...
    ) -> Any: ...

class NeuronInfo:
    hotkey: str
    coldkey: str
    validator_permit: bool
    last_update: int

# NOTE: bt.MockWallet does NOT exist in v10.x. Use bittensor_wallet.mock.get_mock_wallet
# NOTE: bt.wallet/subtensor/metagraph/dendrite/axon lowercase names do NOT exist
