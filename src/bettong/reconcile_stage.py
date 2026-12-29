"""Stage explicitly declared revision inputs without executing the program."""

import os
import re
import stat
from contextlib import ExitStack
from pathlib import Path
from typing import Any

from bettong import reconcile, reconcile_revision
from bettong.canonical import canonical_json_bytes, digest_of, loads_strict, sha256_hex
from bettong.errors import BlockedError
from bettong.store import guard_git_destination

_NAME = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,119}\Z")
_FILE_LIMIT = 2 << 20
_TOTAL_LIMIT = 16 << 20


def _name(value: Any) -> bool:
    return type(value) is str and bool(_NAME.fullmatch(value))


def _read_at(directory: int, name: str, limit: int) -> bytes:
    fd = os.open(name, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=directory)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > limit:
            raise reconcile._invalid()
        chunks = []
        remaining = limit + 1
        while remaining:
            part = os.read(fd, min(remaining, 65536))
            if not part:
                break
            chunks.append(part)
            remaining -= len(part)
        raw = b"".join(chunks)
        after = os.fstat(fd)
        current = os.stat(name, dir_fd=directory, follow_symlinks=False)
        if (
            len(raw) != info.st_size
            or info.st_ctime_ns != after.st_ctime_ns
            or info.st_mtime_ns != after.st_mtime_ns
            or not os.path.samestat(info, after)
            or not os.path.samestat(after, current)
        ):
            raise reconcile._mismatch()
        return raw
    finally:
        os.close(fd)


def _write_at(directory: int, name: str, data: bytes) -> None:
    fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=directory)
    try:
        view = memoryview(data)
        while view:
            n = os.write(fd, view)
            if not n:
                raise OSError("short write")
            view = view[n:]
        os.fsync(fd)
    finally:
        os.close(fd)
    if _read_at(directory, name, len(data)) != data:
        raise reconcile._mismatch()


def stage(target: str, sources: str) -> dict[str, Any]:
    """Create a private direct child and an externally retainable pre-run pin."""
    if not _name(target) or not _name(sources) or target.casefold() == sources.casefold():
        raise reconcile._invalid()
    root = Path.cwd()
    destination = root / target
    # The staging area must be outside any checkout, including ignored directories.
    if any((parent / ".git").exists() or (parent / ".git").is_symlink() for parent in (root, *root.parents)):
        raise reconcile._invalid()
    guard_git_destination(destination)
    root_fd = source_fd = target_fd = None
    try:
        root_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        source_fd = os.open(sources, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=root_fd)
        source_info = os.fstat(source_fd)
        descriptor = _read_at(root_fd, "reconcile.json", 65536)
        spec = loads_strict(descriptor)
        if not isinstance(spec, dict) or not isinstance(spec.get("editions"), list):
            raise reconcile._invalid()
        editions = spec["editions"]
        if not 1 <= len(editions) <= 8 or any(
            not isinstance(e, dict) or set(e) != {"source", "proposed", "repaired"} for e in editions
        ):
            raise reconcile._invalid()
        names = [
            spec.get("original"),
            spec.get("restored"),
            *[e[k] for e in editions for k in ("source", "proposed", "repaired")],
        ]
        if (
            any(not _name(n) for n in names)
            or len({n.casefold() for n in names}) != len(names)
            or "reconcile.json" in {n.casefold() for n in names}
        ):
            raise reconcile._invalid()
        original = _read_at(root_fd, spec["original"], _FILE_LIMIT)
        if sha256_hex(original) != spec.get("original_sha256"):
            raise reconcile._mismatch()
        inputs = {e["source"]: _read_at(source_fd, e["source"], _FILE_LIMIT) for e in editions}
        if 2 * len(original) + sum(map(len, inputs.values())) > _TOTAL_LIMIT:
            raise BlockedError("Input limit reached.", code="budget_exceeded")
        os.mkdir(target, 0o700, dir_fd=root_fd)
        target_fd = os.open(target, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=root_fd)
        info = os.fstat(target_fd)
        if info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise reconcile._invalid()
        for name, content in [
            ("reconcile.json", descriptor),
            (spec["original"], original),
            (spec["restored"], original),
            *inputs.items(),
        ]:
            _write_at(target_fd, name, content)
        before_document = reconcile_revision.run(
            "before",
            plan=None,
            evidence=None,
            details=False,
            checkpoint_only=False,
            resume=None,
            retry=None,
            directory=None,
            case=(destination, spec),
        )

        def check_unchanged() -> None:
            if (
                _read_at(root_fd, "reconcile.json", 65536) != descriptor
                or _read_at(root_fd, spec["original"], _FILE_LIMIT) != original
                or any(_read_at(source_fd, name, _FILE_LIMIT) != data for name, data in inputs.items())
                or not os.path.samestat(source_info, os.stat(sources, dir_fd=root_fd, follow_symlinks=False))
                or not os.path.samestat(info, os.stat(target, dir_fd=root_fd, follow_symlinks=False))
                or _read_at(target_fd, "reconcile.json", 65536) != descriptor
                or _read_at(target_fd, spec["original"], _FILE_LIMIT) != original
                or _read_at(target_fd, spec["restored"], _FILE_LIMIT) != original
                or any(_read_at(target_fd, name, _FILE_LIMIT) != data for name, data in inputs.items())
            ):
                raise reconcile._mismatch()

        check_unchanged()
        pin = digest_of(before_document)
        # Create each component exclusively relative to a held directory.
        # A partial asset is never valid because the reader checks its digest.
        raw = canonical_json_bytes(before_document)
        if len(raw) > reconcile._MAX_ASSET or before_document["sources"] != {
            name: sha256_hex(data) for name, data in inputs.items()
        }:
            raise reconcile._mismatch()
        with ExitStack() as stack:
            parent = target_fd
            directories = []
            for part in (".bettong-" + pin, pin, "assets"):
                os.mkdir(part, 0o700, dir_fd=parent)
                child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
                stack.callback(os.close, child)
                child_info = os.fstat(child)
                if child_info.st_uid != os.getuid() or child_info.st_mode & 0o077:
                    raise reconcile._invalid()
                directories.append((parent, part, child_info))
                parent = child
            check_unchanged()
            if any(
                not os.path.samestat(saved, os.stat(name, dir_fd=fd, follow_symlinks=False))
                for fd, name, saved in directories
            ):
                raise reconcile._mismatch()
            _write_at(parent, pin + ".json", raw)
            check_unchanged()
            if reconcile._asset(destination / (".bettong-" + pin) / pin, pin) != before_document:
                raise reconcile._mismatch()
        return {
            "schema": "bettong.before-revision/1",
            "before": pin,
            "freeze": {"sha256": pin, "path": f"{target}/.bettong-{pin}/{pin}/assets/{pin}.json"},
            "directory": target,
            "next_action": "Retain the before pin externally. Run the authorized change only in the staged directory. Restore the working copy, add before and any repair to reconcile.json, then plan and verify.",
        }
    except (OSError, ValueError, KeyError, TypeError):
        raise reconcile._invalid() from None
    finally:
        if target_fd is not None:
            os.close(target_fd)
        if source_fd is not None:
            os.close(source_fd)
        if root_fd is not None:
            os.close(root_fd)
