"""Controls run only on supplied synthetic sources and compare complete outcomes."""

import copy
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from bettong import reconcile, reconcile_controls, reconcile_rules
from bettong.canonical import file_sha256
from bettong.errors import BettongError

SPEC = {
    "records": "widgets.csv",
    "reports": "reports.csv",
    "groups": ["A", "B", "C"],
    "ids": ["01", "02"],
    "basis": "Both IDs and exact counts are required.",
}
SOURCES = {
    "widgets.csv": "group,id,amount\nA,01,4\nA,02,6\nB,01,4\nB,02,5\nC,01,5\nC,01,5\n",
    "reports.csv": "group,total\nA,10\nB,10\nC,10\n",
}


def test_real_calculation_projection(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for name, value in SOURCES.items():
        Path(name).write_text(value)
    Path("reconcile.json").write_text(json.dumps(SPEC))
    checker = Path(__file__)
    monkeypatch.setattr(reconcile, "_environment", lambda: ({"checker": file_sha256(checker)}, checker))
    monkeypatch.setattr(
        reconcile_rules, "check_lines", lambda command, seconds, questions: [True] * len(questions)
    )
    groups = reconcile_controls._execute(SPEC)["groups"]
    assert groups["A"]["verdict"] == "SAT"
    assert groups["B"]["verdict"] == "UNSAT" and groups["B"]["difference"] == "-1"
    assert groups["C"]["verdict"] == "UNKNOWN"
    assert groups["C"]["duplicates"] == ["01"] and groups["C"]["missing"] == ["02"]
    assert groups["A"]["operands"]["records"] == [[2, "01", "4"], [3, "02", "6"]]
    wrong = {**SPEC, "columns": {"group": "group", "id": "amount", "amount": "id", "total": "total"}}
    Path("reconcile.json").write_text(json.dumps(wrong))
    assert reconcile_controls._execute(wrong)["groups"] != groups


def test_check_isolated_and_compares_complete_projection(tmp_path, monkeypatch):
    expected = {"groups": {"A": {"verdict": "SAT", "difference": "0"}}}
    packet = {"declaration": SPEC, "sources": SOURCES, "expected": expected}
    original_cwd = Path.cwd()
    seen = []

    def run(command, *, cwd, **kwargs):
        root = Path(cwd)
        seen.append(root)
        assert root != original_cwd and root.stat().st_mode & 0o077 == 0
        assert json.loads((root / "reconcile.json").read_text()) == SPEC
        assert (root / "widgets.csv").read_text() == SOURCES["widgets.csv"]
        (root / "control-result.json").write_text(json.dumps({"actual": expected}))
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(reconcile_controls.subprocess, "run", run)
    assert reconcile_controls.check(packet)["passed"]
    packet = copy.deepcopy(packet)
    packet["expected"]["groups"]["A"]["difference"] = "1"
    assert not reconcile_controls.check(packet)["passed"]
    assert Path.cwd() == original_cwd and all(not path.exists() for path in seen)


@pytest.mark.parametrize(
    "mutation", ["profile", "path", "missing", "extra", "reserved", "unsupported", "bytes"]
)
def test_reject_unsafe_or_unsupported_packets(mutation):
    packet = {"declaration": copy.deepcopy(SPEC), "sources": SOURCES.copy(), "expected": {}}
    if mutation == "profile":
        packet["declaration"]["profile"] = "keyed-revision"
    elif mutation == "path":
        packet["declaration"]["records"] = "/tmp/source.csv"
    elif mutation == "missing":
        del packet["sources"]["reports.csv"]
    elif mutation == "extra":
        packet["sources"]["extra.csv"] = ""
    elif mutation == "reserved":
        packet["sources"]["reconcile.json"] = "{}"
    elif mutation == "unsupported":
        packet["declaration"]["exports"] = {}
    else:
        packet["sources"]["widgets.csv"] = b"not text"
    with pytest.raises(BettongError) as error:
        reconcile_controls.check(packet)
    assert error.value.code == "reconciliation_invalid"


def test_missing_verified_engine_fails_closed(monkeypatch):
    def run(command, *, cwd, **kwargs):
        (Path(cwd) / "control-result.json").write_text(json.dumps({"error": "engine_unavailable"}))
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(reconcile_controls.subprocess, "run", run)
    packet = {"declaration": SPEC, "sources": SOURCES, "expected": {}}
    with pytest.raises(BettongError) as error:
        reconcile_controls.check(packet)
    assert error.value.code == "engine_unavailable"


def test_nested_missing_units_and_contradiction(tmp_path, monkeypatch):
    from bettong import reconcile_balance

    monkeypatch.chdir(tmp_path)
    mapping = {
        "parent_path": ["flow"],
        "groups": "groups",
        "group_id": "id",
        "periods": "periods",
        "milestones": "milestones",
        "milestone_kind": "kind",
        "start": "started",
        "end": "finished",
        "milestone_items": "items",
        "terms": "reasons",
        "term_id": "id",
        "term_items": "items",
        "item_group": "group",
        "value": "count",
        "unit_field": "units",
        "unit_value": "people",
        "item_unit_field": "units",
        "item_unit_value": "people",
    }
    spec = {
        "profile": "nested-balance",
        "source": "source.json",
        "basis": "Exact counts.",
        "parents": [{"path": [], "groups": ["A"]}],
        "mapping": mapping,
    }
    source = {
        "flow": {
            "groups": [{"id": "A"}],
            "units": "people",
            "periods": [
                {
                    "milestones": [
                        {"kind": "started", "items": [{"group": "A", "count": "10", "units": "people"}]},
                        {"kind": "finished", "items": [{"group": "A", "count": "8", "units": "people"}]},
                    ],
                    "reasons": [{"id": "exit", "items": [{"group": "A", "count": "1", "units": "people"}]}],
                }
            ],
        }
    }
    Path("reconcile.json").write_text(json.dumps(spec))
    Path("source.json").write_text(json.dumps(source))
    checker = Path(__file__)
    monkeypatch.setattr(reconcile, "_environment", lambda: ({"checker": file_sha256(checker)}, checker))
    monkeypatch.setattr(
        reconcile_balance, "check_lines", lambda command, seconds, questions: [True] * len(questions)
    )
    unit = reconcile_controls._execute(spec)["parents"][0]["units"][0]
    assert unit["balance"]["verdict"] == "UNSAT"
    del source["flow"]["periods"][0]["milestones"][0]["items"][0]["units"]
    Path("source.json").write_text(json.dumps(source))
    unit = reconcile_controls._execute(spec)["parents"][0]["units"][0]
    assert unit["balance"]["verdict"] == "UNKNOWN" and unit["gaps"]
