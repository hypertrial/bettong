"""Only complete, matching passes may be reused by local verification."""

import importlib.util
import subprocess
from pathlib import Path

import pytest


@pytest.fixture
def cache(tmp_path, monkeypatch):
    path = Path(__file__).resolve().parents[1] / "scripts" / "verified.py"
    spec = importlib.util.spec_from_file_location("verified", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "ROOT", tmp_path)
    return module


def test_cache_rejects_incomplete_wrong_tier_and_failed_attempts(cache, monkeypatch, tmp_path):
    calls = []
    key = ["tree"]

    def run(args, **kwargs):
        calls.append(args)
        return subprocess.CompletedProcess(args, 1 if len(calls) == 2 else 0)

    monkeypatch.setattr(cache, "identity", lambda tier, env: key[0])
    monkeypatch.setattr(cache.subprocess, "run", run)

    def check(tier="check", fresh=False, status=False):
        return cache.verified(tier, tmp_path, fresh=fresh, status=status)

    assert check(status=True) == 1
    assert check() == check() == 0
    assert len(calls) == 1
    assert check("verify", status=True) == 1
    assert check(fresh=True) == 1
    assert check(status=True) == 1
    assert check() == 0
    (tmp_path / "check.json").write_bytes(b'{"completed":true}')
    assert check(status=True) == 1
    assert check() == 0
    key[0] = "new tree"
    assert check(status=True) == 1
    key[0] = None
    assert check() == 0
    assert check(status=True) == 1


def test_identity_binds_commit_deps_env_and_selection(cache, tmp_path, monkeypatch):
    refs = {"status": b"", "rev-parse": b"first", "ls-files": b"source\0"}
    monkeypatch.setattr(cache, "git", lambda *args: refs[args[0]])
    (tmp_path / "source").write_text("a")
    for name in ("src", "tests", "examples", "scripts", ".venv/bin"):
        (tmp_path / name).mkdir(parents=True)
    python = tmp_path / ".venv/bin/python"
    python.write_bytes(b"tool")
    monkeypatch.setattr(cache.shutil, "which", lambda *args, **kwargs: str(python))
    compiler = tmp_path / "rustc"
    compiler.write_bytes(b"compiler-1")
    monkeypatch.setattr(cache, "native_inputs", lambda env: [compiler])
    initial = cache.identity("check", {})
    assert initial is not None
    assert cache.identity("verify", {"BETTONG_PROOF_BUILD": "1"}) is None
    compiler.write_bytes(b"compiler-2")
    assert cache.identity("check", {}) != initial
    compiler.write_bytes(b"compiler-1")
    assert cache.identity("verify", {}) != initial
    assert cache.identity("check", {"BETTONG_SLOW": "1"}) != initial
    refs["rev-parse"] = b"second"
    assert cache.identity("check", {}) != initial
    refs["rev-parse"] = b"first"
    (tmp_path / "source").write_text("b")
    assert cache.identity("check", {}) != initial
    (tmp_path / "source").write_text("a")
    (tmp_path / ".venv/dep").write_text("updated")
    assert cache.identity("check", {}) != initial
    refs["status"] = b"?? new-test"
    assert cache.identity("check", {}) is None


def test_run_that_changes_inputs_cannot_leave_a_stamp(cache, tmp_path, monkeypatch):
    keys = iter(["before", "after"])
    monkeypatch.setattr(cache, "identity", lambda tier, env: next(keys))
    monkeypatch.setattr(cache.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess([], 0))
    assert cache.verified("verify", tmp_path, fresh=False, status=False) == 1
    assert not (tmp_path / "verify.json").exists()


@pytest.mark.parametrize("exit_code", [0, 1])
def test_direct_verification_invalidates_both_tiers_without_reusing(cache, tmp_path, monkeypatch, exit_code):
    calls = []
    monkeypatch.setenv("BETTONG_PROOF_BUILD", "1")
    monkeypatch.setenv("VERIFY_WORKERS", "8")
    monkeypatch.setattr(cache, "identity", lambda tier, env: "same")

    def run(args, **kwargs):
        calls.append((args, kwargs["env"]))
        return subprocess.CompletedProcess(args, 0 if len(calls) == 1 else exit_code)

    monkeypatch.setattr(cache.subprocess, "run", run)
    assert cache.verified("verify", tmp_path, fresh=False, status=False) == 0
    assert cache.verified("verify", tmp_path, fresh=False, status=True) == 0
    assert cache.verified("check", tmp_path, fresh=False, status=False, direct=True) == exit_code
    assert cache.verified("verify", tmp_path, fresh=False, status=True) == 1
    assert cache.verified("check", tmp_path, fresh=False, status=True) == 1
    assert [cmd[-1] for cmd, _ in calls] == ["_verify", "_check"]
    for _, env in calls:
        assert env["BETTONG_PROOF_BUILD"] == "1"
        assert env["VERIFY_WORKERS"] == "8"


def test_lock_cannot_be_substituted(cache, tmp_path):
    other = tmp_path / "other"
    other.write_text("unchanged")
    (tmp_path / "lock").symlink_to(other)
    with pytest.raises(OSError):
        cache.verified("check", tmp_path, fresh=False, status=False, direct=True)
    assert other.read_text() == "unchanged"
