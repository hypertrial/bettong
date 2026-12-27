"""Authenticate the frozen native reader inventory before any execution."""

import hashlib
import os
import re
import stat
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from bettong.canonical import canonical_json_bytes, loads_strict
from bettong.native import _pinned, require
from bettong.second import path_problem, program_sha256


def _sha(value: object) -> bool:
    return type(value) is str and re.fullmatch(r"[0-9a-f]{64}", value) is not None


def _absolute_file(path: str, expected: str, *, executable: bool = False) -> None:
    require("\0" not in path and not path.startswith("-"), "native_binding_invalid")
    target = Path(path)
    require(
        target.is_absolute() and str(target) == path and target.resolve() == target, "native_binding_invalid"
    )
    before = target.lstat()
    require(
        stat.S_ISREG(before.st_mode) and (not executable or os.access(target, os.X_OK)),
        "native_binding_invalid",
    )
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(target, flags)
    with os.fdopen(fd, "rb") as source:
        opened = os.fstat(source.fileno())
        require(
            stat.S_ISREG(opened.st_mode) and (opened.st_dev, opened.st_ino) == (before.st_dev, before.st_ino),
            "native_binding_invalid",
        )
        digest = hashlib.file_digest(source, "sha256").hexdigest()
        after = os.fstat(source.fileno())
        require(
            (opened.st_dev, opened.st_ino, opened.st_size, opened.st_mtime_ns, opened.st_ctime_ns)
            == (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns)
            and digest == expected,
            "native_binding_invalid",
        )
    end = target.lstat()
    require((end.st_dev, end.st_ino) == (opened.st_dev, opened.st_ino), "native_binding_invalid")


def _reader(folder: Path, item: Any) -> str:
    require(
        type(item) is dict and item.keys() == {"command", "executable", "files", "dependencies"},
        "native_binding_invalid",
    )
    command, files, dependencies = item["command"], item["files"], item["dependencies"]
    require(
        type(command) is list and len(command) == 2 and all(type(x) is str for x in command),
        "native_binding_invalid",
    )
    require(not path_problem(command[1], set()) and not command[1].startswith("-"), "native_binding_invalid")
    require(_sha(item["executable"]), "native_binding_invalid")
    _absolute_file(command[0], item["executable"], executable=True)
    require(type(files) is list and bool(files), "native_binding_invalid")
    seen: set[str] = set()
    for entry in files:
        require(
            type(entry) is dict
            and entry.keys() == {"path", "sha256"}
            and type(entry["path"]) is str
            and _sha(entry["sha256"]),
            "native_binding_invalid",
        )
        require(
            not path_problem(entry["path"], seen) and not entry["path"].startswith("-"),
            "native_binding_invalid",
        )
    program_sha256(folder, files)
    scripts = [entry["sha256"] for entry in files if entry["path"] == command[1]]
    require(len(scripts) == 1, "native_binding_invalid")
    require(type(dependencies) is list and bool(dependencies), "native_binding_invalid")
    dependencies_seen: set[str] = set()
    for entry in dependencies:
        require(
            type(entry) is dict
            and entry.keys() == {"path", "sha256"}
            and type(entry["path"]) is str
            and _sha(entry["sha256"]),
            "native_binding_invalid",
        )
        require(entry["path"] not in dependencies_seen, "native_binding_invalid")
        dependencies_seen.add(entry["path"])
        _absolute_file(entry["path"], entry["sha256"])
    return str(scripts[0])


def validate(contract: Mapping[str, Any], folder: Path) -> None:
    """Validate configuration, both independent reader inventories and proof pin."""
    try:
        pin = contract["extensions"]["x_native"]
        require(_sha(pin["configuration"]) and _sha(pin["proof"]), "native_binding_invalid")
        spec = loads_strict(_pinned(folder, "native.json", pin["configuration"]))
        proof_bytes = _pinned(folder, "proof.json", pin["proof"])
        proof = loads_strict(proof_bytes)
        require(type(proof) is dict and canonical_json_bytes(proof) == proof_bytes, "native_binding_invalid")
        require(
            type(spec) is dict
            and spec.keys() == {"schema", "primary", "second"}
            and spec["schema"] == "bettong.hourly-readers/1",
            "native_binding_invalid",
        )
        primary_hash = _reader(folder, spec["primary"])
        second_hash = _reader(folder, spec["second"])
        frozen = contract["second_reader"]
        require(
            primary_hash != second_hash
            and spec["second"]["command"] == frozen["command"]
            and spec["second"]["files"] == frozen["files"],
            "native_binding_invalid",
        )
    except Exception:
        require(False, "native_binding_invalid")
