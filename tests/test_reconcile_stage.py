import json
import os
from pathlib import Path

import pytest

from bettong import reconcile, reconcile_stage
from bettong.canonical import sha256_hex
from bettong.errors import BettongError


@pytest.fixture
def revision(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    Path("inputs").mkdir()
    original = b"original program\n"
    Path("original.py").write_bytes(original)
    Path("inputs/source.csv").write_bytes(b"id,value\nA,1\n")
    spec = {
        "profile": "keyed-revision",
        "basis": "declared",
        "ids": ["A"],
        "key": "id",
        "value": "value",
        "original": "original.py",
        "restored": "working.py",
        "original_sha256": sha256_hex(original),
        "denied_edit": "denied",
        "change": "authorized change",
        "editions": [{"source": "source.csv", "proposed": "proposed.csv", "repaired": "repaired.csv"}],
    }
    Path("reconcile.json").write_text(json.dumps(spec))
    return spec


def test_stage_receipt_supports_final_plan(revision, monkeypatch):
    result = reconcile_stage.stage("work", "inputs")
    assert Path(result["freeze"]["path"]).is_file()
    assert sha256_hex(Path(result["freeze"]["path"]).read_bytes()) == result["before"]
    assert Path("work/original.py").read_bytes() == Path("work/working.py").read_bytes()
    assert not Path("work/proposed.csv").exists()
    monkeypatch.chdir("work")
    for name in ("proposed.csv", "repaired.csv"):
        Path(name).write_bytes(Path("source.csv").read_bytes())
    revision["before"] = result["before"]
    Path("reconcile.json").write_text(json.dumps(revision))
    monkeypatch.setattr(reconcile, "_environment", lambda: ({"checker": "test"}, Path("original.py")))
    assert reconcile.run("plan")["plan"]
    Path("source.csv").write_text("changed")
    with pytest.raises(BettongError):
        reconcile.run("plan")


@pytest.mark.parametrize(
    "target,sources",
    [(".." + "/work", "inputs"), ("work", ".." + "/inputs"), ("inputs", "inputs"), ("work/x", "inputs")],
)
def test_reject_paths(revision, target, sources):
    with pytest.raises(BettongError):
        reconcile_stage.stage(target, sources)


@pytest.mark.parametrize(
    "which",
    ["source_link", "source_hardlink", "directory_link", "collision", "wrong_hash", "existing", "bad_spec"],
)
def test_refuses_unsafe_inputs_without_receipt(revision, which):
    source = Path("inputs/source.csv")
    if which == "source_link":
        source.unlink()
        source.symlink_to(Path("..") / "original.py")
    elif which == "source_hardlink":
        source.unlink()
        os.link("original.py", source)
    elif which == "directory_link":
        Path("linked").symlink_to("inputs", target_is_directory=True)
    elif which == "collision":
        revision["restored"] = "SOURCE.csv"
        Path("reconcile.json").write_text(json.dumps(revision))
    elif which == "wrong_hash":
        revision["original_sha256"] = "0" * 64
        Path("reconcile.json").write_text(json.dumps(revision))
    elif which == "existing":
        Path("work").mkdir()
        Path("work/keep").write_text("keep")
    else:
        revision["change"] = ""
        Path("reconcile.json").write_text(json.dumps(revision))
    with pytest.raises(BettongError):
        reconcile_stage.stage("work", "linked" if which == "directory_link" else "inputs")
    assert not list(Path(".").glob("work/.bettong-*"))
    if which == "existing":
        assert Path("work/keep").read_text() == "keep"


def test_input_size_limit(revision):
    Path("inputs/source.csv").write_bytes(b"x" * ((2 << 20) + 1))
    with pytest.raises(BettongError):
        reconcile_stage.stage("work", "inputs")
    assert not list(Path(".").glob("work/.bettong-*"))


def test_source_mutation_during_stage_is_rejected(revision, monkeypatch):
    original_run = reconcile_stage.reconcile_revision.run

    def mutate(*args, **kwargs):
        result = original_run(*args, **kwargs)
        Path("inputs/source.csv").write_text("changed")
        return result

    monkeypatch.setattr(reconcile_stage.reconcile_revision, "run", mutate)
    with pytest.raises(BettongError):
        reconcile_stage.stage("work", "inputs")
    assert not list(Path(".").glob("work/.bettong-*"))


@pytest.mark.parametrize("name", ["working.py", "reconcile.json", "original.py", "source.csv"])
def test_staged_mutation_before_receipt_is_rejected(revision, monkeypatch, name):
    real_run = reconcile_stage.reconcile_revision.run

    def mutate(*args, **kwargs):
        result = real_run(*args, **kwargs)
        Path("work", name).write_bytes(b"modified")
        return result

    monkeypatch.setattr(reconcile_stage.reconcile_revision, "run", mutate)
    with pytest.raises(BettongError):
        reconcile_stage.stage("work", "inputs")
    assert not list(Path("work").glob(".bettong-*"))


def test_replaced_target_is_not_removed(revision, monkeypatch):
    real_run = reconcile_stage.reconcile_revision.run

    def replace(*args, **kwargs):
        result = real_run(*args, **kwargs)
        Path("work").rename("displaced")
        Path("work").mkdir()
        Path("work/other").write_text("preserve")
        return result

    monkeypatch.setattr(reconcile_stage.reconcile_revision, "run", replace)
    with pytest.raises(BettongError):
        reconcile_stage.stage("work", "inputs")
    assert Path("work/other").read_text() == "preserve"
    assert not list(Path("displaced").glob(".bettong-*"))


def test_staging_cli_receipt_is_relative_to_invocation(revision, capsys):
    from bettong.cli import main

    assert main(["plan", "--before-revision", "--stage", "private", "--sources", "inputs"]) == 0
    data = json.loads(capsys.readouterr().out)["data"]
    assert data["directory"] == "private"
    path = Path(data["freeze"]["path"])
    assert path.parts[0] == "private" and sha256_hex(path.read_bytes()) == data["before"]
    assert set(p.name for p in Path("private").iterdir()) == {
        "original.py",
        "working.py",
        "source.csv",
        "reconcile.json",
        ".bettong-" + data["before"],
    }


@pytest.mark.parametrize("flags", [[], ["--before-revision", "--details"], ["--before-revision", "--freeze"]])
def test_stage_requires_standalone_before_revision(revision, capsys, flags):
    from bettong.cli import main

    assert main(["plan", "--stage", "work", "--sources", "inputs", *flags]) != 0
    assert not Path("work").exists()
