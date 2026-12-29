"""Strict JSON encoding and decoding for OpenSea and RPC messages."""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any


def encode_json(value: object) -> bytes:
    return json.dumps(value, separators=(",", ":"), allow_nan=False).encode()


def decode_json(body: bytes | bytearray, parse_float: Callable[[str], Any] = float) -> Any:
    """Decode a complete JSON document, raising ValueError for any invalid body."""
    try:
        return json.loads(
            body, parse_float=parse_float, parse_constant=_reject_nonstandard_json_number
        )
    except RecursionError as error:
        raise ValueError("JSON is nested too deeply") from error


def _reject_nonstandard_json_number(value: str) -> None:
    raise ValueError(f"nonstandard JSON number: {value}")
