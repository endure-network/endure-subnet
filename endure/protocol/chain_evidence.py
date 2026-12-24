"""Finalized storage evidence a read cannot prove.

Consensus code counts such evidence as unprovable. A failed or throttled read
raises the transport's own error instead, and the chain adapter must not
classify these as throttling.
"""

from __future__ import annotations

import struct
from typing import Final

from scalecodec.exceptions import (
    InvalidScaleTypeValueException,
    RemainingScaleBytesNotEmptyException,
)

# What a finalized read raises when the runtime's bytes do not decode as the
# expected type: deterministic for that block, so unprovable evidence.
SCALE_DECODE_ERRORS: Final = (
    InvalidScaleTypeValueException,
    RemainingScaleBytesNotEmptyException,
    struct.error,
    IndexError,
)


class UnprovableStorageMap(RuntimeError):
    """A storage map read whose pages could not reach the map's end.

    Raised when the pagination cursor stops advancing or the read outruns its
    page backstop, so the entries already returned may not be all of them.
    """
