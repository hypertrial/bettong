"""Authenticate the frozen native reader inventory before any execution."""

from __future__ import annotations

import concurrent.futures
import hashlib
import json
import math
import os
import re
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from bettong.canonical import canonical_json_bytes, digest_of, loads_strict
from bettong.errors import ValidationError
from bettong.native import _pinned, require
from bettong.second import path_problem, program_sha256
from bettong.store import Store
from bettong.stream import Part, ReaderOutput, _digest, _private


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


def _reader(folder: Path, item: Any, checked: dict[str, str]) -> str:
    def check(path: str, digest: str, *, executable: bool = False) -> None:
        if path in checked:
            require(checked[path] == digest, "native_binding_invalid")
            if executable:
                require(os.access(path, os.X_OK), "native_binding_invalid")
        else:
            _absolute_file(path, digest, executable=executable)
            checked[path] = digest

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
    check(command[0], item["executable"], executable=True)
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
        check(entry["path"], entry["sha256"])
    return str(scripts[0])


def validate(contract: Mapping[str, Any], folder: Path) -> dict[str, Any]:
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
        checked: dict[str, str] = {}
        primary_hash = _reader(folder, spec["primary"], checked)
        second_hash = _reader(folder, spec["second"], checked)
        frozen = contract["second_reader"]
        require(
            primary_hash != second_hash
            and spec["second"]["command"] == frozen["command"]
            and spec["second"]["files"] == frozen["files"],
            "native_binding_invalid",
        )
        return spec
    except Exception:
        try:
            require(False, "native_binding_invalid")
        except ValidationError as error:
            raise error from None
        raise AssertionError("unreachable") from None


# Apply both hard and soft limits before loading site packages or lab code.
# Only the four named files can be written. Unlinking an open file, then
# creating another one under its name, must not multiply the reservation.
_BOOTSTRAP = """import resource, runpy, sys
limit = int(sys.argv[1])
resource.setrlimit(resource.RLIMIT_FSIZE, (limit, limit))
del sys.argv[:2]
import site
site.main()
runpy.run_path(sys.argv[0], run_name="__main__")
"""
_OUTPUTS = ("daily.parquet", "hourly.parquet", "frame.parquet", "receipt.json")


