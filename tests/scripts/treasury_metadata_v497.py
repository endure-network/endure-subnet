"""Portable SCALE metadata projection, not a chain metadata capture.

Source: Subtensor 24e1fc7b12ea7ce9d390925dac602ba961997824 (spec 497).
runtime/src/lib.rs assigns Commitments index 18 and MaxFields = 3.
pallets/commitments/src/lib.rs defines call index 3, its field order, and
both optional NMaps. At mecid 0 the storage index is the netuid.
pallets/commitments/src/types.rs defines the custom Data tags (BigRaw =
136, bounded to 512 bytes), CommitmentInfo and Registration field order.
common/src/{lib,currency}.rs defines the integer newtypes and block width.
Type IDs are local to the projection. The V14 envelope has an unused stub
extrinsic/runtime type; no signed extensions or other pallets are projected.
SCALE doesn't encode BoundedVec bounds in the portable type definitions.
"""

from async_substrate_interface.types import Runtime
from scalecodec.base import RuntimeConfigurationObject
from scalecodec.type_registry import load_type_registry_preset

type MetadataValue = str | int | None | list[MetadataValue] | dict[str, MetadataValue]


def _field(
    ty: int, name: str | None = None, source_type: str | None = None
) -> dict[str, MetadataValue]:
    return {"type": ty, "name": name, "typeName": source_type, "docs": []}


def _variant(
    index: int, name: str, *fields: dict[str, MetadataValue]
) -> dict[str, MetadataValue]:
    return {"index": index, "name": name, "fields": list(fields), "docs": []}


def _storage(name: str, value: int) -> dict[str, MetadataValue]:
    return {
        "name": name,
        "modifier": "Optional",
        "type": {
            "Map": {
                "key": 13,
                "value": value,
                "hashers": [
                    "Identity",
                    "Twox64Concat",
                    "Identity",
                ],
            }
        },
        "default": "0x00",
        "documentation": [],
    }


def treasury_runtime() -> Runtime:
    types: list[MetadataValue] = []

    def add(ty: int, definition: dict[str, MetadataValue], path: str = "") -> None:
        types.append(
            {
                "id": ty,
                "type": {
                    "def": definition,
                    "path": path.split("::") if path else [],
                    "params": [],
                    "docs": [],
                },
            }
        )

    for i, primitive in enumerate(("u8", "u16", "u32", "u64")):
        add(i, {"primitive": primitive})
    for i, inner, path in (
        (4, 1, "subtensor_common::NetUid"),
        (5, 0, "subtensor_common::MechId"),
        (6, 1, "subtensor_common::NetUidStorageIndex"),
        (7, 3, "subtensor_common::currency::TaoBalance"),
        (8, 132, "sp_core::crypto::AccountId32"),
        (9, 14, "bounded_collections::bounded_vec::BoundedVec"),
        (15, 16, "bounded_collections::bounded_vec::BoundedVec"),
    ):
        add(i, {"composite": {"fields": [_field(inner)]}}, path)
    add(
        10,
        {"composite": {"fields": [_field(9, "fields")]}},
        "pallet_commitments::types::CommitmentInfo",
    )
    add(
        11,
        {
            "composite": {
                "fields": [
                    _field(7, "deposit"),
                    _field(2, "block"),
                    _field(10, "info"),
                ]
            }
        },
        "pallet_commitments::types::Registration",
    )
    add(
        12,
        {
            "variant": {
                "variants": [
                    _variant(
                        3,
                        "set_commitment_to",
                        _field(4, "netuid", "NetUid"),
                        _field(5, "mecid", "MechId"),
                        _field(0, "channel", "u8"),
                        _field(8, "hotkey", "T::AccountId"),
                        _field(10, "info", "Box<CommitmentInfo<T::MaxFields>>"),
                        _field(7, "max_burn", "TaoBalance"),
                    )
                ]
            }
        },
        "pallet_commitments::pallet::Call",
    )
    add(13, {"tuple": [6, 8, 0]})
    add(14, {"sequence": {"type": 17}})
    add(16, {"sequence": {"type": 0}})
    add(18, {"tuple": []})
    for size in range(129):
        add(100 + size, {"array": {"len": size, "type": 0}})
    add(
        17,
        {
            "variant": {
                "variants": [
                    _variant(0, "None"),
                    *(
                        _variant(size + 1, f"Raw{size}", _field(100 + size))
                        for size in range(129)
                    ),
                    *(
                        _variant(index, name, _field(132))
                        for index, name in enumerate(
                            ("BlakeTwo256", "Sha256", "Keccak256", "ShaThree256"),
                            start=130,
                        )
                    ),
                    _variant(
                        134,
                        "TimelockEncrypted",
                        _field(15, "encrypted"),
                        _field(3, "reveal_round"),
                    ),
                    _variant(135, "ResetBondsFlag"),
                    _variant(136, "BigRaw", _field(15)),
                    _variant(
                        137,
                        "TimelockRevealFailed",
                        _field(15, "encrypted"),
                        _field(3, "reveal_round"),
                    ),
                ]
            }
        },
        "pallet_commitments::types::Data",
    )

    codec = RuntimeConfigurationObject(ss58_format=42)
    codec.update_type_registry(load_type_registry_preset("core") or {})
    envelope = codec.create_scale_object("MetadataVersioned").encode(
        (
            "0x6d657461",
            {
                "V14": {
                    "types": {"types": types},
                    "pallets": [
                        {
                            "name": "Commitments",
                            "index": 18,
                            "calls": {"ty": 12},
                            "storage": {
                                "prefix": "Commitments",
                                "entries": [
                                    _storage("ChannelCommitmentOf", 11),
                                    _storage("ChannelReservePayerOf", 8),
                                ],
                            },
                            "event": None,
                            "constants": [],
                            "error": None,
                        }
                    ],
                    "extrinsic": {"ty": 18, "version": 4, "signed_extensions": []},
                    "runtime_type": 18,
                }
            },
        )
    )
    return Runtime.deserialize(
        {
            "metadata_value": envelope.data,
            "ss58_format": 42,
            "chain": "treasury-fixture",
            "type_registry": {},
            "runtime_info": {"specVersion": 497},
        }
    )
