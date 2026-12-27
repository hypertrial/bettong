"""Small, bounded independent reader comparison for synthetic development."""

from __future__ import annotations

import hashlib
import json
import os
import signal
import subprocess
from pathlib import Path
from typing import Any

import pyarrow as pa
import pyarrow.parquet as pq

from bettong.canonical import canonical_json_bytes
from bettong.trees import root

_LIMIT = 16_000_000
_MAX_ROWS = 100_000


def _pin(path: Path) -> dict[str, Any]:
    path = path.resolve(strict=True)
    if not path.is_file():
        raise ValueError("pin is not a file")
    h = hashlib.sha256()
    size = 0
    with path.open("rb") as f:
        while chunk := f.read(1024 * 1024):
            size += len(chunk)
            h.update(chunk)
    return {"path": str(path), "size": size, "sha256": h.hexdigest()}


def pin_program(interpreter: Path, script: Path) -> dict[str, Any]:
    """Pin executable, script, arguments and declared pyarrow/duckdb files."""
    interpreter = interpreter.absolute()
    script = script.resolve(strict=True)
    query = """import importlib.metadata as m,json
from pathlib import Path
paths=[]
for name in ('pyarrow','duckdb'):
 d=m.distribution(name)
 for item in d.files or ():
  p=Path(d.locate_file(item)).resolve()
  if p.is_file() and '__pycache__' not in p.parts and p.suffix != '.pyc': paths.append(str(p))
print(json.dumps(sorted(set(paths))))
"""
    result = subprocess.run(
        [str(interpreter), "-I", "-c", query], check=True, capture_output=True, timeout=60
    )
    paths = json.loads(result.stdout)
    if not paths:
        raise ValueError("missing declared dependencies")
    pins = [_pin(interpreter), _pin(script)] + [_pin(Path(p)) for p in paths]
    return {"argv": [str(interpreter), "-I", "-B", str(script)], "files": pins}


def _source_hashes(source: Path) -> dict[str, str]:
    result = {}
    for p in sorted(source.iterdir()):
        if p.is_symlink() or not p.is_file() or p.stat().st_size > _LIMIT:
            raise ValueError("invalid source file")
        result[p.name] = _pin(p)["sha256"]
    if not result:
        raise ValueError("empty source directory")
    return result


def read_columns(folder: Path, keys: dict[str, list[str]]) -> dict[str, Any]:
    """Reconstruct and validate one stored set of small milestone columns."""
    if (
        folder.is_symlink()
        or not folder.is_dir()
        or {p.name for p in folder.iterdir()} != {"frame.parquet", "rows.parquet"}
    ):
        raise ValueError("invalid column directory")
    frame_path, rows_path = folder / "frame.parquet", folder / "rows.parquet"
    tables = []
    for path, names in (
        (frame_path, ["claim", "unit"]),
        (rows_path, ["unit", "table", "source_sha256", "ref", "values"]),
    ):
        if path.is_symlink() or not path.is_file() or path.stat().st_size > _LIMIT:
            raise ValueError("invalid column file")
        pf = pq.ParquetFile(path)
        if pf.metadata.num_rows > _MAX_ROWS or pf.schema_arrow != pa.schema(
            [(name, pa.string()) for name in names]
        ):
            raise ValueError("invalid column schema or count")
        if sum(pf.metadata.row_group(i).total_byte_size for i in range(pf.metadata.num_row_groups)) > _LIMIT:
            raise ValueError("decoded columns exceed limit")
        tables.append([row for batch in pf.iter_batches(batch_size=1024) for row in batch.to_pylist()])
    frame = [[r["claim"], r["unit"]] for r in tables[0]]
    if any(not all(isinstance(x, str) and x for x in r) for r in frame):
        raise ValueError("invalid frame")
    if frame != sorted(frame) or len({tuple(r) for r in frame}) != len(frame):
        raise ValueError("unordered or duplicate frame")
    rows = []
    keys_order = []
    identities = []
    for r in tables[1]:
        if any(not isinstance(v, str) for v in r.values()):
            raise ValueError("invalid row")
        values = json.loads(r["values"])
        table = r["table"]
        if (
            table not in keys
            or not isinstance(values, dict)
            or not all(isinstance(k, str) and isinstance(v, str) for k, v in values.items())
            or any(k not in values for k in keys[table])
        ):
            raise ValueError("invalid row values")
        if canonical_json_bytes(values).decode() != r["values"]:
            raise ValueError("noncanonical values")
        digest = r["source_sha256"]
        if len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest) or not r["ref"]:
            raise ValueError("invalid source identity")
        key = (r["unit"], table, tuple(values[k] for k in keys[table]), r["ref"])
        keys_order.append(key)
        identities.append((r["unit"], table, digest, r["ref"]))
        rows.append([r["unit"], table, digest, r["ref"], values])
    if keys_order != sorted(keys_order) or len(set(identities)) != len(identities):
        raise ValueError("unordered or duplicate rows")
    return {
        "frame": frame,
        "rows": rows,
        "frame_root": root("synthetic-frame/1", (canonical_json_bytes(r) for r in frame), units=True),
        "row_root": root("synthetic-rows/1", (canonical_json_bytes(r) for r in rows)),
    }


