"""Proof builds must inventory regular, stable Lean inputs before staging."""

import hashlib
import importlib.util
import shutil
from pathlib import Path
from types import SimpleNamespace

import pytest

spec = importlib.util.spec_from_file_location(
    "lean_build_hook", Path(__file__).resolve().parents[1] / "hatch_build.py"
)
build = importlib.util.module_from_spec(spec)
assert spec.loader is not None
spec.loader.exec_module(build)


@pytest.fixture
def project(tmp_path):
    root = tmp_path / "lean"
    root.mkdir()
    for name in ("Main.lean", "Bettong.lean", "lakefile.toml", "lake-manifest.json", "lean-toolchain"):
        (root / name).write_text(name)
    (root / "Bettong").mkdir()
    (root / "Bettong" / "Proof.lean").write_text("theorem synthetic")
    return root


def test_inventory_contains_all_exact_bytes(project):
    inventory = build._lean_inputs(project)
    assert inventory == {
        str(path.relative_to(project)): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in project.rglob("*")
        if path.is_file()
    }


def test_symlinked_root_is_rejected(project):
    alias = project.parent / "alias"
    alias.symlink_to(project, target_is_directory=True)
    with pytest.raises(RuntimeError):
        build._lean_inputs(alias)


@pytest.mark.parametrize(
    "kind",
    [
        "missing-root",
        "file-root",
        "missing-file",
        "symlink-file",
        "source-symlink",
        "empty-source",
        "nested",
        "wrong-extension",
        "symlink-entry",
    ],
)
def test_malformed_inputs_are_rejected(project, kind):
    source = project / "Bettong"
    if kind == "missing-root":
        shutil.rmtree(project)
    elif kind == "file-root":
        shutil.rmtree(project)
        project.write_text("file")
    elif kind == "missing-file":
        (project / "lean-toolchain").unlink()
    elif kind == "symlink-file":
        (project / "Main.lean").unlink()
        (project / "Main.lean").symlink_to(project / "Bettong.lean")
    elif kind == "source-symlink":
        source.rename(project / "other")
        source.symlink_to(project / "other", target_is_directory=True)
    elif kind == "empty-source":
        (source / "Proof.lean").unlink()
    elif kind == "nested":
        (source / "nested").mkdir()
    elif kind == "wrong-extension":
        (source / "extra.txt").write_text("unexpected")
    else:
        (source / "Alias.lean").symlink_to(source / "Proof.lean")
    with pytest.raises(RuntimeError):
        build._lean_inputs(project)


@pytest.mark.parametrize("change", ["edit", "add", "remove"])
def test_inventory_detects_source_drift(project, change):
    before = build._lean_inputs(project)
    file = project / "Bettong" / "Proof.lean"
    if change == "edit":
        file.write_text("changed theorem")
    elif change == "add":
        (project / "Bettong" / "Extra.lean").write_text("extra")
    else:
        (project / "Bettong" / "Other.lean").write_text("other")
        before = build._lean_inputs(project)
        file.unlink()
    assert build._lean_inputs(project) != before


@pytest.mark.parametrize("where", ["original", "staged"])
def test_staging_refuses_inventory_drift_before_lean_build(project, tmp_path, monkeypatch, where):
    monkeypatch.setattr(build.sys, "platform", "linux")
    monkeypatch.setattr(build.platform, "machine", lambda: "x86_64")
    monkeypatch.setenv("BETTONG_PROOF_BUILD", "1")
    monkeypatch.setenv("CARGO_TARGET_DIR", str(tmp_path / "target"))
    binary = tmp_path / "target" / "x86_64-unknown-linux-gnu" / "release" / "bettong-engine"
    binary.parent.mkdir(parents=True)
    binary.write_bytes(b"synthetic")
    binary.chmod(0o700)
    commands = []
    monkeypatch.setattr(build.subprocess, "run", lambda args, **kwargs: commands.append(args))
    real_copy = shutil.copyfile

    def copy_and_change(src, dst):
        result = real_copy(src, dst)
        if Path(src).name == "Proof.lean":
            (Path(src) if where == "original" else Path(dst)).write_text("changed")
        return result

    monkeypatch.setattr(build.shutil, "copyfile", copy_and_change)
    with pytest.raises(RuntimeError, match="changed while staging"):
        build.EngineHook.initialize(SimpleNamespace(root=str(tmp_path)), "standard", {"force_include": {}})
    assert len(commands) == 1 and commands[0][0] == "cargo"
