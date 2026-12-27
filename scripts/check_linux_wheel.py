"""Check a Linux wheel repair without executing wheel contents.

Run on Linux with readelf and the same auditwheel used for repair. This is one
release gate; it does not replace execution on the advertised baseline.
"""

from __future__ import annotations

import argparse
import base64
import csv
import hashlib
import io
import json
import os
import re
import stat
import subprocess
import tempfile
import zipfile
from email.parser import BytesParser
from pathlib import Path, PurePosixPath

BASELINE = "manylinux_2_34_x86_64"
BINARIES = ("bettong/bin/bettong-engine", "bettong/bin/bettong-check")
SYSTEM_LIBRARIES = frozenset(
    {
        "libc.so.6",
        "libm.so.6",
        "libdl.so.2",
        "libpthread.so.0",
        "librt.so.1",
        "libutil.so.1",
        "libresolv.so.2",
        "libnsl.so.1",
        "libcrypt.so.1",
        "libgcc_s.so.1",
        "libstdc++.so.6",
        "ld-linux-x86-64.so.2",
    }
)


def require(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def wheel(path: Path, tag: str) -> tuple[dict[str, bytes], dict[str, int], str]:
    require(path.is_file() and not path.is_symlink(), "wheel must be a regular file")
    with zipfile.ZipFile(path) as archive:
        entries = archive.infolist()
        names = [entry.filename for entry in entries]
        require(len(names) == len(set(names)), "duplicate wheel member")
        for entry in entries:
            name = entry.filename
            stripped = name[:-1] if entry.is_dir() else name
            parts = stripped.split("/")
            require(
                bool(stripped)
                and "\\" not in name
                and all(p not in ("", ".", "..") for p in parts)
                and str(PurePosixPath(stripped)) == stripped,
                "unsafe member",
            )
            require(
                all("/".join(parts[:i]) not in names for i in range(1, len(parts))), "file used as directory"
            )
            kind = stat.S_IFMT(entry.external_attr >> 16)
            if entry.is_dir():
                require(kind == stat.S_IFDIR and entry.file_size == 0, "invalid directory")
                require(stripped not in names, "directory collides with file")
                require(any(n.startswith(name) and not n.endswith("/") for n in names), "orphan directory")
            else:
                require(kind in (0, stat.S_IFREG), "invalid file type")
        require(sum(e.file_size for e in entries) <= 1024**3, "wheel exceeds inspection limit")
        files = {e.filename: archive.read(e) for e in entries if not e.is_dir()}
        modes = {e.filename: stat.S_IMODE(e.external_attr >> 16) for e in entries if not e.is_dir()}
    records = [name for name in files if re.fullmatch(r"[^/]+\.dist-info/RECORD", name)]
    require(len(records) == 1, "expected one RECORD")
    record = records[0]
    metadata = record.removesuffix("RECORD") + "WHEEL"
    require(metadata in files, "missing WHEEL metadata")
    rows = list(csv.reader(io.StringIO(files[record].decode("utf-8"), newline="")))
    require(all(len(row) == 3 for row in rows), "malformed RECORD")
    by_name = {row[0]: row[1:] for row in rows}
    require(len(by_name) == len(rows) and set(by_name) == set(files), "RECORD member mismatch")
    for name, data in files.items():
        if name == record:
            require(by_name[name] == ["", ""], "invalid RECORD self entry")
        else:
            encoded = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode()
            require(by_name[name] == ["sha256=" + encoded, str(len(data))], "invalid RECORD digest or size")
    wheel_metadata = BytesParser().parsebytes(files[metadata])
    require(wheel_metadata.get_all("Tag") == ["py312-none-" + tag], "unexpected internal wheel tag")
    require(wheel_metadata.get("Root-Is-Purelib", "").lower() == "false", "wheel claims to be pure")
    for name in BINARIES:
        require(name in files and modes[name] & 0o111 != 0, "missing executable or executable mode")
    return files, modes, record


def inspect_elf(data: bytes, name: str, folder: Path) -> dict[str, str]:
    path = folder / Path(name).name
    path.write_bytes(data)
    results = {}
    for option in ("-h", "-d", "-V"):
        results[option] = subprocess.run(
            ["readelf", "--wide", option, str(path)], check=True, capture_output=True, text=True
        ).stdout
    header = results["-h"]
    require(re.search(r"Class:\s+ELF64\b", header) is not None, "not ELF64")
    require(re.search(r"Machine:\s+Advanced Micro Devices X86-64\b", header) is not None, "not x86-64")
    require(
        "Version needs section" in results["-V"] or "No version information" in results["-V"],
        "missing version inspection",
    )
    dynamic = results["-d"]
    require(
        "Dynamic section" in dynamic or "no dynamic section" in dynamic.lower(), "missing dynamic inspection"
    )
    require(not re.search(r"\((?:RPATH|RUNPATH)\)", dynamic), "ELF has a search path")
    needed_lines = [line for line in dynamic.splitlines() if "(NEEDED)" in line]
    for line in needed_lines:
        match = re.search(r"\(NEEDED\)\s+Shared library: \[([^\]]+)\]", line)
        require(match is not None and match.group(1) in SYSTEM_LIBRARIES, "unapproved ELF dependency")
    for version in re.findall(r"\bGLIBC_[A-Za-z0-9_.]+", results["-V"]):
        match = re.fullmatch(r"GLIBC_(\d+)\.(\d+)(?:\.(\d+))?", version)
        require(match is not None, "unrecognized GLIBC version")
        require(tuple(int(part or 0) for part in match.groups()) <= (2, 34, 0), "GLIBC exceeds baseline")
    return results


def _identity(info: os.stat_result) -> tuple[int, int, int, int, int]:
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _copy_stable(source: Path, destination: Path | None = None) -> tuple[tuple[int, int, int, int, int], str]:
    fd = os.open(source, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        info = os.fstat(fd)
        require(stat.S_ISREG(info.st_mode) and info.st_size <= 512 * 1024**2, "invalid wheel input")
        hasher = hashlib.sha256()
        remaining = info.st_size
        with os.fdopen(os.dup(fd), "rb") as reader:
            output = destination.open("xb") if destination is not None else None
            try:
                while remaining:
                    chunk = reader.read(min(1024 * 1024, remaining))
                    require(bool(chunk), "wheel truncated during read")
                    hasher.update(chunk)
                    if output is not None:
                        output.write(chunk)
                    remaining -= len(chunk)
                require(not reader.read(1), "wheel grew during read")
            finally:
                if output is not None:
                    output.close()
        require(_identity(os.fstat(fd)) == _identity(info), "wheel changed during read")
        return _identity(info), hasher.hexdigest()
    finally:
        os.close(fd)


def validate(before: Path, after: Path) -> dict:
    with tempfile.TemporaryDirectory(prefix="bettong-wheel-snapshot-") as temp:
        root = Path(temp)
        (root / "before").mkdir()
        (root / "after").mkdir()
        before_snapshot = root / "before" / before.name
        after_snapshot = root / "after" / after.name
        before_binding = _copy_stable(before, before_snapshot)
        after_binding = _copy_stable(after, after_snapshot)
        result = _validate_snapshots(before_snapshot, after_snapshot)
        require(_copy_stable(before) == before_binding, "input wheel changed during validation")
        require(_copy_stable(after) == after_binding, "repaired wheel changed during validation")
        require(result["input_sha256"] == before_binding[1], "input snapshot mismatch")
        require(result["repaired_sha256"] == after_binding[1], "repaired snapshot mismatch")
        return result


def _validate_snapshots(before: Path, after: Path) -> dict:
    require(before.name.endswith("-py312-none-linux_x86_64.whl"), "unexpected input wheel filename")
    require(
        after.name == before.name.replace("-py312-none-linux_x86_64.whl", f"-py312-none-{BASELINE}.whl"),
        "unexpected repaired wheel filename",
    )
    original, old_modes, old_record = wheel(before, "linux_x86_64")
    repaired, new_modes, new_record = wheel(after, BASELINE)
    require(old_record == new_record and set(original) == set(repaired), "repair changed wheel members")
    wheel_name = old_record.removesuffix("RECORD") + "WHEEL"
    old_meta = BytesParser().parsebytes(original[wheel_name])
    new_meta = BytesParser().parsebytes(repaired[wheel_name])
    require(
        not old_meta.get_payload().strip() and not new_meta.get_payload().strip(), "unexpected wheel body"
    )
    old_headers = [(key, value) for key, value in old_meta.raw_items() if key.lower() != "tag"]
    new_headers = [(key, value) for key, value in new_meta.raw_items() if key.lower() != "tag"]
    require(old_headers == new_headers, "repair changed other wheel metadata")
    for name in original:
        require(old_modes[name] == new_modes[name], f"repair changed permissions for {name}")
        if name not in (old_record, wheel_name):
            require(
                original[name] == repaired[name],
                f"repair changed {name}",
            )
    engine = digest(repaired[BINARIES[0]])
    checker = digest(repaired[BINARIES[1]])
    manifest = json.loads(repaired["bettong/bin/bettong-engine.json"])
    proof = json.loads(repaired["bettong/bin/bettong-proof.json"])
    require(
        manifest.get("sha256") == engine
        and proof.get("engine") == engine
        and proof.get("checker") == checker,
        "engine or proof binding mismatch",
    )
    with tempfile.TemporaryDirectory(prefix="bettong-wheel-check-") as temp:
        elf = {name: inspect_elf(repaired[name], name, Path(temp)) for name in BINARIES}
    show = subprocess.run(["auditwheel", "show", str(after)], check=True, capture_output=True, text=True)
    require(
        re.search(
            r"consistent with the following platform tag:\s*[\"']" + BASELINE + r"[\"']",
            " ".join(show.stdout.split()),
        )
        is not None,
        "auditwheel baseline disagrees",
    )
    return {
        "input_sha256": digest(before.read_bytes()),
        "repaired_sha256": digest(after.read_bytes()),
        "engine_sha256": engine,
        "checker_sha256": checker,
        "baseline": BASELINE,
        "readelf": elf,
        "auditwheel_show": show.stdout,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("before", type=Path)
    parser.add_argument("after", type=Path)
    args = parser.parse_args()
    print(json.dumps(validate(args.before, args.after), sort_keys=True, indent=2))


if __name__ == "__main__":
    main()
