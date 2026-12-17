"""Minimal protobuf wire codec.

Lose It's mobile sync API speaks protobuf, but no ``.proto`` files are public,
so messages are built and read by field number. A schema-aware library would
add a dependency and a code-generation step for a handful of messages whose
layout was recovered by observation anyway.

Decoding is schemaless: every field comes back as a list of raw values, and
the caller, which knows the layout, decides which ``bytes`` are nested
messages, which are strings, and which 64-bit values are doubles.
"""

from __future__ import annotations

import struct
from typing import Any


class WireError(Exception):
    """The bytes are not a well-formed protobuf message."""


def _varint(value: int) -> bytes:
    # Negative int32/int64 go on the wire as their 64-bit two's complement,
    # which is how protobuf-java encodes the -1 "unset" sentinel Lose It uses.
    if value < 0:
        value &= (1 << 64) - 1
    out = bytearray()
    while True:
        byte = value & 0x7F
        value >>= 7
        if value:
            out.append(byte | 0x80)
        else:
            out.append(byte)
            return bytes(out)


class Msg:
    """Append-only message builder. Fields are written in call order."""

    __slots__ = ("_buf",)

    def __init__(self) -> None:
        self._buf = bytearray()

    def int(self, field: int, value: int) -> Msg:
        self._buf += _varint(field << 3) + _varint(int(value))
        return self

    def bool(self, field: int, value: bool) -> Msg:
        return self.int(field, 1 if value else 0)

    def double(self, field: int, value: float) -> Msg:
        self._buf += _varint((field << 3) | 1) + struct.pack("<d", float(value))
        return self

    def raw(self, field: int, value: bytes) -> Msg:
        self._buf += _varint((field << 3) | 2) + _varint(len(value)) + value
        return self

    def str(self, field: int, value: str | None) -> Msg:
        return self.raw(field, (value or "").encode("utf-8"))

    def msg(self, field: int, value: Msg) -> Msg:
        return self.raw(field, bytes(value))

    def __bytes__(self) -> bytes:
        return bytes(self._buf)


def _read_varint(buf: bytes, i: int) -> tuple[int, int]:
    shift = result = 0
    while True:
        if i >= len(buf):
            raise WireError("truncated varint")
        byte = buf[i]
        i += 1
        result |= (byte & 0x7F) << shift
        shift += 7
        if not byte & 0x80:
            return result, i
        if shift > 70:
            raise WireError("varint too long")


def parse(buf: bytes) -> dict[int, list[Any]]:
    """Decode one message into ``{field: [values]}``.

    Varints are returned as unsigned ints (see :func:`signed`), fixed64 as
    doubles (Lose It uses fixed64 only for doubles), fixed32 as floats, and
    length-delimited fields as ``bytes``.
    """
    out: dict[int, list[Any]] = {}
    i, n = 0, len(buf)
    while i < n:
        key, i = _read_varint(buf, i)
        field, wire_type = key >> 3, key & 7
        if field == 0:
            raise WireError("field number 0")
        value: Any
        if wire_type == 0:
            value, i = _read_varint(buf, i)
        elif wire_type == 1:
            if i + 8 > n:
                raise WireError("truncated fixed64")
            value = struct.unpack_from("<d", buf, i)[0]
            i += 8
        elif wire_type == 2:
            length, i = _read_varint(buf, i)
            if i + length > n:
                raise WireError("truncated length-delimited field")
            value = bytes(buf[i : i + length])
            i += length
        elif wire_type == 5:
            if i + 4 > n:
                raise WireError("truncated fixed32")
            value = struct.unpack_from("<f", buf, i)[0]
            i += 4
        else:
            raise WireError(f"unsupported wire type {wire_type}")
        out.setdefault(field, []).append(value)
    return out


def signed(value: int) -> int:
    """Reinterpret a decoded varint as a signed 64-bit integer."""
    return value - (1 << 64) if value >= 1 << 63 else value


def first(message: dict[int, list[Any]], field: int, default: Any = None) -> Any:
    values = message.get(field)
    return values[0] if values else default


def sub(message: dict[int, list[Any]], field: int) -> dict[int, list[Any]]:
    """The nested message in ``field``, or an empty one."""
    raw = first(message, field)
    return parse(raw) if isinstance(raw, bytes) else {}


def text(message: dict[int, list[Any]], field: int) -> str:
    raw = first(message, field)
    return raw.decode("utf-8", "replace") if isinstance(raw, bytes) else ""
