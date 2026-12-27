"""Content-addressed private store: originals, assets and publication pointers."""

import hashlib
import heapq
import os
import re
import secrets
import shutil
import stat
import struct
import subprocess
from collections.abc import Callable, Generator, Iterable, Iterator, Mapping
from contextlib import ExitStack, closing, contextmanager, suppress
from itertools import islice
from pathlib import Path
from types import TracebackType
from typing import IO, Any, Literal, Self

from bettong.canonical import (
    canonical_json_bytes,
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
_FOLDERS = ("raw", "cache", "assets", "scratch")
_CHUNK = 1 << 20
_FRAME = struct.Struct("<II")  # the key and line lengths before each item of a sorted run
_BATCH = 256  # lines joined per write

MAX_PACK_BYTES = 1 << 30
MAX_HELD = 200_000  # items sorted_lines holds in memory
MAX_HELD_BYTES = 1 << 27  # bytes of their keys and lines
MAX_MERGE = 64  # sorted runs read at once, one file handle each


def sort_key(*parts: str) -> bytes:
    """Return bytes that sort as the tuple of parts does, text by code points."""
    # NUL NUL ends a part and sorts below the escaped NUL, so no part can imitate a boundary.
    return "".join([part.replace("\0", "\0\1") + "\0\0" for part in parts]).encode("utf-8", "surrogatepass")


def guard_git_destination(path: Path) -> None:
    """Refuse a destination exposed to a remote-backed Git checkout before writing."""
    try:
        resolved = Path(path).resolve()
        env = {key: value for key, value in os.environ.items() if not key.upper().startswith("GIT_")}
        env.update(
            GIT_CONFIG_NOSYSTEM="1",
            GIT_CONFIG_GLOBAL=os.devnull,
            GIT_CONFIG_SYSTEM=os.devnull,
            GIT_TERMINAL_PROMPT="0",
            GIT_OPTIONAL_LOCKS="0",
        )
        for root in (resolved, *resolved.parents):
            marker = root / ".git"
            try:
                marker.lstat()
            except (FileNotFoundError, NotADirectoryError):
                continue
            check = _git(root, env, "rev-parse", "--show-toplevel")
            if check.returncode != 0 or Path(os.fsdecode(check.stdout).strip()).resolve() != root:
                raise OSError("cannot inspect Git checkout")
            remotes = _git(root, env, "remote")
            if remotes.returncode != 0:
                raise OSError("cannot inspect Git remotes")
            if not remotes.stdout.strip():
                continue
            relative = resolved.relative_to(root).as_posix()
            if relative == ".":
                raise PolicyDeniedError(
                    "destination is exposed to a remote-backed Git checkout",
                    code="data_in_repository",
                    next_action="Use a directory ignored by Git with no tracked files, or outside the checkout.",
                )
            tracked = _git(root, env, "ls-files", "-z", "--", ":(literal)" + relative)
            if tracked.returncode != 0:
                raise OSError("cannot inspect Git protection")
            if tracked.stdout or not _ignored_directory(root, env, relative):
                raise PolicyDeniedError(
                    "destination is exposed to a remote-backed Git checkout",
                    code="data_in_repository",
                    next_action="Use a directory ignored by Git with no tracked files, or outside the checkout.",
                )
    except (OSError, subprocess.SubprocessError, RuntimeError, ValueError) as error:
        raise PreconditionError(
            "cannot confirm Git protection for destination",
            code="git_check_failed",
            next_action="Repair the Git checkout and retry, or use a destination outside Git.",
        ) from error


def _ignored_directory(root: Path, env: Mapping[str, str], relative: str) -> bool:
    """Require Git to exclude the directory node. Child patterns can leave exceptions exposed."""

    def ignored(path: str) -> bool:
        answer = _git(root, env, "check-ignore", "--no-index", "-q", "--", path)
        if answer.returncode not in (0, 1):
            raise OSError("cannot inspect Git exclusions")
        return answer.returncode == 0

    directory = root / relative
    if directory.exists():
        return ignored(relative)
    # Git cannot apply directory-only exclusions or negations to a missing node.
    # A trailing slash is a preliminary test only. Probe the actual empty directory
    # before writing any files. Remove only empty directories created by this call.
    if not ignored(relative + "/"):
        return False
    created: list[Path] = []
    try:
        current = root
        for part in Path(relative).parts:
            current /= part
            try:
                current.mkdir(mode=0o700)
            except FileExistsError:
                if current.is_symlink() or not current.is_dir():
                    raise
            else:
                created.append(current)
        return ignored(relative)
    finally:
        for path in reversed(created):
            path.rmdir()


def _git(root: Path, env: Mapping[str, str], *args: str) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        ["git", "-c", "core.fsmonitor=false", "-C", str(root), *args],
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=30,
        check=False,
    )


