"""Synthetic wheel inspection and race regressions."""

import base64
import csv
import hashlib
import importlib.util
import io
import json
import os
import signal
import stat
import subprocess
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest

spec = importlib.util.spec_from_file_location(
    "linux_wheel_check", Path(__file__).resolve().parents[1] / "scripts/check_linux_wheel.py"
)
check = importlib.util.module_from_spec(spec)
spec.loader.exec_module(check)


def make_wheel(path, tag, *, bad_record=False, directories=False):
    engine, checker = b"synthetic engine", b"synthetic checker"
    files = {
        "bettong/bin/bettong-engine": engine,
        "bettong/bin/bettong-check": checker,
        "bettong/bin/bettong-engine.json": json.dumps({"sha256": check.digest(engine)}).encode(),
        "bettong/bin/bettong-proof.json": json.dumps(
            {"engine": check.digest(engine), "checker": check.digest(checker)}
        ).encode(),
        "bettong-1.dist-info/WHEEL": f"Wheel-Version: 1.0\nRoot-Is-Purelib: false\nTag: py312-none-{tag}\n\n".encode(),
    }
    record = "bettong-1.dist-info/RECORD"
    out = io.StringIO(newline="")
    writer = csv.writer(out, lineterminator="\n")
    for name, data in files.items():
        encoded = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode()
        writer.writerow([name, "sha256=" + encoded, str(len(data))])
    writer.writerow([record, "", ""])
    files[record] = (out.getvalue() + ("extra,bad\n" if bad_record else "")).encode()
    with zipfile.ZipFile(path, "w") as archive:
        if directories:
            info = zipfile.ZipInfo("bettong/")
            info.external_attr = (stat.S_IFDIR | 0o700) << 16
            archive.writestr(info, b"")
        for name, data in files.items():
            info = zipfile.ZipInfo(name)
            info.external_attr = (stat.S_IFREG | (0o755 if name in check.BINARIES else 0o644)) << 16
            archive.writestr(info, data)


@pytest.fixture
def wheels(tmp_path):
    before = tmp_path / "bettong-1-py312-none-linux_x86_64.whl"
    after = tmp_path / ("bettong-1-py312-none-" + check.BASELINE + ".whl")
    make_wheel(before, "linux_x86_64")
    make_wheel(after, check.BASELINE, directories=True)
    return before, after


@pytest.fixture
def tool_outputs(monkeypatch):
    outputs = {
        "-h": "Class: ELF64\nMachine: Advanced Micro Devices X86-64\n",
        "-d": "Dynamic section\n (NEEDED) Shared library: [libc.so.6]\n",
        "-V": "Version needs section\n GLIBC_2.34\n",
    }

    def run(args, **kwargs):
        if args[0] == "auditwheel":
            return SimpleNamespace(stdout=f'consistent with the following platform tag: "{check.BASELINE}"')
        return SimpleNamespace(stdout=outputs[args[2]])

    monkeypatch.setattr(subprocess, "run", run)
    return outputs


def test_valid_repair_allows_extra_directory_and_directory_mode(wheels, tool_outputs):
    result = check.validate(*wheels)
    assert result["baseline"] == check.BASELINE
    assert result["input_sha256"] == check.digest(wheels[0].read_bytes())
    assert result["repaired_sha256"] == check.digest(wheels[1].read_bytes())


def test_malformed_record_is_rejected(wheels, tool_outputs):
    make_wheel(wheels[1], check.BASELINE, bad_record=True)
    with pytest.raises(ValueError, match="malformed RECORD"):
        check.validate(*wheels)


@pytest.mark.parametrize(
    "option,value",
    [
        ("-h", "Class: ELF32\nMachine: Advanced Micro Devices X86-64\n"),
        ("-h", "Class: ELF64\nMachine: AArch64\n"),
        ("-V", "Version needs section\nGLIBC_2.35\n"),
        ("-V", "Version needs section\nGLIBC_PRIVATE\n"),
        ("-d", "Dynamic section\n (NEEDED) Shared library: [untrusted.so]\n"),
    ],
)
def test_wrong_elf_or_unapproved_dependencies_are_rejected(wheels, tool_outputs, option, value):
    tool_outputs[option] = value
    with pytest.raises(ValueError):
        check.validate(*wheels)


def test_symlink_and_fifo_rejected_without_blocking(tmp_path):
    target = tmp_path / "regular"
    target.write_bytes(b"wheel")
    link = tmp_path / "link"
    link.symlink_to(target)
    with pytest.raises((OSError, ValueError)):
        check._copy_stable(link)
    fifo = tmp_path / "fifo"
    os.mkfifo(fifo)

    def timeout(signum, frame):
        raise TimeoutError("FIFO open blocked")

    old = signal.signal(signal.SIGALRM, timeout)
    signal.setitimer(signal.ITIMER_REAL, 3)
    try:
        with pytest.raises((OSError, ValueError)):
            check._copy_stable(fifo)
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, old)


def test_replacement_during_auditwheel_show_is_rejected(wheels, tool_outputs, monkeypatch):
    before, after = wheels
    original = subprocess.run

    def replace(args, **kwargs):
        result = original(args, **kwargs)
        if args[0] == "auditwheel":
            replacement = after.with_suffix(".tmp")
            replacement.write_bytes(after.read_bytes())
            replacement.replace(after)
        return result

    monkeypatch.setattr(subprocess, "run", replace)
    with pytest.raises(ValueError, match="changed during validation"):
        check.validate(before, after)
