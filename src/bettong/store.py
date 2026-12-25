"""Content-addressed private store: originals, parser cache, assets and publication pointers."""

import hashlib
import os
import re
import secrets
import stat
import sys
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from pathlib import Path
from types import TracebackType
from typing import IO, Any, Literal, Self

from bettong.canonical import (
    canonical_json_bytes,
    digest_of,
    file_sha256,
    load_json,
    loads_strict,
    read_failure,
    sha256_hex,
    sync_directory,
    write_atomic,
)
from bettong.errors import BlockedError, PolicyDeniedError, PreconditionError, ValidationError

try:
    import fcntl
except ImportError:  # not a POSIX platform: opening a writer reports it
    fcntl = None  # type: ignore[assignment]

_SHA256 = re.compile(r"[0-9a-f]{64}")
_TEMPORARY = re.compile(r"\.[0-9a-f]{32}\.tmp")
_FOLDERS = ("raw", "cache", "assets")
_CHUNK = 1 << 20


class Store:
    """A data root holding raw/<sha256>, cache/<parser_key>/<digest>, assets/<digest>.json|zip and two pointers.

    An instance is not thread-safe and must not be shared between threads.

    One writer at a time holds an advisory lock on root/.lock until close(). Every read re-hashes what it
    returns. Any method raises ValidationError (store_path_unsafe) when a path it needs inside the store is a
    symlink or the wrong kind of file, and ValidationError (invalid_digest) for a digest or key that is not a
    lowercase SHA-256. Every write method raises PolicyDeniedError (store_readonly) on a read-only store,
    PreconditionError (store_closed) after close(), PreconditionError (write_failed) when the disk refuses,
    and PolicyDeniedError (store_cap_exceeded) before the store would pass max_total_bytes.
    """

    def __init__(self, root: Path, *, max_total_bytes: int | None = None, readonly: bool = False) -> None:
        """Open the store at root, an absolute path that is not a symlink.

        Params: max_total_bytes caps the bytes in raw, cache, assets and the pointers (None: no cap);
        readonly takes no lock and creates nothing.
        Side effects of a writer: creates root and its folders when missing, takes the lock, and deletes
        temporary files a crashed writer left in the folders.
        Raises PreconditionError (data_root_not_absolute, data_root_unsafe, data_root_missing for a reader,
        file_unreadable, platform_unsupported, write_failed) and BlockedError (store_locked, retryable).
        """
        self.root = Path(root)
        self.max_total_bytes = max_total_bytes
        self.readonly = readonly
        self._lock: IO[bytes] | None = None
        self._used = 0
        if not self.root.is_absolute():
            raise PreconditionError(
                f"data root is not absolute: {self.root}",
                code="data_root_not_absolute",
                next_action="Pass the data root as an absolute path.",
            )
        try:
            mode = self.root.lstat().st_mode
        except FileNotFoundError:
            mode = None
        except OSError as error:
            raise read_failure(self.root, error) from error
        if mode is not None and not stat.S_ISDIR(mode):
            raise PreconditionError(
                f"data root is a symlink or not a directory: {self.root}",
                code="data_root_unsafe",
                next_action="Pass the real directory that holds the store.",
            )
        if readonly:
            if mode is None:
                raise PreconditionError(
                    f"data root does not exist: {self.root}",
                    code="data_root_missing",
                    next_action="Correct the path, or open the store for writing once to create it.",
                )
            return
        if fcntl is None:
            raise _unsupported("file locking needs a POSIX platform")
        try:
            with _writing(self.root):
                self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
                self._lock = open(self._entry(".lock"), "ab", opener=_open_no_follow)
                self._take_lock(self._lock)
                self._used = self._sweep()
        except BaseException:
            self.close()
            raise

    def __enter__(self) -> Self:
        """Return the open store."""
        return self

    def __exit__(
        self, kind: type[BaseException] | None, error: BaseException | None, trace: TracebackType | None
    ) -> None:
        """Close the store."""
        self.close()

    def close(self) -> None:
        """Release the writer lock. Safe to call again; reads still work afterwards, writes do not."""
        if self._lock is not None:
            self._lock.close()

    def ingest_file(self, path: Path, *, max_bytes: int | None = None) -> str:
        """Copy a regular file into raw/ and return the SHA-256 of the bytes copied.

        Bytes already held are not copied again; a corrupt copy is replaced.
        Raises PreconditionError (file_missing, or file_unreadable for a symlink, a file that is not regular
        or a read failure), PolicyDeniedError (object_too_large past max_bytes) and the write errors of the class.
        """
        self.require_writer()
        try:
            with open(path, "rb", opener=_open_no_follow) as handle:
                if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                    raise PreconditionError(
                        f"not a regular file: {path}",
                        code="file_unreadable",
                        next_action="Pass the path of a regular file.",
                    )
                known = hashlib.file_digest(handle, "sha256").hexdigest()
                handle.seek(0)
                chunks = iter(lambda: handle.read(_CHUNK), b"")
                return self._install(chunks, "raw", known=known, max_bytes=max_bytes)[0]
        except OSError as error:
            raise read_failure(Path(path), error) from error

    def ingest_stream(self, chunks: Iterable[bytes], *, max_bytes: int | None = None) -> tuple[str, int]:
        """Copy chunks into raw/ and return (sha256, size).

        Both caps are checked before each chunk is written, so a stream must fit under the store cap even
        when its bytes turn out to be held already. Errors raised by chunks pass through unchanged.
        Raises PolicyDeniedError (object_too_large past max_bytes) and the write errors of the class.
        """
        return self._install(chunks, "raw", max_bytes=max_bytes)

    def raw_path(self, sha256: str) -> Path:
        """Return the path of a raw object after re-hashing it.

        Raises PreconditionError (object_missing) and ValidationError (object_corrupt).
        """
        path = self._object("raw", _checked_digest(sha256))
        if file_sha256(path) != sha256:
            raise _corrupt(path)
        return path

    def put_asset(self, payload: Any) -> str:
        """Store payload as canonical JSON in assets/<digest>.json and return the digest.

        Raises ValidationError (not_canonical) and the write errors of the class.
        """
        data = canonical_json_bytes(payload)
        return self._install([data], "assets", suffix=".json", known=sha256_hex(data))[0]

    def get_asset(self, digest: str) -> Any:
        """Return the JSON asset with this digest.

        Raises PreconditionError (object_missing) and ValidationError (object_corrupt, invalid_json).
        """
        return loads_strict(self._read_asset(digest, ".json"))

    def put_asset_bytes(self, data: bytes) -> str:
        """Store data in assets/<digest>.zip and return the digest. Raises the write errors of the class."""
        return self._install([data], "assets", suffix=".zip", known=sha256_hex(data))[0]

    def get_asset_bytes(self, digest: str) -> bytes:
        """Return the bytes of the zip asset with this digest.

        Raises PreconditionError (object_missing) and ValidationError (object_corrupt).
        """
        return self._read_asset(digest, ".zip")

    @staticmethod
    def parser_key(files: Sequence[Path], extra: Mapping[str, str] = {}) -> str:
        """Return the cache key of a parser: a digest of the interpreter version, file contents and extra hashes.

        files are bound by content and order, not by path. Raises PreconditionError (file_missing,
        file_unreadable).
        """
        return digest_of(
            {"python": sys.version, "files": [file_sha256(path) for path in files], "extra": dict(extra)}
        )

    def cache_put(self, key: str, data: bytes) -> str:
        """Store data in cache/<key>/<digest> and return the digest. Raises the write errors of the class."""
        return self._install([data], "cache", _checked_digest(key), known=sha256_hex(data))[0]

    def cache_get(self, key: str, digest: str) -> bytes | None:
        """Return cached bytes, or None when the entry is absent or corrupt."""
        path = self._entry("cache", _checked_digest(key), _checked_digest(digest))
        data = _read(path) if path.exists() else None
        return data if data is not None and sha256_hex(data) == digest else None

    def set_pointer(
        self, name: Literal["latest", "candidate"], digest: str, validate: Callable[[Any], bool | None]
    ) -> None:
        """Point name at a JSON asset after loading it and passing it to validate.

        validate refuses the asset by raising, which passes through, or by returning False. The old pointer
        is untouched when anything fails before the atomic swap.
        Raises ValidationError (invalid_pointer, pointer_refused), the errors of get_asset and the write
        errors of the class.
        """
        self.require_writer()
        path = self._pointer(name)
        if validate(self.get_asset(digest)) is False:
            raise ValidationError(
                f"validation refused the asset for pointer {name}: {digest}",
                code="pointer_refused",
                next_action="Correct the asset, store it again and point at the new digest.",
            )
        data = canonical_json_bytes({"digest": digest})
        growth = len(data) - _size(path)
        self._reserve(growth)
        write_atomic(path, data)
        self._used += growth

    def get_pointer(self, name: Literal["latest", "candidate"]) -> str | None:
        """Return the digest name points at, or None when it was never set.

        Raises ValidationError (invalid_pointer for an unknown name, pointer_corrupt, invalid_json).
        """
        path = self._pointer(name)
        if not path.exists():
            return None
        payload = load_json(path)
        if not isinstance(payload, dict) or payload.keys() != {"digest"} or not _is_digest(payload["digest"]):
            raise ValidationError(
                f"pointer is corrupt: {path}",
                code="pointer_corrupt",
                next_action="Set the pointer again to a validated asset.",
            )
        return str(payload["digest"])

    def _take_lock(self, handle: IO[bytes]) -> None:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise BlockedError(
                f"another writer holds the store: {self.root}",
                code="store_locked",
                next_action="Wait for the other writer to close the store, then retry.",
                retryable=True,
            ) from error
        except OSError as error:
            raise _unsupported(f"the data root does not support file locks: {error.strerror}") from error

    def _sweep(self) -> int:
        """Create missing folders, delete leftover temporary files and return the bytes held."""
        total = sum(_size(self._pointer(name)) for name in ("latest", "candidate"))
        for name in _FOLDERS:
            for parent, _, files in self._folder(name).walk(on_error=_raise):
                for file in files:
                    if _TEMPORARY.fullmatch(file):
                        (parent / file).unlink()
                    else:
                        total += (parent / file).lstat().st_size
        return total

    def _install(
        self,
        chunks: Iterable[bytes],
        *folder: str,
        suffix: str = "",
        known: str | None = None,
        max_bytes: int | None = None,
    ) -> tuple[str, int]:
        """Stream chunks to a temporary file in folder, then rename it to its digest. Return (digest, size).

        known is the expected digest: when an intact object within max_bytes already has it, nothing is written.
        """
        self.require_writer()
        if known is not None:
            path = self._entry(*folder, known + suffix)
            if _is_intact(path, known) and (max_bytes is None or _size(path) <= max_bytes):
                return known, _size(path)
        with _writing(self.root):
            directory = self._folder(*folder)
        temporary = directory / f".{secrets.token_hex(16)}.tmp"
        hasher = hashlib.sha256()
        size = 0
        try:
            with _writing(temporary):
                output = open(temporary, "xb", buffering=0)
            with output:
                for chunk in chunks:
                    size += len(chunk)
                    if max_bytes is not None and size > max_bytes:
                        raise PolicyDeniedError(
                            f"object is larger than {max_bytes} bytes",
                            code="object_too_large",
                            next_action="Use a smaller source, or one that no longer grows, or raise the byte cap in "
                            "the committed config.",
                        )
                    self._reserve(size)
                    hasher.update(chunk)
                    with _writing(temporary):
                        view = memoryview(chunk)
                        while view:  # an unbuffered write may be short
                            view = view[output.write(view) :]
                with _writing(temporary):
                    os.fsync(output.fileno())
            digest = hasher.hexdigest()
            path = self._entry(*folder, digest + suffix)
            if not _is_intact(path, digest):
                growth = size - _size(path)
                with _writing(path):
                    os.replace(temporary, path)
                    self._used += growth
                    sync_directory(directory)
        finally:
            with _writing(temporary):
                temporary.unlink(missing_ok=True)
        return digest, size

    def _read_asset(self, digest: str, suffix: str) -> bytes:
        path = self._object("assets", _checked_digest(digest) + suffix)
        data = _read(path)
        if sha256_hex(data) != digest:
            raise _corrupt(path)
        return data

    def _object(self, *parts: str) -> Path:
        path = self._entry(*parts)
        if not path.exists():
            raise PreconditionError(
                f"object is not in the store: {path}",
                code="object_missing",
                next_action="Ingest the object again, or correct the digest.",
            )
        return path

    def _pointer(self, name: str) -> Path:
        if name not in ("latest", "candidate"):
            raise ValidationError(
                f"unknown pointer {name!r}",
                code="invalid_pointer",
                next_action="Use latest or candidate.",
            )
        return self._entry(f"{name}.json")

    def _entry(self, *parts: str, directory: bool = False) -> Path:
        """Return root/parts, which may be absent, after checking every component that exists.

        Folders must be real directories and the last component a regular file (or a real directory).
        """
        target = self.root.joinpath(*parts)
        for path in (*reversed(target.parents[: len(parts)]), target):
            try:
                mode = path.lstat().st_mode
            except FileNotFoundError:
                break
            except OSError as error:
                raise read_failure(path, error) from error
            if not (stat.S_ISDIR(mode) if directory or path != target else stat.S_ISREG(mode)):
                raise ValidationError(
                    f"unsafe path in the store: {path}",
                    code="store_path_unsafe",
                    next_action="Remove the symlink or unexpected entry, then ingest the data again.",
                )
        return target

    def _folder(self, *parts: str) -> Path:
        path = self._entry(*parts, directory=True)
        if not path.exists():
            path.mkdir(mode=0o700, parents=True)
            sync_directory(path.parent)
        return path

    def _reserve(self, extra: int) -> None:
        if self.max_total_bytes is not None and extra > 0 and self._used + extra > self.max_total_bytes:
            raise PolicyDeniedError(
                f"store would pass its cap of {self.max_total_bytes} bytes",
                code="store_cap_exceeded",
                next_action="Free space in the store, or raise the cap in the committed config.",
            )

    def require_writer(self) -> None:
        """Raise unless this store is open for writing: PolicyDeniedError (store_readonly), PreconditionError
        (store_closed). No side effects.
        """
        if self.readonly:
            raise PolicyDeniedError(
                "the store is open read-only",
                code="store_readonly",
                next_action="Open the store without readonly to write.",
            )
        if self._lock is None or self._lock.closed:
            raise PreconditionError(
                "the store is closed", code="store_closed", next_action="Open the store again to write."
            )