class Store:
    """A data root holding raw/<sha256>, assets/<digest>.json|jsonl|zip, a legacy cache and two
    pointers, plus scratch/ for the sorted runs of sorted_lines and the second reader's private folders.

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

        Params: max_total_bytes caps the bytes in raw, cache, assets, scratch and the pointers (None: no cap);
        readonly takes no lock and creates nothing.
        Side effects of a writer: creates root and its folders when missing, takes the lock, and deletes
        temporary files a crashed writer left in the folders, and everything in scratch/.
        Raises PreconditionError (data_root_not_absolute, data_root_unsafe, data_root_missing for a reader,
        file_unreadable, platform_unsupported, write_failed, git_check_failed), PolicyDeniedError
        (data_in_repository), and BlockedError (store_locked, retryable).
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
        guard_git_destination(self.root)
        # An existing subdirectory can be a different checkout from the root.
        # Inspect it before opening the lock or sweeping abandoned scratch files.
        for name in (*_FOLDERS, "state"):
            folder = self._entry(name, directory=True)
            try:
                (folder / ".git").lstat()
            except FileNotFoundError:
                continue
            except OSError as error:
                raise read_failure(folder, error) from error
            guard_git_destination(folder)
            if name == "scratch":
                raise ValidationError(
                    "scratch contains Git metadata",
                    code="store_path_unsafe",
                    next_action="Use a scratch directory dedicated to this store.",
                )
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

    def check_asset(self, digest: str) -> None:
        """Hash the stored JSON asset with this digest, a piece at a time, without loading it.

        Raises PreconditionError (object_missing, file_unreadable) and ValidationError (object_corrupt).
        """
        path = self._object("assets", _checked_digest(digest) + ".json")
        if file_sha256(path) != digest:
            raise _corrupt(path)

    def put_pack(self, lines: Iterable[bytes]) -> str:
        """Store lines, each ending in a newline, in assets/<digest>.jsonl and return the digest.

        Each line is the canonical JSON of one value; that is not checked here.
        Raises ValidationError (pack_invalid: no lines, an empty line or one with a line break),
        PolicyDeniedError (object_too_large past MAX_PACK_BYTES) and the write errors of the class.
        """
        return self._install(
            _pack_chunks(lines),
            "assets",
            suffix=".jsonl",
            max_bytes=MAX_PACK_BYTES,
            too_large="The cap of a pack is fixed: put fewer or shorter lines in one.",
        )[0]

    def get_pack(self, digest: str) -> list[Any]:
        """Return the values of the pack with this digest, after hashing all of it.

        Raises the errors of get_pack_bytes, and ValidationError (object_corrupt, also for an empty line, a
        missing last newline or a line that is not canonical; invalid_json, not_canonical).
        """
        data = self.get_pack_bytes(digest)
        return pack_values(self._object("assets", digest + ".jsonl"), data)

    def get_pack_bytes(self, digest: str) -> bytes:
        """Return the bytes of the pack with this digest, after hashing all of them; its lines are not parsed.

        Raises PreconditionError (object_missing), PolicyDeniedError (object_too_large: a file over
        MAX_PACK_BYTES, which is not read) and ValidationError (object_corrupt).
        """
        path = self._object("assets", _checked_digest(digest) + ".jsonl")
        if _size(path) > MAX_PACK_BYTES:
            raise PolicyDeniedError(
                f"file is too large to be a pack: {path}",
                code="object_too_large",
                next_action="Store the pack again to repair the object.",
            )
        return self._read_asset(digest, ".jsonl")

    def sorted_lines(self, items: Iterable[tuple[bytes, bytes]]) -> Iterator[tuple[bytes, bytes]]:
        """Yield the (key, line) items ordered by key, then line, as bytes. Equal items are all kept.

        Holds at most MAX_HELD items or MAX_HELD_BYTES; the rest goes to sorted runs in scratch/, which count
        against the byte cap and are removed when the iterator ends, is closed or fails.
        A run is hashed as it is merged, so a changed one raises only at its end: the caller must exhaust the
        iterator before it trusts anything that came from it.
        Raises, when iterated, ValidationError (object_corrupt for a changed run), PreconditionError
        (file_missing, file_unreadable) and the write errors of the class. Errors raised by items pass through.
        """
        self.require_writer()
        runs: list[tuple[Path, str, int]] = []
        held: list[tuple[bytes, bytes]] = []
        size = 0
        try:
            for item in items:
                held.append(item)
                size += len(item[0]) + len(item[1])
                if len(held) >= MAX_HELD or size >= MAX_HELD_BYTES:
                    held.sort()
                    runs.append(self._write_run(held))
                    held.clear()
                    size = 0
            held.sort()
            while len(runs) > MAX_MERGE:
                merged = runs[:MAX_MERGE]
                with self._merge_runs(merged, []) as ordered:
                    runs.append(self._write_run(ordered))
                for run in merged:
                    self._drop_run(run)
                del runs[:MAX_MERGE]
            with self._merge_runs(runs, held) as ordered:
                yield from ordered
        finally:
            for run in runs:
                self._drop_run(run)

    def put_asset_bytes(self, data: bytes | Iterable[bytes]) -> str:
        """Store data, bytes or its pieces, in assets/<digest>.zip and return the digest.

        Raises the write errors of the class. Errors raised by the pieces pass through.
        """
        if isinstance(data, bytes):
            return self._install([data], "assets", suffix=".zip", known=sha256_hex(data))[0]
        return self._install(data, "assets", suffix=".zip")[0]

    def get_asset_bytes(self, digest: str) -> bytes:
        """Return the bytes of the zip asset with this digest.

        Raises PreconditionError (object_missing) and ValidationError (object_corrupt).
        """
        return self._read_asset(digest, ".zip")

    def set_pointer(
        self,
        name: Literal["latest", "candidate", "stream_latest"],
        digest: str,
        validate: Callable[[Any], bool | None],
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

    def get_pointer(self, name: Literal["latest", "candidate", "stream_latest"]) -> str | None:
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

    def _write_run(self, items: Iterable[tuple[bytes, bytes]]) -> tuple[Path, str, int]:
        """Write sorted items to a new file in scratch/ and return (path, digest, size)."""
        suffix = f".{secrets.token_hex(16)}"  # equal runs must not share a file
        digest, size = self._install(_frames(items), "scratch", suffix=suffix)
        return self.root / "scratch" / (digest + suffix), digest, size

    @contextmanager
    def _merge_runs(
        self, runs: list[tuple[Path, str, int]], held: list[tuple[bytes, bytes]]
    ) -> Iterator[Iterator[tuple[bytes, bytes]]]:
        """Close every reader before dropping runs, even when another reader or the writer fails."""
        with ExitStack() as stack:
            streams = [stack.enter_context(closing(self._read_run(run))) for run in runs]
            yield heapq.merge(*streams, held)

    def _read_run(self, run: tuple[Path, str, int]) -> Generator[tuple[bytes, bytes], None, None]:
        path, digest, size = run
        self._object("scratch", path.name)
        hasher = hashlib.sha256()
        try:
            with open(path, "rb", 1 << 16, opener=_open_no_follow) as handle:
                read, unpack, update = handle.read, _FRAME.unpack, hasher.update
                while header := read(_FRAME.size):
                    # A changed length must not make read() allocate gigabytes before the hash is compared.
                    if len(header) < _FRAME.size or sum(lengths := unpack(header)) > size:
                        raise _corrupt(path)
                    key, line = read(lengths[0]), read(lengths[1])
                    update(header)
                    update(key)
                    update(line)
                    yield key, line
        except OSError as error:
            raise read_failure(path, error) from error
        if hasher.hexdigest() != digest:
            raise _corrupt(path)

    def _drop_run(self, run: tuple[Path, str, int]) -> None:
        path, _, size = run
        with _writing(path):
            path = self._entry("scratch", path.name)
            if path.exists():  # already gone when a failed merge round is cleaned up
                path.unlink()
                self._used -= size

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
        """Create missing folders, delete leftover temporary files and all of scratch/, and return the bytes held."""
        total = sum(_size(self._pointer(name)) for name in ("latest", "candidate", "stream_latest"))
        for name in _FOLDERS:
            folder = self._folder(name)
            if name == "scratch":  # a killed run leaves the second reader's folder here
                for entry in folder.iterdir():
                    if entry.is_dir() and not entry.is_symlink():
                        _remove_tree(entry)
            for parent, _, files in folder.walk(on_error=_raise):
                for file in files:
                    if name == "scratch" or _TEMPORARY.fullmatch(file):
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
        too_large: str = "Use a smaller source, or one that no longer grows, or raise the byte cap in the "
        "committed config.",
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
                            next_action=too_large,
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
        if name not in ("latest", "candidate", "stream_latest"):
            raise ValidationError(
                f"unknown pointer {name!r}",
                code="invalid_pointer",
                next_action="Use latest, candidate or stream_latest.",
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


def pack_values(path: Path, data: bytes, *, canonical: bool = True) -> list[Any]:
    """Return the values of the lines of a pack's bytes. path is named in errors. canonical False is for bytes
    that have passed this check before. Raises the errors of Store.get_pack on the lines. No side effects.
    """
    lines = data.split(b"\n")
    if lines.pop() or not lines or not all(lines):
        raise _corrupt(path)
    values = [loads_strict(line) for line in lines]
    # One encode of a list equals its joined lines only when every line is canonical. A thousand lines at a time:
    # one encode of the whole pack grew the resident size with every pack read. All are encoded before the verdict.
    if canonical:
        same = [
            canonical_json_bytes(values[at : at + 1000]) == b"[" + b",".join(lines[at : at + 1000]) + b"]"
            for at in range(0, len(values), 1000)
        ]
        if not all(same):
            raise _corrupt(path)
    return values


def _pack_chunks(lines: Iterable[bytes]) -> Iterator[bytes]:
    lines = iter(lines)
    empty = True
    while batch := list(islice(lines, _BATCH)):
        chunk = b"\n".join(batch) + b"\n"
        if not all(batch) or chunk.count(b"\n") != len(batch) or b"\r" in chunk:
            raise _pack_invalid("a pack line is empty or holds a line break")
        empty = False
        yield chunk
    if empty:
        raise _pack_invalid("a pack has no lines")


def _frames(items: Iterable[tuple[bytes, bytes]]) -> Iterator[bytes]:
    items, frame = iter(items), _FRAME.pack
    while batch := list(islice(items, _BATCH)):
        yield b"".join([part for key, line in batch for part in (frame(len(key), len(line)), key, line)])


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


def _remove_tree(root: Path) -> None:
    """Delete root, also after a program took away permissions, or put a link in its place."""
    if root.is_symlink():
        root.unlink()
        return
    with suppress(OSError):
        root.chmod(0o700)
    for parent, folders, _ in os.walk(root):
        for name in folders:
            path = os.path.join(parent, name)
            if not os.path.islink(path):
                with suppress(OSError):
                    os.chmod(path, 0o700)
    shutil.rmtree(root, ignore_errors=True)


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


def _pack_invalid(message: str) -> ValidationError:
    return ValidationError(
        message,
        code="pack_invalid",
        next_action="Pass one or more lines of canonical JSON without line breaks.",
    )


def _unsupported(message: str) -> PreconditionError:
    return PreconditionError(
        message,
        code="platform_unsupported",
        next_action="Open the store on a POSIX platform with a local disk, or open it readonly.",
    )
