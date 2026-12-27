"""Versioned, streaming commitments to ordered, caller-canonicalized records."""

from __future__ import annotations

import hashlib
from collections.abc import Iterable, Sequence
from typing import Final

ROW_CHUNK: Final = 65_536
UNIT_CHUNK: Final = 4_096
_PREFIX: Final = b"bettong.logical-tree/1\x00"


class _Absent:
    """The field is absent, distinct from a present null."""


ABSENT: Final = _Absent()


def _u64(value: int) -> bytes:
    if not 0 <= value < 2**64:
        raise ValueError("length or count exceeds the tree format")
    return value.to_bytes(8, "big")


def _frame(value: bytes) -> bytes:
    return _u64(len(value)) + value


def _text(value: str) -> bytes:
    if not isinstance(value, str):
        raise TypeError("expected text")
    return value.encode("utf-8", errors="strict")


def encode_field(
    name: str,
    kind: str,
    value: str | bytes | int | bool | None | _Absent,
    *,
    width: int = 0,
    scale: int = 0,
) -> bytes:
    """Encode a named typed field; ABSENT and None have different encodings.

    Kinds are text, bytes, bool, int, uint and floatbits. Int and uint require
    width 1, 2, 4, 8 or 16 bytes, big endian; scale is a signed decimal
    exponent. Floatbits requires width 4 or 8 and exactly that many big-endian
    bytes. Other kinds require zero width and scale. Raises TypeError or
    ValueError for invalid fields, and UnicodeError for invalid Unicode.
    """
    tags = {"text": 1, "bytes": 2, "bool": 3, "int": 4, "uint": 5, "floatbits": 6}
    if kind not in tags:
        raise ValueError("unknown field kind")
    if type(width) is not int or type(scale) is not int or not -(2**31) <= scale < 2**31:
        raise ValueError("invalid width or scale")
    if kind in ("int", "uint"):
        if width not in (1, 2, 4, 8, 16):
            raise ValueError("invalid integer width")
    elif kind == "floatbits":
        if width not in (4, 8) or scale != 0:
            raise ValueError("invalid float bit width or scale")
    elif width != 0 or scale != 0:
        raise ValueError("width and scale do not apply to this kind")
    if value is ABSENT:
        status, payload = 0, b""
    elif value is None:
        status, payload = 1, b""
    else:
        status = 2
        if kind == "text" and isinstance(value, str):
            payload = _text(value)
        elif kind == "bytes" and isinstance(value, bytes):
            payload = value
        elif kind == "bool" and type(value) is bool:
            payload = bytes([int(value)])
        elif kind in ("int", "uint") and type(value) is int:
            try:
                payload = value.to_bytes(width, "big", signed=kind == "int")
            except OverflowError as error:
                raise ValueError("integer does not fit its declared width") from error
        elif kind == "floatbits" and isinstance(value, bytes) and len(value) == width:
            payload = value
        else:
            raise TypeError("field value does not match its declared kind")
    return (
        _frame(_text(name))
        + bytes([tags[kind], width])
        + scale.to_bytes(4, "big", signed=True)
        + bytes([status])
        + _frame(payload)
    )


def encode_record(table: str, part: str, fields: Sequence[bytes]) -> bytes:
    """Encode table, part and ordered encoded fields as a logical column record.

    Callers define the column order and must supply every field, using ABSENT
    where a field is absent. Table and part are exact UTF-8 strings.
    """
    return (
        b"bettong.column-record/1\x00"
        + _frame(_text(table))
        + _frame(_text(part))
        + _u64(len(fields))
        + b"".join(_frame(field) for field in fields)
    )


def _node(context: bytes, level: int, left: bytes, right: bytes) -> bytes:
    return hashlib.sha256(_PREFIX + b"node\x00" + context + _u64(level) + left + right).digest()


def root(domain: str, records: Iterable[bytes], *, units: bool = False) -> str:
    """Return a logical tree root, consuming records once in their given order.

    Each caller-canonicalized record is framed by its byte length. Chunking
    uses 65,536 records, or 4,096 with units=True, independently of input
    batching. Memory is bounded by one supplied record and a logarithmic hash
    stack. The caller owns ordering, encoding and domain selection.
    """
    if type(units) is not bool:
        raise TypeError("units must be a bool")
    domain_bytes = _text(domain)
    if not domain_bytes:
        raise ValueError("domain must not be empty")
    context = _frame(domain_bytes) + bytes([int(units)])
    chunk_size = UNIT_CHUNK if units else ROW_CHUNK
    stack: list[bytes | None] = []
    chunk = None
    chunk_count = 0
    total = 0
    chunks = 0

    def finish_leaf() -> None:
        nonlocal chunk, chunk_count, chunks
        if chunk is None:
            return
        chunk.update(_u64(chunk_count))
        node = chunk.digest()
        level = 0
        while level < len(stack) and stack[level] is not None:
            left = stack[level]
            assert left is not None
            node = _node(context, level, left, node)
            stack[level] = None
            level += 1
        if level == len(stack):
            stack.append(node)
        else:
            stack[level] = node
        chunks += 1
        chunk = None
        chunk_count = 0

    for record in records:
        if not isinstance(record, bytes):
            raise TypeError("records must be bytes")
        if chunk is None:
            chunk = hashlib.sha256(_PREFIX + b"leaf\x00" + context + _u64(chunks))
        chunk.update(_u64(len(record)))
        chunk.update(record)
        chunk_count += 1
        total += 1
        if chunk_count == chunk_size:
            finish_leaf()
    finish_leaf()
    node = None
    for level, left in enumerate(stack):
        if left is not None:
            node = left if node is None else _node(context, level, left, node)
    if node is None:
        node = hashlib.sha256(_PREFIX + b"empty\x00" + context).digest()
    return hashlib.sha256(_PREFIX + b"root\x00" + context + _u64(total) + _u64(chunks) + node).hexdigest()