@contextmanager
def _writing(path: Path) -> Iterator[None]:
    try:
        yield
    except OSError as error:
        raise PreconditionError(
            f"cannot write {path}: {error.strerror}",
            code="write_failed",
            next_action="Check that the data root is writable and has free space.",
        ) from error


def _open_no_follow(path: str, flags: int) -> int:
    # O_NONBLOCK keeps a FIFO from hanging the open; it has no effect on regular files.
    return os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)


def _raise(error: OSError) -> None:
    raise error


def _read(path: Path) -> bytes:
    try:
        return path.read_bytes()
    except OSError as error:
        raise read_failure(path, error) from error


def _size(path: Path) -> int:
    return path.lstat().st_size if path.exists() else 0


def _is_intact(path: Path, digest: str) -> bool:
    return path.exists() and file_sha256(path) == digest


def _is_digest(value: object) -> bool:
    return isinstance(value, str) and _SHA256.fullmatch(value) is not None


def _checked_digest(value: str) -> str:
    if not _is_digest(value):
        raise ValidationError(
            "digest or key is not a lowercase hex SHA-256",
            code="invalid_digest",
            next_action="Pass the 64-character lowercase hex value the store returned.",
        )
    return value


def _corrupt(path: Path) -> ValidationError:
    return ValidationError(
        f"object does not match its digest: {path}",
        code="object_corrupt",
        next_action="Store the original bytes again to repair the object.",
    )


def _unsupported(message: str) -> PreconditionError:
    return PreconditionError(
        message,
        code="platform_unsupported",
        next_action="Open the store on a POSIX platform with a local disk, or open it readonly.",
    )
