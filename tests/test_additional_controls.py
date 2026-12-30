"""Synthetic census and revision controls use the ordinary calculation path."""

import copy
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from bettong import reconcile, reconcile_controls, reconcile_rules
from bettong.canonical import file_sha256
from bettong.errors import BettongError

CENSUS = {
    "profile": "threshold-census",
    "source": "items.csv",
    "control": "count.txt",
    "basis": "Exact census.",
    "id": "id",
    "category": "category",
    "threshold": "8",
    "metric": "amount",
    "minimum": "1",
    "timestamp": "when",
    "from": "2024-01-01T00:00:00Z",
    "through": "2024-12-31T23:59:59Z",
    "label": "label",
    "required": "yes",
}
INERT = "raise Exception('never execute')\n"
REVISION = {
    "profile": "keyed-revision",
    "basis": "Exact IDs.",
    "ids": ["01", "02"],
    "key": "id",
    "value": "amount",
    "original": "original.py",
    "restored": "restored.py",
    "original_sha256": hashlib.sha256(INERT.encode()).hexdigest(),
    "change": "synthetic edit",
    "denied_edit": "synthetic statement",
    "editions": [{"source": "input.csv", "proposed": "output.csv", "repaired": "repair.csv"}],
}


def setup_engine(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    checker = Path(__file__)
    monkeypatch.setattr(reconcile, "_environment", lambda: ({"checker": file_sha256(checker)}, checker))
    monkeypatch.setattr(
        reconcile_rules, "check_lines", lambda command, seconds, questions: [True] * len(questions)
    )


def test_census_ambiguous_membership_blocks_aggregates(tmp_path, monkeypatch):
    setup_engine(monkeypatch, tmp_path)
    Path("reconcile.json").write_text(json.dumps(CENSUS))
    Path("items.csv").write_text(
        "id,category,amount,when,label\n01,8,1,2024-01-01T00:00:00Z,yes\n01,7,2,invalid,yes\n"
    )
    Path("count.txt").write_text("2\n")
    actual = reconcile_controls._execute(CENSUS)
    assert actual["gaps"] == 2
    assert actual["count"] is None and actual["sum"] is None
    assert [row["gaps"] for row in actual["rows"]] == [
        ["duplicate_id"],
        ["duplicate_id", "invalid_timestamp"],
    ]
    assert actual["population"] == {"verdict": "UNKNOWN", "reason": "invalid_rows"}
    assert all(bucket["count"] is None for bucket in actual["buckets"].values())


def test_revision_creates_before_and_restores_inert_text(tmp_path, monkeypatch):
    setup_engine(monkeypatch, tmp_path)
    Path("reconcile.json").write_text(json.dumps(REVISION))
    Path("original.py").write_text(INERT)
    Path("input.csv").write_text("id,amount\n01,4\n02,5\n")
    Path("output.csv").write_text("id,amount\n01,4\n02,6\n")
    Path("repair.csv").write_text("id,amount\n01,4\n02,\n")
    actual = reconcile_controls._execute(REVISION)
    assert Path("restored.py").read_text() == INERT
    assert actual["restoration"] == "matched"
    tables = actual["editions"][0]["tables"]
    assert tables["source"]["rows"] == [
        {"row": 2, "key": "01", "value": "4"},
        {"row": 3, "key": "02", "value": "5"},
    ]
    assert tables["proposed"]["mismatched"] == ["02"]
    assert tables["repaired"]["unknown"] == ["02"]
    assert tables["repaired"]["changed_missing_state"] == ["02"]
    assert all(t["population"]["verdict"] == "SAT" for t in tables.values())


def test_suite_paths_are_confined_and_ambiguous_inputs_refused(monkeypatch):
    suite = {"profile": "suite", "jobs": [{"dir": "one", "spec": CENSUS}, {"dir": "two", "spec": REVISION}]}
    sources = {
        "one/items.csv": "",
        "one/count.txt": "",
        "two/original.py": INERT,
        "two/input.csv": "",
        "two/output.csv": "",
        "two/repair.csv": "",
    }
    packet = {"declaration": suite, "sources": sources, "expected": {}}

    def run(command, *, cwd, **kwargs):
        root = Path(cwd)
        assert (root / "two/original.py").read_text() == INERT
        assert not (root / "two/restored.py").exists()
        (root / "control-result.json").write_text('{"actual":{}}')
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(reconcile_controls.subprocess, "run", run)
    assert reconcile_controls.check(packet)["passed"]
    for mutate in ("path", "restored", "nested"):
        bad = copy.deepcopy(packet)
        if mutate == "path":
            bad["declaration"]["jobs"][0]["dir"] = "/tmp"
        elif mutate == "restored":
            bad["sources"]["two/restored.py"] = INERT
        else:
            bad["declaration"]["jobs"][0]["spec"] = {"profile": "suite", "jobs": []}
        with pytest.raises(BettongError):
            reconcile_controls.check(bad)


def test_mixed_suite_uses_normal_profiles(tmp_path, monkeypatch):
    setup_engine(monkeypatch, tmp_path)
    suite = {"profile": "suite", "jobs": [{"dir": "one", "spec": CENSUS}, {"dir": "two", "spec": REVISION}]}
    Path("reconcile.json").write_text(json.dumps(suite))
    Path("one").mkdir()
    Path("two").mkdir()
    Path("one/items.csv").write_text("id,category,amount,when,label\n01,8,1,2024-01-01T00:00:00Z,yes\n")
    Path("one/count.txt").write_text("1\n")
    Path("two/original.py").write_text(INERT)
    for name in ("input.csv", "output.csv", "repair.csv"):
        Path("two", name).write_text("id,amount\n01,4\n02,5\n")
    actual = reconcile_controls._execute(suite)
    census, revision = actual["jobs"]
    assert census["population"]["verdict"] == "SAT"
    assert census["buckets"]["at_or_above"]["count"] == 1
    assert census["buckets"]["empty"]["count_proof"]["verdict"] == "UNKNOWN"
    assert revision["editions"][0]["tables"]["source"]["population"]["verdict"] == "SAT"
    assert Path("two/restored.py").read_text() == INERT


@pytest.mark.parametrize("suite", [False, True])
def test_control_rebinds_only_synthetic_parent_source(tmp_path, monkeypatch, suite):
    from test_reconcile_balance import SPEC

    setup_engine(monkeypatch, tmp_path)
    live = SPEC | {"source_sha256": "a" * 64}
    declaration = {"profile": "suite", "jobs": [{"dir": "nested", "spec": live}]} if suite else live
    original = copy.deepcopy(declaration)
    folder = tmp_path / "nested" if suite else tmp_path
    folder.mkdir(exist_ok=True)
    source = folder / "source.json"
    source.write_text('{"studies":[{}]}')
    reconcile_controls._execute(declaration)
    rebound = json.loads(Path("reconcile.json").read_bytes())
    spec = rebound["jobs"][0]["spec"] if suite else rebound
    assert spec["source_sha256"] == file_sha256(source)
    assert declaration == original
