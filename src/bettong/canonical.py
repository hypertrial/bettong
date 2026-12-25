"""Canonical JSON, digests, sealed records, strict JSON loading and atomic writes."""

import hashlib
import json
import math
import os
import secrets
from collections.abc import Mapping
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from bettong.errors import PreconditionError, ValidationError

# Made once: json.dumps and json.loads with options build a new codec on every call.
_ENCODER = json.JSONEncoder(sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def canonical_json_bytes(payload: Any) -> bytes:
    """Return the canonical UTF-8 JSON of payload: sorted keys, compact separators, no ASCII escaping.

    Tuples are written as arrays. Raises ValidationError (not_canonical) on NaN or Infinity, non-JSON
    types, non-string keys, lone surrogates, circular references and nesting too deep to encode.
    """
    try:
        text = _ENCODER.encode(payload)
        _reject_non_string_keys(payload)
        return text.encode("utf-8")
    except (TypeError, ValueError, RecursionError) as error:
        raise ValidationError(
            f"payload has no canonical JSON form: {error}",
            code="not_canonical",
            next_action="Use only string-keyed objects, arrays, valid Unicode strings, finite numbers, "
            "booleans and null.",
        ) from error


def _reject_non_string_keys(payload: Any) -> None:
    # The encoder silently coerces int, float, bool and None keys. It has already ruled out cycles.
    pending = [payload]
    while pending:
        node = pending.pop()
        if isinstance(node, dict):
            for key in node:
                if not isinstance(key, str):
                    raise TypeError(f"object key of type {type(key).__name__} is not a string")
            children: Any = node.values()
        elif isinstance(node, list | tuple):
            children = node
        else:
            continue
        pending += [child for child in children if isinstance(child, dict | list | tuple)]


def sha256_hex(data: bytes) -> str:
    """Return the lowercase hex SHA-256 of data."""
    return hashlib.sha256(data).hexdigest()


def digest_of(payload: Any) -> str:
    """Return the SHA-256 of payload's canonical JSON. Raises ValidationError (not_canonical)."""
    return sha256_hex(canonical_json_bytes(payload))


def file_sha256(path: Path) -> str:
    """Return the SHA-256 of a file, read in chunks.

    Raises PreconditionError (file_missing, or file_unreadable for any other read failure).
    """
    try:
        with open(path, "rb") as handle:
            return hashlib.file_digest(handle, "sha256").hexdigest()
    except OSError as error:
        raise read_failure(path, error) from error


def seal_record(record: Mapping[str, Any]) -> dict[str, Any]:
    """Return a shallow copy of record whose ``digest`` covers every other field.

    An existing ``digest`` is ignored and replaced. Raises ValidationError (not_canonical).
    """
    body = _without_digest(record)
    return {**body, "digest": digest_of(body)}


def verify_seal(record: Mapping[str, Any]) -> bool:
    """Return True when record's ``digest`` matches its other fields, False when missing or wrong.

    Raises ValidationError (not_canonical) when the record has no canonical form.
    """
    return record.get("digest") == digest_of(_without_digest(record))


def _without_digest(record: Mapping[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in record.items() if key != "digest"}


def loads_strict(data: bytes | str) -> Any:
    """Parse JSON text, or UTF-8 bytes, and return the value.

    Raises ValidationError (invalid_json) on malformed JSON or UTF-8, duplicate object keys, NaN or
    Infinity (including numbers that overflow to infinity), decimals a float would round or underflow,
    integers too long for Python to convert and nesting too deep to parse.
    """
    try:
        return _DECODER.decode(data.decode("utf-8") if isinstance(data, bytes) else data)
    except (ValueError, RecursionError, InvalidOperation) as error:
        raise ValidationError(
            f"invalid JSON: {error}",
            code="invalid_json",
            next_action="Supply valid UTF-8 JSON with unique object keys and finite numbers. "
            "Write high-precision values as strings.",
        ) from error


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate object key {key!r}")
        result[key] = value
    return result


def _exact_float(text: str) -> float:
    value = float(text)
    if not math.isfinite(value):
        raise ValueError("number is not finite")
    if Decimal(text) != Decimal(repr(value)):
        raise ValueError("number would be rounded to fit a float")
    return value


_DECODER = json.JSONDecoder(
    object_pairs_hook=_unique_object, parse_float=_exact_float, parse_constant=_exact_float
)


def load_json(path: Path) -> Any:
    """Read a file and parse it with loads_strict.

    Raises PreconditionError (file_missing, or file_unreadable for any other read failure) and
    ValidationError (invalid_json).
    """
    try:
        data = path.read_bytes()
    except OSError as error:
        raise read_failure(path, error) from error
    return loads_strict(data)


def read_failure(path: Path, error: OSError) -> PreconditionError:
    """Return the PreconditionError for an OSError raised while reading path, for the caller to raise.

    The code is file_missing for a missing file and file_unreadable otherwise. No side effects.
    """
    if isinstance(error, FileNotFoundError):
        return PreconditionError(
            f"file not found: {path}", code="file_missing", next_action="Create the file or correct the path."
        )
    return PreconditionError(
        f"cannot read {path}: {error.strerror}",
        code="file_unreadable",
        next_action="Check that the path is a regular file and is readable.",
    )


def sync_directory(path: Path) -> None:
    """Fsync a directory so that a rename or new entry in it is durable. Lets OSError through."""
    descriptor = os.open(path, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def write_atomic(path: Path, data: bytes) -> None:
    """Write data to path so that readers see either the old content or all of the new content.

    Side effects: writes and fsyncs a temporary file beside path, renames it over path, then fsyncs
    the directory. The temporary file is removed on failure. The parent directory must exist.
    Raises PreconditionError (write_failed). If only the final directory fsync fails, path already
    holds the new content.
    """
    temporary = path.parent / f".{secrets.token_hex(16)}.tmp"
    try:
        try:
            with open(temporary, "xb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)
        sync_directory(path.parent)
    except OSError as error:
        raise PreconditionError(
            f"cannot write {path}: {error.strerror}",
            code="write_failed",
            next_action="Check that the parent directory exists, is writable and has free space.",
        ) from error


def utc_now() -> str:
    """Return the current UTC time as YYYY-MM-DDTHH:MM:SSZ."""
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
