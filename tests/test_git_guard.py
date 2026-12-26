"""Synthetic offline checkouts for destination protection."""

import os
import subprocess
from pathlib import Path

import pytest

from bettong.errors import PolicyDeniedError, PreconditionError, ValidationError
from bettong.store import Store, guard_git_destination


def git(root: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True)


def repo(root: Path, *, remote: bool = True) -> None:
    root.mkdir()
    git(root, "init", "-q")
    if remote:
        git(root, "remote", "add", "origin", "https://widgets.invalid/repo")


def test_remote_destination_and_readonly(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    repo(root)
    target = root / "data"
    with pytest.raises(PolicyDeniedError) as error:
        Store(target)
    assert error.value.code == "data_in_repository"
    assert not target.exists()
    target.mkdir()
    with Store(target, readonly=True):
        pass


def test_ignored_and_tracked_descendants(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    repo(root)
    (root / ".gitignore").write_text("data/\n")
    guard_git_destination(root / "data")
    (root / "data").mkdir()
    (root / "data" / "tracked").write_text("synthetic")
    git(root, "add", "-f", "data/tracked")
    with pytest.raises(PolicyDeniedError) as error:
        guard_git_destination(root / "data")
    assert error.value.code == "data_in_repository"


def test_local_nested_and_resolved_paths(tmp_path: Path) -> None:
    root = tmp_path / "outer"
    repo(root)
    (root / ".gitignore").write_text("nested/\n")
    inner = root / "nested"
    repo(inner, remote=False)
    guard_git_destination(inner / "data")
    git(inner, "remote", "add", "origin", "https://widgets.invalid/repo")
    alias = tmp_path / "alias"
    alias.symlink_to(inner, target_is_directory=True)
    with pytest.raises(PolicyDeniedError) as error:
        guard_git_destination(alias / "data")
    assert error.value.code == "data_in_repository"


def test_worktree_and_git_environment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "repo"
    repo(root)
    git(
        root,
        "-c",
        "user.name=Tester",
        "-c",
        "user.email=tester@widgets.invalid",
        "commit",
        "--allow-empty",
        "-qm",
        "init",
    )
    worktree = tmp_path / "worktree"
    git(root, "worktree", "add", "-q", "-b", "other", str(worktree))
    monkeypatch.setenv("GIT_DIR", str(tmp_path / "missing"))
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "remote.origin.url")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "")
    with pytest.raises(PolicyDeniedError) as error:
        guard_git_destination(worktree / "data")
    assert error.value.code == "data_in_repository"


def test_broken_git_fails_closed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "repo"
    repo(root)
    monkeypatch.setenv("PATH", os.devnull)
    with pytest.raises(PreconditionError) as error:
        guard_git_destination(root / "data")
    assert error.value.code == "git_check_failed"


def test_replay_kit_refuses_before_writing(tmp_path: Path) -> None:
    from bettong.replaykit import build_replay_kit

    root = tmp_path / "repo"
    repo(root)
    target = root / "kit"
    with pytest.raises(PolicyDeniedError) as error:
        build_replay_kit(target, contract={}, audit={}, evidence=[])
    assert error.value.code == "data_in_repository"
    assert not target.exists()


def test_demo_refuses_before_writing(tmp_path: Path) -> None:
    import sys

    root = tmp_path / "repo"
    repo(root)
    target = root / "demo"
    script = Path(__file__).resolve().parents[1] / "examples" / "synthetic-widgets" / "run_demo.py"
    result = subprocess.run(
        [sys.executable, str(script), "--out", str(target), "--json"], capture_output=True
    )
    assert result.returncode == 4
    assert b"data_in_repository" in result.stdout
    assert not target.exists()


@pytest.mark.parametrize("name", ["raw", "assets", "cache", "scratch", "state"])
def test_nested_store_checkout_refuses_before_lock_or_cleanup(tmp_path: Path, name: str) -> None:
    data = tmp_path / "data"
    data.mkdir()
    repo(data / name)
    with pytest.raises(PolicyDeniedError) as error:
        Store(data)
    assert error.value.code == "data_in_repository"
    assert not (data / ".lock").exists()
    assert (data / name / ".git").is_dir()


def test_sweep_cannot_remove_a_local_checkout(tmp_path: Path) -> None:
    repo(tmp_path / "scratch", remote=False)
    with pytest.raises(ValidationError) as error:
        Store(tmp_path)
    assert error.value.code == "store_path_unsafe"
    assert (tmp_path / "scratch/.git").is_dir()


@pytest.mark.parametrize(
    "patterns",
    [
        "*\n!data/\n!data/raw/\n!data/raw/*",
        "data/*\n!data/raw/",
        "data/**\n!data/state/",
        "data\n!data/\ndata/*\n!data/raw/",
    ],
)
@pytest.mark.parametrize("exists", [False, True])
def test_child_wildcard_cannot_prove_the_directory_is_ignored(
    tmp_path: Path, patterns: str, exists: bool
) -> None:
    root = tmp_path / "repo"
    repo(root)
    (root / ".gitignore").write_text(patterns + "\n")
    target = root / "data"
    if exists:
        target.mkdir()
    with pytest.raises(PolicyDeniedError) as error:
        Store(target)
    assert error.value.code == "data_in_repository"
    assert target.exists() == exists and not (target / ".lock").exists()


@pytest.mark.parametrize("pattern", ["data/", "data", "/data/", "**/data/"])
def test_wholly_ignored_absent_destination_is_usable(tmp_path: Path, pattern: str) -> None:
    root = tmp_path / "repo"
    repo(root)
    (root / ".gitignore").write_text(pattern + "\n")
    with Store(root / "data") as store:
        assert store.root.is_dir()
