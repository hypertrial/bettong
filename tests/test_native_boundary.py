"""Wheel integrity and native reply boundary checks."""

import base64
import hashlib
import json
from fractions import Fraction
from pathlib import Path
from types import SimpleNamespace

import pytest

import bettong.engine as native
from bettong.errors import PreconditionError, ValidationError
from bettong.linear import Equation, Problem


@pytest.fixture
def installed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, list]:
    package = tmp_path / "bettong"
    folder = package / "bin"
    folder.mkdir(parents=True)
    binary = folder / "bettong-engine"
    binary.write_bytes(b"synthetic binary")
    binary.chmod(0o755)
    manifest = folder / "bettong-engine.json"
    manifest.write_text(
        json.dumps({"protocol": native.PROTOCOL, "sha256": hashlib.sha256(binary.read_bytes()).hexdigest()})
    )

    class Entry:
        def __init__(self, path: Path) -> None:
            self.path = path
            data = path.read_bytes()
            self.size = len(data)
            self.hash = SimpleNamespace(
                mode="sha256",
                value=base64.urlsafe_b64encode(hashlib.sha256(data).digest()).decode().rstrip("="),
            )

        def __str__(self) -> str:
            return "bettong/bin/" + self.path.name

        def locate(self) -> Path:
            return self.path

    entries = [Entry(binary), Entry(manifest)]
    monkeypatch.setattr(native, "__file__", str(package / "engine.py"))
    monkeypatch.setattr(
        native.metadata, "distribution", lambda _: SimpleNamespace(files=entries, version="3")
    )
    return folder, entries


def test_installed_integrity_and_substitutions(installed: tuple[Path, list]) -> None:
    folder, entries = installed
    assert native.installed_engine().path == folder / "bettong-engine"
    path = folder / "bettong-engine"
    path.write_bytes(b"substituted")
    with pytest.raises(PreconditionError, match="Verified") as error:
        native.installed_engine()
    assert error.value.code == "engine_unavailable"
    path.unlink()
    path.symlink_to(folder / "bettong-engine.json")
    with pytest.raises(PreconditionError):
        native.installed_engine()
    entries.append(entries[0])
    with pytest.raises(PreconditionError):
        native.installed_engine()


def test_manifest_and_record_must_both_match(installed: tuple[Path, list]) -> None:
    folder, entries = installed
    entries[1].hash.value = "bad"
    with pytest.raises(PreconditionError):
        native.installed_engine()
    entries[1].hash.value = (
        base64.urlsafe_b64encode(hashlib.sha256((folder / "bettong-engine.json").read_bytes()).digest())
        .decode()
        .rstrip("=")
    )
    entries[0].size += 1
    with pytest.raises(PreconditionError):
        native.installed_engine()


def test_reply_rejects_stale_binding_ordinals_and_malformed_fields() -> None:
    p = Problem((), (), (Equation("=", (), (), Fraction(0)),))
    request = b"request"
    valid = {
        "schema": "bettong.reply/2",
        "plan": "a" * 64,
        "request_sha256": hashlib.sha256(request).hexdigest(),
        "results": [{"ordinal": 0, "low": "0", "high": "0", "fits": True}],
    }
    assert native._validate(valid, "a" * 64, request, [p]) == valid["results"]
    for change in (
        {"schema": "bettong.reply/1"},
        {"request_sha256": "0" * 64},
        {"plan": "b" * 64},
        {"results": []},
        {"results": [{"ordinal": True, "low": "0", "high": "0", "fits": True}]},
        {"results": [{"ordinal": 1, "low": "0", "high": "0", "fits": True}]},
        {"results": [{"ordinal": 0, "low": "1", "high": "0", "fits": True}]},
        {"results": [{"ordinal": 0, "low": "0", "high": "0", "fits": 1}]},
        {"results": [{"ordinal": 0, "low": "0/1", "high": "0", "fits": True}]},
    ):
        with pytest.raises(ValidationError) as error:
            native._validate(valid | change, "a" * 64, request, [p])
        assert error.value.code == "engine_invalid"


def test_wrong_manifest_with_valid_record_is_refused(installed: tuple[Path, list]) -> None:
    folder, entries = installed
    path = folder / "bettong-engine.json"
    path.write_text(json.dumps({"protocol": native.PROTOCOL, "sha256": "0" * 64}))
    data = path.read_bytes()
    entries[1].size = len(data)
    entries[1].hash.value = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).decode().rstrip("=")
    with pytest.raises(PreconditionError) as error:
        native.installed_engine()
    assert error.value.code == "engine_unavailable"


def test_timeout_kills_process_group(installed: tuple[Path, list], monkeypatch: pytest.MonkeyPatch) -> None:
    import subprocess

    engine = native.installed_engine()
    killed = []

    class Process:
        pid = 1234

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def wait(self, timeout):
            raise subprocess.TimeoutExpired("engine", timeout)

    monkeypatch.setattr(native.subprocess, "Popen", lambda *args, **kwargs: Process())
    monkeypatch.setattr(native, "kill_group", killed.append)
    with pytest.raises(PreconditionError) as error:
        native.evaluate(engine, "a" * 64, [], timeout=1)
    assert error.value.code == "engine_timeout"
    assert killed == [1234]


def test_nonzero_native_exit_is_refused(
    installed: tuple[Path, list], monkeypatch: pytest.MonkeyPatch
) -> None:
    engine = native.installed_engine()

    class Process:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def wait(self, timeout):
            return 1

    monkeypatch.setattr(native.subprocess, "Popen", lambda *args, **kwargs: Process())
    with pytest.raises(ValidationError) as error:
        native.evaluate(engine, "a" * 64, [], timeout=1)
    assert error.value.code == "engine_invalid"
