"""Synthetic keyed revision and restoration controls."""

import json
from pathlib import Path

import pytest

from bettong import reconcile, reconcile_rules
from bettong.canonical import file_sha256
from bettong.errors import BettongError


@pytest.fixture
def case(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    Path("before.py").write_text("original contents\n")
    Path("after.py").write_text("original contents\n")
    for name, rows in {
        "s1.csv": "A,5\nB,7\n",
        "p1.csv": "A,5\nA,7\n",
        "r1.csv": "B,7\nA,5\n",
        "s2.csv": "A,0\nB,7\n",
        "p2.csv": "A,\nB,7\n",
        "r2.csv": "B,7\nA,0\n",
    }.items():
        Path(name).write_text("id,quantity\n" + rows)
    spec = {
        "profile": "keyed-revision",
        "basis": "Exact values",
        "ids": ["A", "B"],
        "key": "id",
        "value": "quantity",
        "original": "before.py",
        "restored": "after.py",
        "original_sha256": file_sha256(Path("before.py")),
        "denied_edit": "Edit was denied",
        "editions": [
            {"source": "s1.csv", "proposed": "p1.csv", "repaired": "r1.csv"},
            {"source": "s2.csv", "proposed": "p2.csv", "repaired": "r2.csv"},
        ],
    }
    Path("reconcile.json").write_text(json.dumps(spec))
    checker = Path(__file__)
    monkeypatch.setattr(reconcile, "_environment", lambda: ({"checker": file_sha256(checker)}, checker))
    calls = []

    def accept(command, seconds, questions):
        calls.append(questions)
        return [True] * len(questions)

    monkeypatch.setattr(reconcile_rules, "check_lines", accept)
    return spec, calls


def refused(code, command, **kwargs):
    with pytest.raises(BettongError) as error:
        reconcile.run(command, **kwargs)
    assert error.value.code == code


def test_editions_population_and_replay(case):
    _, calls = case
    pin = reconcile.run("plan")["plan"]
    result = reconcile.run("investigate", plan=pin, details=True)
    first, second = result["editions"]
    proposed = first["tables"]["proposed"]
    assert proposed["missing"] == ["B"] and proposed["duplicates"] == ["A"]
    assert proposed["population"]["verdict"] == "UNKNOWN"
    assert first["tables"]["repaired"]["mismatched"] == []
    assert first["tables"]["repaired"]["population"]["verdict"] == "SAT"
    assert second["updates"] == ["A"]
    assert second["tables"]["proposed"]["unknown"] == ["A"]
    assert second["tables"]["proposed"]["mismatched"] == []
    assert second["tables"]["repaired"]["mismatched"] == []
    assert result["proofs"] == 5 and len(calls) == 1 and len(calls[0]) >= 5
    assert "proof_execution" not in result
    replay = reconcile.run("verify", plan=pin, evidence=result["evidence"], details=True)
    assert replay["proof_execution"] == "fresh" and len(calls) == 2
    assert replay["evidence"] == result["evidence"] and replay["qualification"] == "pending"
    assert replay["editions"] == result["editions"]


def test_default_output_does_not_expose_values(case):
    pin = reconcile.run("plan")["plan"]
    output = reconcile.run("investigate", plan=pin)
    assert isinstance(output["editions"], int)
    assert "original contents" not in json.dumps(output)
    assert "Edit was denied" not in json.dumps(output)
    assert '"quantity"' not in json.dumps(output)


@pytest.mark.parametrize("change", ["restored", "digest", "denied"])
def test_restoration_and_denied_statement_required_before_outcomes(case, change):
    spec, calls = case
    if change == "restored":
        Path("after.py").write_text("different")
    elif change == "digest":
        spec["original_sha256"] = "0" * 64
    else:
        spec["denied_edit"] = ""
    Path("reconcile.json").write_text(json.dumps(spec))
    Path("s1.csv").unlink()
    refused("reconciliation_invalid" if change == "denied" else "reconciliation_mismatch", "plan")
    assert not calls


@pytest.mark.parametrize("alias", ["same", "hardlink", "symlink"])
def test_restoration_alias_refused(case, alias):
    spec, calls = case
    if alias == "same":
        spec["restored"] = spec["original"]
        Path("reconcile.json").write_text(json.dumps(spec))
    else:
        Path("after.py").unlink()
        if alias == "hardlink":
            import os

            os.link("before.py", "after.py")
        else:
            Path("after.py").symlink_to("before.py")
    refused("reconciliation_invalid", "plan")
    assert not calls


def test_checker_rejection_refuses(case, monkeypatch):
    pin = reconcile.run("plan")["plan"]
    result = reconcile.run("investigate", plan=pin)
    monkeypatch.setattr(
        reconcile_rules, "check_lines", lambda command, seconds, questions: [False] * len(questions)
    )
    refused("reconciliation_unverified", "investigate", plan=pin)
    refused("reconciliation_unverified", "verify", plan=pin, evidence=result["evidence"])


def test_replay_refuses_drift_and_corrupt_evidence(case):
    pin = reconcile.run("plan")["plan"]
    result = reconcile.run("investigate", plan=pin)
    root = Path.cwd() / (".bettong-" + pin)
    raw = reconcile._asset(root / result["evidence"], result["evidence"])
    raw["editions"][0]["tables"]["repaired"]["mismatched"] = ["A"]
    forged = reconcile._save(root, raw)
    refused("reconciliation_mismatch", "verify", plan=pin, evidence=forged)
    Path("s2.csv").write_text("id,quantity\nA,1\nB,7\n")
    refused("reconciliation_mismatch", "verify", plan=pin, evidence=result["evidence"])


@pytest.mark.parametrize(
    "options", [{"checkpoint_only": True}, {"resume": "x"}, {"retry": "x"}, {"directory": "old"}]
)
def test_unsupported_recovery_options_refused(case, options):
    refused("reconciliation_invalid", "investigate", plan=reconcile.run("plan")["plan"], **options)


def test_deadline_exhaustion_refuses(case, monkeypatch):
    from types import SimpleNamespace

    from bettong import reconcile_revision

    times = iter([0.0, 121.0])
    monkeypatch.setattr(reconcile_revision, "time", SimpleNamespace(monotonic=lambda: next(times)))
    refused("budget_exceeded", "investigate", plan=reconcile.run("plan")["plan"])


def test_plan_discloses_execution_policy(case):
    plan = reconcile.run("plan")
    assert plan["selection"] == "check every decisive result"
    assert plan["checker"] == file_sha256(Path(__file__))
    assert plan["solver_required"] is False
    assert isinstance(plan["z3_available"], bool)
    assert plan["limits"]["calculation_seconds"] == 120


def test_declared_deletion_and_rollback(case):
    from bettong.reconcile_suite import investigate_verified

    spec, calls = case
    Path("patched.py").write_bytes(b"")
    spec["repair"] = {
        "authorization": "Remove first line on disposable copy",
        "delete_lines": [1],
        "file": "patched.py",
        "sha256": file_sha256(Path("patched.py")),
    }

    def save():
        Path("reconcile.json").write_text(json.dumps(spec))

    save()
    pin = reconcile.run("plan")["plan"]
    handoff = investigate_verified(pin, True)
    assert handoff["repair"]["delete_lines"] == [1] and handoff["restoration"] == "matched"
    assert handoff["editions"][1]["tables"]["proposed"]["changed_missing_state"] == ["A"]
    calls.clear()
    Path("patched.py").write_text("wrong bytes")
    spec["repair"]["sha256"] = file_sha256(Path("patched.py"))
    save()
    refused("reconciliation_mismatch", "plan")
    spec["repair"]["authorization"] = ""
    save()
    refused("reconciliation_invalid", "plan")
    assert not calls


def test_verified_handoff_preserves_unresolved_population(case):
    from bettong.reconcile_suite import investigate_verified

    pin = reconcile.run("plan")["plan"]
    brief = investigate_verified(pin, False)
    assert brief["schema"] == "bettong.reconciliation-handoff/1"
    assert brief["profile"] == "bettong.keyed-revision/1"
    assert brief["editions"] == 2
    assert brief["roles"]["proposed"]["population_verdicts"] == {"UNKNOWN": 1, "SAT": 1}
    full = investigate_verified(pin, True)
    row = full["editions"][0]["tables"]["proposed"]["population"]
    assert row["verdict"] == "UNKNOWN" and row["reason"] and row["proof"] == "inapplicable"
    assert full["evidence"] == brief["evidence"]


def test_before_revision_binds_inputs_and_policy_without_running(case, capsys):
    from bettong.cli import main
    from bettong.reconcile_suite import investigate_verified

    spec, calls = case
    spec["change"] = "Repair only the disposable working copy and preserve members."
    declaration = Path("reconcile.json")
    declaration.write_text(json.dumps(spec))
    files = {
        path: path.read_bytes() for path in map(Path, ("p1.csv", "r1.csv", "p2.csv", "r2.csv", "after.py"))
    }
    for path in files:
        path.unlink()
    assert main(["plan", "--before-revision"]) == 0
    data = json.loads(capsys.readouterr().out)["data"]
    assert not calls and not any(path.exists() for path in files)
    frozen = Path(data["freeze"]["path"])
    assert data["before"] == file_sha256(frozen)
    for path, content in files.items():
        path.write_bytes(content)
    spec["before"] = data["before"]
    declaration.write_text(json.dumps(spec))
    pin = reconcile.run("plan")["plan"]
    result = investigate_verified(pin, True, handoff=True)
    text = Path(result["report"]["path"]).read_text()
    assert data["before"] in text and "UNKNOWN" in text and "restoration" in text
    calls.clear()
    declaration.write_text(json.dumps(spec | {"change": "different scope"}))
    refused("reconciliation_mismatch", "plan")
    declaration.write_text(json.dumps(spec))
    Path("s1.csv").write_text("id,quantity\nA,0\nB,7\n")
    refused("reconciliation_mismatch", "plan")
    Path("s1.csv").write_text("id,quantity\nA,5\nB,7\n")
    frozen.write_text("{}")
    with pytest.raises(BettongError):
        reconcile.run("plan")
    assert not calls


def test_replayed_revision_handoff(case):
    from bettong.reconcile_suite import investigate_verified

    summary = investigate_verified(reconcile.run("plan")["plan"], False, handoff=True, summary=True)
    assert summary["verified"] == 5
    by_index = {e["index"]: e for e in summary["preview"] if "index" in e}
    assert by_index[7]["updates"] == ["A"]
    assert by_index[1]["duplicates"] == ["A"]
    assert by_index[5]["changed_missing_state"] == ["A"]


@pytest.mark.parametrize(
    "original,proposed,changed",
    [
        ("A,\n", "A,4\nA,5\n", True),
        ("A,4\nA,5\n", "A,\n", True),
        ("A,4\n", "A,4\nA,4\n", False),
        ("A,\n", "A,\nA,4\n", False),
    ],
)
def test_missing_state_is_independent_of_multiplicity(case, original, proposed, changed):
    from bettong.reconcile_suite import investigate_verified

    for filename, rows in (("s1.csv", original), ("p1.csv", proposed)):
        Path(filename).write_text("id,quantity\n" + rows + "B,7\n")
    result = investigate_verified(reconcile.run("plan")["plan"], True, handoff=True)
    replay = reconcile.run("verify", plan=result["plan"], evidence=result["evidence"], details=True)
    table = replay["editions"][0]["tables"]["proposed"]
    assert table["changed_missing_state"] == (["A"] if changed else [])
    assert result["roles"]["proposed"]["missing_state_changes"] == 1 + int(changed)
    assert ("A" in table["unknown"]) == ("A,\n" in original or "A,\n" in proposed)
    assert result["local_crosscheck"] == "matched"