def file_limit(source: Path) -> int:
    """Bound a single output of the hourly reader, including its encoded frame."""
    raw = sum((source / name).lstat().st_size for name in _OUTPUTS[:2])
    limit = max(8 << 20, 4 * raw)
    require(0 < limit < 200_000_000_000 // len(_OUTPUTS), "native_binding_invalid")
    return limit


def _profile(output: Path, reader: Mapping[str, Any], names: tuple[str, ...]) -> str:
    writable = " ".join("(literal " + json.dumps(str(output / name)) + ")" for name in names)
    # Python lists package directories when resolving imports. Permit directory
    # enumeration within this environment and reads of listed regular files only.
    runtime = Path(reader["command"][0])
    files = [str(runtime), *(item["path"] for item in reader["dependencies"])]
    allowed = " ".join("(literal " + json.dumps(name) + ")" for name in files)
    return (
        "(version 1)(allow default)(deny network*)(deny process-fork)"
        '(deny file-read-data)(allow file-read-data (literal "/") (subpath "/System") (subpath "/usr/lib") '
        '(subpath "/opt/homebrew/Cellar") (literal "/dev/null") (literal "/dev/urandom") '
        '(literal "/private/etc/localtime") (subpath ' + json.dumps(str(output.parent)) + ") "
        "(require-all (vnode-type DIRECTORY) (subpath "
        + json.dumps(str(runtime.parent.parent))
        + ")) "
        + allowed
        + ")"
        "(deny file-write*)(allow file-write-create file-write-data file-write-mode "
        + writable
        + ')(allow file-write-data (literal "/dev/null"))'
    )


def execute(
    contract: Mapping[str, Any],
    folder: Path,
    source: Path,
    output: Path,
    *,
    role: str,
    part: Part,
    deadline: float,
) -> ReaderOutput:
    """Run a pinned reader in a private macOS sandbox; return authenticated outputs."""
    try:
        require(sys.platform == "darwin" and role in ("primary", "second"), "native_binding_invalid")
        require(type(deadline) in (int, float) and math.isfinite(deadline), "native_binding_invalid")
        remaining = deadline - time.monotonic()
        require(0 < remaining <= 3600, "native_binding_invalid")
        _private(source)
        _private(output)
        job_dir = source.parent
        _private(job_dir)
        require(
            source.name == "input"
            and output.name == "output"
            and output.parent == job_dir
            and source != output
            and {p.name for p in job_dir.iterdir()} == {"input", "output"}
            and {p.name for p in source.iterdir()} == {"daily.parquet", "hourly.parquet"}
            and not any(output.iterdir()),
            "native_binding_invalid",
        )
        fields = part.fields()
        sources = fields["sources"]
        for name in ("daily", "hourly"):
            require(
                _digest(source / (name + ".parquet"), (1 << 63) - 1) == sources[name],
                "native_binding_invalid",
            )
        job = {
            "schema": "bettong.hourly-job/1",
            "role": role,
            "part": fields,
            "input": "input",
            "output": "output",
        }
        _launch(contract, folder, job_dir, job, _OUTPUTS, file_limit(source), deadline)
        for name in ("daily", "hourly"):
            require(
                _digest(source / (name + ".parquet"), (1 << 63) - 1) == sources[name],
                "native_binding_invalid",
            )
        receipt_path = output / "receipt.json"
        receipt_bytes = _pinned(
            output,
            "receipt.json",
            digest_of({"schema": "bettong.hourly-output/1", "job": digest_of(job), "sources": sources}),
        )
        receipt = loads_strict(receipt_bytes)
        require(
            receipt == {"schema": "bettong.hourly-output/1", "job": digest_of(job), "sources": sources}
            and canonical_json_bytes(receipt) == receipt_bytes,
            "native_binding_invalid",
        )
        receipt_path.rename(job_dir / "receipt.json")
        result = ReaderOutput(output, sources)
        inventory = result.inventory(part)
        if role == "primary":
            require(
                all(inventory[name] == sources[name] for name in ("daily", "hourly")),
                "native_binding_invalid",
            )
        require(time.monotonic() <= deadline, "native_binding_invalid")
        return result
    except Exception:
        try:
            require(False, "native_binding_invalid")
        except ValidationError as error:
            raise error from None
        raise AssertionError("unreachable") from None


_wave_local = threading.local()


class _Wave:
    """Coordinate process groups so cancellation cannot race a new launch."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.cancelled = False
        self.processes: set[subprocess.Popen[Any]] = set()

    def start(self, launch: Callable[[], subprocess.Popen[Any]]) -> subprocess.Popen[Any]:
        with self.lock:
            require(not self.cancelled, "native_binding_invalid")
            process = launch()
            self.processes.add(process)
            return process

    def finished(self, process: subprocess.Popen[Any]) -> None:
        with self.lock:
            self.processes.discard(process)

    def cancel(self) -> None:
        with self.lock:
            self.cancelled = True
            for process in self.processes:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass


def execute_wave(
    contract: Mapping[str, Any],
    folder: Path,
    jobs: tuple[tuple[Path, Path, Part], ...],
    *,
    role: str,
    deadline: float,
) -> list[ReaderOutput]:
    """Execute up to six independently confined readers with all-or-nothing results.

    Callers must reserve the aggregate storage before launching the wave.
    """
    require(type(jobs) is tuple and 1 <= len(jobs) <= 6, "native_binding_invalid")
    require(role in ("primary", "second"), "native_binding_invalid")
    require(type(deadline) in (int, float) and math.isfinite(deadline), "native_binding_invalid")
    require(0 < deadline - time.monotonic() <= 3600, "native_binding_invalid")
    previous_part = previous_key = ""
    directories: set[Path] = set()
    for job in jobs:
        require(type(job) is tuple and len(job) == 3, "native_binding_invalid")
        source, output, part = job
        require(
            isinstance(source, Path) and isinstance(output, Path) and isinstance(part, Part),
            "native_binding_invalid",
        )
        part.fields()
        require(part.part > previous_part and part.first > previous_key, "native_binding_invalid")
        require(
            source.parent == output.parent and source.parent.resolve() not in directories,
            "native_binding_invalid",
        )
        directories.add(source.parent.resolve())
        previous_part, previous_key = part.part, part.last

    wave = _Wave()

    def run(job: tuple[Path, Path, Part]) -> ReaderOutput:
        try:
            source, output, part = job
            _wave_local.current = wave
            return execute(contract, folder, source, output, role=role, part=part, deadline=deadline)
        except BaseException:
            wave.cancel()
            raise

    executor = concurrent.futures.ThreadPoolExecutor(max_workers=len(jobs))
    try:
        futures = [executor.submit(run, job) for job in jobs]
        results = [future.result(timeout=max(0, deadline - time.monotonic())) for future in futures]
        require(time.monotonic() <= deadline, "native_binding_invalid")
        return results
    except concurrent.futures.TimeoutError:
        wave.cancel()
        require(False, "native_binding_invalid")
        raise AssertionError("unreachable") from None
    except BaseException:
        wave.cancel()
        raise
    finally:
        executor.shutdown(wait=True, cancel_futures=True)


def _launch(
    contract: Mapping[str, Any],
    folder: Path,
    job_dir: Path,
    job: dict[str, Any],
    names: tuple[str, ...],
    limit: int,
    deadline: float,
) -> None:
    wave: _Wave | None = getattr(_wave_local, "current", None)
    role = job["role"]
    require(sys.platform == "darwin" and role in ("primary", "second"), "native_binding_invalid")
    output = job_dir / "output"
    _private(job_dir)
    _private(output)
    require(not any(output.iterdir()), "native_binding_invalid")
    spec = validate(contract, folder)
    reader = spec[role]
    program = job_dir / "program"
    program.mkdir(mode=0o700)
    for entry in reader["files"]:
        target = program / entry["path"]
        target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        content = _pinned(folder, entry["path"], entry["sha256"])
        with target.open("xb") as file:
            file.write(content)
        target.chmod(0o400)
    program_sha256(program, reader["files"])
    data = canonical_json_bytes(job)
    require(len(data) <= 65536, "native_binding_invalid")
    job_file = job_dir / "job.json"
    with job_file.open("xb") as stream:
        stream.write(data)
    job_file.chmod(0o400)
    policy = job_dir / "sandbox.sb"
    profile = _profile(output, reader, names)
    with policy.open("xb") as profile_file:
        profile_file.write(profile.encode("utf-8"))
    policy.chmod(0o400)
    remaining = deadline - time.monotonic()
    require(0 < remaining <= 3600, "native_binding_invalid")

    def start() -> subprocess.Popen[Any]:
        require(time.monotonic() < deadline, "native_binding_invalid")
        return subprocess.Popen(
            [
                "/usr/bin/sandbox-exec",
                "-f",
                str(policy),
                reader["command"][0],
                "-I",
                "-B",
                "-S",
                "-c",
                _BOOTSTRAP,
                str(limit),
                str(program / reader["command"][1]),
                str(job_file),
            ],
            cwd=job_dir,
            env={"LANG": "C", "LC_ALL": "C"},
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )

    process = wave.start(start) if wave is not None else start()
    try:
        remaining = deadline - time.monotonic()
        require(remaining > 0, "native_binding_invalid")
        code = process.wait(timeout=remaining)
    except BaseException:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        process.wait()
        raise
    finally:
        if wave is not None:
            wave.finished(process)
    require(code == 0 and time.monotonic() <= deadline, "native_binding_invalid")
    require(validate(contract, folder) == spec, "native_binding_invalid")
    program_sha256(program, reader["files"])
    require(job_file.read_bytes() == data, "native_binding_invalid")
    require({p.name for p in output.iterdir()} == set(names), "native_binding_invalid")
    require(all((output / name).lstat().st_size <= limit for name in names), "native_binding_invalid")


def launch_bytes(
    contract: Mapping[str, Any], folder: Path, role: str, output_dir: Path, names: tuple[str, ...]
) -> int:
    """Account for the complete staged script set, sandbox profile and job before copying."""
    pin = contract["extensions"]["x_native"]["configuration"]
    reader = loads_strict(_pinned(folder, "native.json", pin))[role]
    size = sum(len(_pinned(folder, item["path"], item["sha256"])) for item in reader["files"])
    return size + len(_profile(output_dir, reader, names).encode("utf-8")) + 65536


def example_rows(
    contract: Mapping[str, Any], folder: Path, store: Store, digests: list[str], role: str, deadline: float
) -> dict[str, list[tuple[str, str, list[str]]]]:
    """Read the independent worked example using the same pinned, confined program as the population."""
    require(bool(digests) and sorted(set(digests)) == digests and all(map(_sha, digests)))
    limit = 8 << 20
    rows: dict[str, list[tuple[str, str, list[str]]]] = {sha: [] for sha in digests}
    with tempfile.TemporaryDirectory(dir=store.root / "scratch") as temp:
        root = Path(temp)
        source, output = root / "input", root / "output"
        source.mkdir(mode=0o700)
        output.mkdir(mode=0o700)
        names = ("rows.jsonl",)
        raw = sum(store.raw_path(sha).lstat().st_size for sha in digests)
        require(raw <= limit)
        store._reserve(raw + limit + launch_bytes(contract, folder, role, output, names))
        for sha in digests:
            raw_path = store.raw_path(sha)
            require(_digest(raw_path, limit) == sha)
            content = _pinned(raw_path.parent, raw_path.name, sha)
            with (source / (sha + ".csv")).open("xb") as dst:
                dst.write(content)
        job = {
            "schema": "bettong.hourly-example/1",
            "role": role,
            "input": "input",
            "output": "output",
            "sources": digests,
        }
        _launch(contract, folder, root, job, names, limit, deadline)
        path = output / names[0]
        data = _pinned(output, names[0], _digest(path, limit))
        require(data.endswith(b"\n"))
        for line in data[:-1].split(b"\n"):
            row = loads_strict(line)
            require(type(row) is list and len(row) == 4 and canonical_json_bytes(row) == line)
            sha, unit, table, texts = row
            require(
                type(sha) is str
                and sha in rows
                and type(unit) is str
                and unit
                and table in ("daily", "hourly")
                and type(texts) is list
                and len(texts) == (2 if table == "daily" else 3)
                and all(type(x) is str for x in texts)
            )
            rows[sha].append((unit, table, texts))
        for sha in digests:
            require(
                _digest(source / (sha + ".csv"), limit) == sha and _digest(store.raw_path(sha), limit) == sha
            )
        require(time.monotonic() < deadline)
    return rows