def agree(
    source: Path, staging: Path, programs: list[dict[str, Any]], *, timeout: int, keys: dict[str, list[str]]
) -> dict[str, Any]:
    """Run two pinned readers and require complete agreement before returning."""
    if len(programs) != 2 or timeout <= 0:
        raise ValueError("two readers and a positive timeout are required")
    if source.is_symlink():
        raise ValueError("source directory is a symlink")
    source = source.resolve(strict=True)
    before = _source_hashes(source)
    if (
        len(programs) == 2
        and _pin(Path(programs[0]["argv"][-1]))["sha256"] == _pin(Path(programs[1]["argv"][-1]))["sha256"]
    ):
        raise ValueError("reader scripts must differ")
    staging.mkdir(mode=0o700, parents=False, exist_ok=False)
    found = []
    for i, program in enumerate(programs):
        if (
            set(program) != {"argv", "files"}
            or len(program["argv"]) != 4
            or program["argv"][1:3] != ["-I", "-B"]
        ):
            raise ValueError("invalid program pin")
        argv, files = program["argv"], program["files"]
        if Path(argv[3]).is_symlink() or pin_program(Path(argv[0]), Path(argv[3])) != program:
            raise ValueError("declared dependency pins differ")
        if not files or any(_pin(Path(pin["path"])) != pin for pin in files):
            raise ValueError("program pin mismatch")
        pinned = {pin["path"] for pin in files}
        if any(
            str(Path(arg).resolve(strict=True)) not in pinned or not Path(arg).is_absolute()
            for arg in (argv[0], argv[3])
        ):
            raise ValueError("executable or script is not pinned")
        target = staging / f"reader-{i}"
        target.mkdir(mode=0o700)
        env = {
            "PATH": "/usr/bin:/bin",
            "HOME": str(staging.resolve()),
            "LANG": "C.UTF-8",
            "PYTHONNOUSERSITE": "1",
        }
        process = subprocess.Popen(
            [*argv, str(source), str(target.resolve())],
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        try:
            code = process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            os.killpg(process.pid, signal.SIGKILL)
            process.wait()
            raise ValueError("reader timed out") from None
        if code or set(p.name for p in target.iterdir()) != {"frame.parquet", "rows.parquet"}:
            raise ValueError("reader failed or produced unexpected files")
        if any(_pin(Path(pin["path"])) != pin for pin in files):
            raise ValueError("program changed during execution")
        found.append(read_columns(target, keys))
    if _source_hashes(source) != before or canonical_json_bytes(found[0]) != canonical_json_bytes(found[1]):
        raise ValueError("readers or source disagree")
    if any(row[2] not in before.values() for row in found[0]["rows"]):
        raise ValueError("row source hash differs")
    return found[0]
