"""Exercise the private freeze and fresh-replay handoff CLI contracts."""

import json
from pathlib import Path

import pytest

from bettong import reconcile, reconcile_rules
from bettong.canonical import file_sha256
from bettong.cli import main

SPEC = {
    "records": "widgets.csv",
    "reports": "reports.csv",
    "groups": ["A", "B", "C"],
    "ids": ["01", "02"],
    "basis": "The widget register requires both IDs and exact counts.",
}


@pytest.fixture
def case(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    Path("widgets.csv").write_text("group,id,amount\nA,01,4\nA,02,6\nB,01,4\nB,02,5\nC,01,5\nC,01,5\n")
    Path("reports.csv").write_text("group,total\nA,10\nB,10\nC,10\n")
    Path("reconcile.json").write_text(json.dumps(SPEC))
    checker = Path(__file__)
    monkeypatch.setattr(reconcile, "_environment", lambda: ({"checker": file_sha256(checker)}, checker))
    calls = []

    def accept(command, seconds, questions):
        calls.append(questions)
        return [True] * len(questions)

    monkeypatch.setattr(reconcile_rules, "check_lines", accept)
    return reconcile.run("plan")["plan"], calls


def invoke(capsys, *args):
    status = main(list(args))
    output = capsys.readouterr()
    return status, json.loads(output.out)


def private_file(descriptor, pin):
    path = Path(descriptor["path"])
    assert not path.is_absolute()
    assert path.resolve().is_relative_to((Path.cwd() / (".bettong-" + pin)).resolve())
    assert path.is_file() and not path.is_symlink()
    assert (Path.cwd() / (".bettong-" + pin)).stat().st_mode & 0o077 == 0
    assert descriptor["sha256"] == file_sha256(path)
    return path


def frozen(capsys):
    status, envelope = invoke(capsys, "plan", "--freeze")
    assert status == 0
    return envelope["data"]


def test_freeze_is_private_bound_and_does_not_calculate(case, capsys):
    _, calls = case
    data = frozen(capsys)
    record = json.loads(private_file(data["freeze"], data["plan"]).read_text())
    assert record["declaration"] == SPEC
    assert len(record["bindings"]) == 1
    assert record["bindings"][0]["sources"] == {
        "records": file_sha256(Path("widgets.csv")),
        "reports": file_sha256(Path("reports.csv")),
    }
    assert not calls
    assert frozen(capsys)["freeze"] == data["freeze"]


def test_handoff_is_private_deterministic_and_selectors_replay(case, capsys):
    pin, calls = case
    status, envelope = invoke(capsys, "investigate", "--plan", pin, "--verify", "--handoff")
    assert status == 0
    data = envelope["data"]
    assert data["plan"] == pin and data["mode"] == "replayed"
    assert len(calls) == 2
    report = private_file(data["report"], pin)
    content = report.read_text()
    assert "Independent review pending" in content and "UNKNOWN" in content
    assert pin in content and data["evidence"] in content
    assert "groups" not in data
    assert all(json.dumps(group) not in json.dumps(envelope) for group in SPEC["groups"])
    assert "widgets.csv" not in json.dumps(envelope)
    status, again = invoke(capsys, "investigate", "--plan", pin, "--verify", "--handoff")
    assert status == 0 and again["data"]["report"] == data["report"]
    assert report.read_text() == content and len(calls) == 4
    findings = []
    for index in range(3):
        status, result = invoke(
            capsys, "verify", "--plan", pin, "--evidence", data["evidence"], "--finding", str(index)
        )
        assert status == 0
        item = result["data"]
        assert item["index"] == index and item["plan"] == pin and item["evidence"] == data["evidence"]
        findings.append(item["finding"])
    assert len(calls) == 7
    assert [(f["group"], f["verdict"]) for f in findings] == [("A", "SAT"), ("B", "UNSAT"), ("C", "UNKNOWN")]


def test_invalid_requests_and_drift_do_not_publish_report(case, capsys):
    pin, calls = case
    status, _ = invoke(capsys, "investigate", "--plan", pin, "--handoff")
    assert status != 0 and not calls
    status, _ = invoke(capsys, "investigate", "--plan", "f" * 64, "--verify", "--handoff")
    assert status != 0 and not calls
    status, result = invoke(capsys, "investigate", "--plan", pin, "--verify")
    assert status == 0
    evidence = result["data"]["evidence"]
    for selector in ("-1", "3", "999999", "bad"):
        status, _ = invoke(capsys, "verify", "--plan", pin, "--evidence", evidence, "--finding", selector)
        assert status != 0
    status, _ = invoke(capsys, "verify", "--plan", pin, "--evidence", "f" * 64, "--finding", "0")
    assert status != 0
    before = set(Path(".bettong-" + pin).rglob("*"))
    Path("reports.csv").write_text("group,total\nA,999\n")
    calls.clear()
    status, _ = invoke(capsys, "investigate", "--plan", pin, "--verify", "--handoff")
    assert status != 0 and not calls
    assert set(Path(".bettong-" + pin).rglob("*")) == before


def test_failed_fresh_replay_never_publishes_handoff(case, monkeypatch, capsys):
    pin, calls = case

    def reject_replay(command, seconds, questions):
        calls.append(questions)
        return [len(calls) == 1] * len(questions)

    from bettong import reconcile_handoff

    monkeypatch.setattr(reconcile_rules, "check_lines", reject_replay)
    monkeypatch.setattr(reconcile_handoff, "report", lambda *_: pytest.fail("published before replay"))
    status, envelope = invoke(capsys, "investigate", "--plan", pin, "--verify", "--handoff")
    assert status != 0 and len(calls) == 2
    assert not envelope.get("data", {}).get("report")
    assert not list(Path(".bettong-" + pin).rglob("*.txt"))


def test_suite_findings_preserve_job_order_and_unknowns(case, capsys):
    _, calls = case
    for name in ("first", "second"):
        Path(name).mkdir()
        for filename in ("widgets.csv", "reports.csv"):
            (Path(name) / filename).write_bytes(Path(filename).read_bytes())
    suite = {
        "profile": "suite",
        "shared": {"base": SPEC},
        "jobs": [{"dir": name, "use": "base", "spec": {}} for name in ("first", "second")],
    }
    Path("reconcile.json").write_text(json.dumps(suite))
    data = frozen(capsys)
    record = json.loads(private_file(data["freeze"], data["plan"]).read_text())
    assert record["declaration"] == suite and len(record["bindings"]) == 2 and not calls
    pin = data["plan"]
    status, envelope = invoke(capsys, "investigate", "--plan", pin, "--verify", "--handoff", "--details")
    assert status == 0 and len(calls) == 4
    data = envelope["data"]
    assert "UNKNOWN" in private_file(data["report"], pin).read_text()
    observed = []
    for index in range(6):
        status, envelope = invoke(
            capsys, "verify", "--plan", pin, "--evidence", data["evidence"], "--finding", str(index)
        )
        assert status == 0
        f = envelope["data"]["finding"]
        observed.append((f["job"], f["group"], f["verdict"]))
    assert observed == [
        (j, g, v) for j in (0, 1) for g, v in (("A", "SAT"), ("B", "UNSAT"), ("C", "UNKNOWN"))
    ]
    assert len(calls) == 16


def test_finding_rejects_resealed_tampered_evidence(case, capsys):
    pin, calls = case
    status, envelope = invoke(capsys, "investigate", "--plan", pin, "--verify")
    assert status == 0
    evidence = envelope["data"]["evidence"]
    root = Path.cwd() / (".bettong-" + pin)
    raw = reconcile._asset(root / evidence, evidence)
    raw["results"]["B"]["difference"] = "0"
    forged = reconcile._save(root, raw)
    calls.clear()
    status, _ = invoke(capsys, "verify", "--plan", pin, "--evidence", forged, "--finding", "1")
    assert status != 0
    status, result = invoke(capsys, "verify", "--plan", pin, "--evidence", evidence, "--finding", "1")
    assert status == 0 and result["data"]["finding"]["verdict"] == "UNSAT" and calls


def test_private_receipts_reject_modified_report_and_redirected_store(case, capsys, tmp_path):
    pin, _ = case
    command = ("investigate", "--plan", pin, "--verify", "--handoff")
    status, envelope = invoke(capsys, *command)
    assert status == 0
    report = private_file(envelope["data"]["report"], pin)
    report.write_text("changed")
    assert invoke(capsys, *command)[0] != 0
    root = Path(".bettong-" + pin)
    root.rename("preserved")
    root.symlink_to(tmp_path / "preserved", target_is_directory=True)
    assert invoke(capsys, "plan", "--freeze")[0] != 0
    assert report.read_text() == "changed"


def test_private_summary_and_diagnostic_gate(case, capsys, monkeypatch):
    from bettong import reconcile_crosscheck

    pin, calls = case
    args = ("investigate", "--plan", pin, "--verify", "--handoff", "--summary")

    def disagree(*_):
        raise ValueError("private diagnostic detail")

    with monkeypatch.context() as m:
        m.setattr(reconcile_crosscheck, "check", disagree)
        status, result = invoke(capsys, *args)
        assert status != 0 and "private diagnostic detail" not in json.dumps(result)
        assert not list(Path(".bettong-" + pin).rglob("raw/*"))
    status, result = invoke(capsys, *args)
    assert status == 0 and len(calls) == 4
    data = result["data"]
    assert data["verified"] == 2 and data["local_crosscheck"] == "matched"
    assert data["independent_review"] == data["qualification"] == "pending"
    assert data["verdicts"] == {"SAT": 1, "UNSAT": 1, "UNKNOWN": 1}
    assert data["preview"][1]["difference"] == "-1"
    assert data["preview"][2]["duplicates"] == ["01"]
    assert data["omitted_entries"] == 0 and data["jobs_total"] == 1
    assert invoke(capsys, *args, "--details")[0] != 0
    assert invoke(capsys, *args[:-2], "--summary")[0] != 0


def test_bounded_summary_counts_every_finding(case):
    from bettong.reconcile_handoff import summary

    result = {
        "mode": "replayed",
        "plan": "p",
        "evidence": "e",
        "qualification": "pending",
        "independent_review": "pending",
        "groups": {
            str(i): {"verdict": "UNKNOWN", "proof": "inapplicable", "missing": ["x" * 128] * 256}
            for i in range(32)
        },
    }
    data = summary(result)
    assert data["omitted_entries"] == 32
    assert data["verdicts"] == {"UNKNOWN": 32} and not data["preview"]
