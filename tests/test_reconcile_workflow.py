"""Recovery and external-pin checks for the trusted reconciliation workflow."""

import json
from pathlib import Path

import pytest
from hypothesis import HealthCheck, example, given, settings
from hypothesis import strategies as st

from bettong import reconcile, reconcile_rules
from bettong import reconcile_workflow as workflow
from bettong.canonical import file_sha256
from bettong.cli import main
from bettong.errors import BettongError, BlockedError

SPEC = {
    "records": "widgets.csv",
    "reports": "reports.csv",
    "groups": ["A", "B", "C"],
    "ids": ["01", "02"],
    "basis": "The widget register requires both IDs and exact counts.",
}


@pytest.fixture
def case(tmp_path, monkeypatch):
    work = tmp_path / "work"
    work.mkdir()
    vault = tmp_path / "vault"
    vault.mkdir(mode=0o700)
    monkeypatch.chdir(work)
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
    return vault, calls


def test_run_status_lookup_and_fresh_resume(case):
    vault, calls = case
    result = workflow.run(vault, "one", exploratory=True)
    assert result["state"] == "handed_off" and result["proof_execution"] == "fresh"
    assert len(calls) == 2
    status = workflow.status(vault, "one")
    assert status["state"] == "handed_off" and status["mode"] == "stored receipt"
    assert result["lookup"] == "bettong lookup --vault DIR --ref one --finding N"
    item = workflow.lookup(vault, "one", ordinal=1)
    assert item["mode"] == "existing evidence"
    assert item["findings"][0]["finding"]["verdict"] == "UNSAT"
    assert len(calls) == 2
    resumed = workflow.run(vault, "one", exploratory=True, resume=True)
    assert resumed["evidence"] == result["evidence"]
    assert resumed["report"]["sha256"] == result["report"]["sha256"]
    assert len(calls) == 3
    with pytest.raises(BettongError) as exc:
        workflow.run(vault, "one", exploratory=True)
    assert exc.value.code == "reference_exists"


@pytest.mark.parametrize("boundary", [1, 2, 3, 4])
@pytest.mark.parametrize("after", [False, True])
def test_restart_at_receipt_boundaries(case, monkeypatch, boundary, after):
    vault, _ = case
    original = workflow._write
    writes = 0

    def interrupted(path, data):
        nonlocal writes
        writes += 1
        if writes == boundary and not after:
            raise RuntimeError("interrupted")
        original(path, data)
        if writes == boundary and after:
            raise RuntimeError("interrupted")

    monkeypatch.setattr(workflow, "_write", interrupted)
    with pytest.raises(RuntimeError):
        workflow.run(vault, "one", exploratory=True)
    monkeypatch.setattr(workflow, "_write", original)
    exists = (vault / "one.json").exists()
    result = workflow.run(vault, "one", exploratory=True, resume=exists)
    again = workflow.run(vault, "one", exploratory=True, resume=True)
    assert result["state"] == again["state"] == "handed_off"
    assert result["evidence"] == again["evidence"]
    assert result["report"]["sha256"] == again["report"]["sha256"]


@pytest.mark.parametrize("stage", ["investigate", "verify", "handoff"])
def test_revoked_authority_retains_verified_state(case, stage):
    vault, calls = case

    def authorize(current, plan, frozen):
        if current == stage:
            raise BlockedError("revoked", code="revoked")

    with pytest.raises(BettongError) as exc:
        workflow.run(vault, "one", exploratory=True, authorize=authorize)
    assert exc.value.code == "revoked"
    state = workflow.status(vault, "one")
    assert state["blocked"] == "revoked"
    assert state["state"] == {"investigate": "frozen", "verify": "investigated", "handoff": "replayed"}[stage]
    before = len(calls)
    with pytest.raises(BettongError):
        workflow.run(vault, "one", exploratory=True, resume=True, authorize=authorize)
    assert len(calls) == before + (1 if stage == "handoff" else 0)
    assert workflow.run(vault, "one", exploratory=True, resume=True)["state"] == "handed_off"


@pytest.mark.parametrize("change", ["source", "receipt", "freeze", "links"])
def test_changed_pins_block_before_checker(case, change):
    vault, calls = case
    workflow.run(vault, "one", exploratory=True)
    state = workflow.status(vault, "one")
    if change == "source":
        Path("widgets.csv").write_text("group,id,amount\nA,01,999\n")
    elif change == "links":
        links = json.loads((vault / "one.json").read_bytes())["record"]["links"]
        (Path(".bettong-" + state["plan"]) / links / "assets" / (links + ".json")).unlink()
    elif change == "receipt":
        (vault / "one.json").write_text("{}")
    else:
        root = Path(".bettong-" + state["plan"])
        path = root / state["freeze"] / "assets" / (state["freeze"] + ".json")
        path.unlink()
    calls.clear()
    with pytest.raises(BettongError):
        workflow.run(vault, "one", exploratory=True, resume=True)
    if change != "receipt":
        receipt = workflow.status(vault, "one")
        assert receipt["blocked"] and "blocker" in receipt["next_action"]
    assert not calls


def test_cli_run_and_status(case, capsys):
    vault, calls = case
    assert main(["run", "--exploratory", "--vault", str(vault), "--ref", "cli"]) == 0
    result = json.loads(capsys.readouterr().out)["data"]
    assert result["state"] == "handed_off" and len(calls) == 2
    assert main(["run", "--exploratory", "--vault", str(vault), "--ref", "cli", "--resume"]) == 0
    assert json.loads(capsys.readouterr().out)["data"]["evidence"] == result["evidence"]
    assert len(calls) == 3


def suite(count):
    for i in range(count):
        folder = Path(f"job{i}")
        folder.mkdir()
        for name in ("widgets.csv", "reports.csv"):
            (folder / name).write_bytes(Path(name).read_bytes())
    Path("reconcile.json").write_text(
        json.dumps(
            {
                "profile": "suite",
                "shared": {"base": SPEC},
                "jobs": [{"dir": f"job{i}", "use": "base", "spec": {}} for i in range(count)],
            }
        )
    )


def test_eight_job_lookup_and_invalid_selectors_never_run_checker(case, monkeypatch):
    vault, calls = case
    suite(8)
    result = workflow.run(vault, "eight", exploratory=True)
    assert result["state"] == "handed_off" and len(calls) == 16
    calls.clear()
    monkeypatch.setattr(reconcile, "_asset", lambda *_: pytest.fail("unrelated asset read"))
    receipt = json.loads((vault / "eight.json").read_bytes())["record"]
    assert isinstance(receipt["obligations"], str)
    assert "entries" not in receipt["identity"]["manifest"]
    blocks = receipt["identity"]["blocks"]
    assert len(blocks) == 8
    original = workflow.reconcile_index.loads_strict
    visited = []

    def observe(payload):
        parsed = original(payload)
        if isinstance(parsed, list):
            visited.extend(entry["job"] for entry in parsed)
        return parsed

    monkeypatch.setattr(workflow.reconcile_index, "loads_strict", observe)
    item = workflow.lookup(vault, "eight", job=7, ordinal=22)
    assert visited == [7, 7, 7]
    visited.clear()
    across = workflow.lookup(vault, "eight", offset=11, limit=2)
    assert [entry["ordinal"] for entry in across["findings"]] == [17, 19]
    assert set(visited) == {5, 6}
    assert item["findings"][0]["finding"]["verdict"] == "UNSAT"
    assert item["findings"][0]["finding"]["job"] == 7
    page = workflow.lookup(vault, "eight", job=7, offset=0, limit=1)
    assert len(page["findings"]) == 1 and page["findings"][0]["ordinal"] == 22
    for selectors in ({"job": 6, "ordinal": 22}, {"ordinal": 24}, {"limit": 0}, {"job": -1}):
        with pytest.raises(BettongError) as exc:
            workflow.lookup(vault, "eight", **selectors)
        assert exc.value.code == "reconciliation_invalid"
    assert not calls
    Path(result["report"]["path"]).write_text("altered")
    with pytest.raises(BettongError) as exc:
        workflow.lookup(vault, "eight", job=7, ordinal=22)
    assert exc.value.code == "reconciliation_mismatch" and not calls


def test_suite_failure_between_children_does_not_commit_partial_investigation(case, monkeypatch):
    vault, calls = case
    suite(2)
    accept = reconcile_rules.check_lines

    def fail_second(command, seconds, questions):
        if calls:
            raise BlockedError("interrupted", code="interrupted")
        return accept(command, seconds, questions)

    monkeypatch.setattr(reconcile_rules, "check_lines", fail_second)
    with pytest.raises(BettongError) as exc:
        workflow.run(vault, "mixed", exploratory=True)
    assert exc.value.code == "interrupted"
    assert workflow.status(vault, "mixed")["state"] == "frozen"
    monkeypatch.setattr(reconcile_rules, "check_lines", accept)
    result = workflow.run(vault, "mixed", exploratory=True, resume=True)
    assert result["state"] == "handed_off"
    assert workflow.lookup(vault, "mixed", job=1, ordinal=4)["findings"][0]["finding"]["verdict"] == "UNSAT"


@settings(max_examples=10, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(st.lists(st.sampled_from(["investigate", "verify", "handoff"]), max_size=4))
@example(stages=["investigate", "verify", "handoff", "handoff"])
@example(stages=["verify", "investigate", "verify"])
def test_retry_sequences_preserve_evidence(case, stages):
    vault, _ = case
    # Each example gets a fresh reference, while sharing only immutable inputs and assets.
    ref = f"seq{len(list(vault.glob('seq*.json')))}"
    started = False
    for denied in stages:

        def authorize(stage, plan, frozen, *, denied=denied):
            if stage == denied:
                raise BlockedError("revoked", code="revoked")

        try:
            workflow.run(vault, ref, exploratory=True, resume=started, authorize=authorize)
        except BettongError as exc:
            assert exc.code == "revoked"
        started = True
    first = workflow.run(vault, ref, exploratory=True, resume=started)
    again = workflow.run(vault, ref, exploratory=True, resume=True)
    assert first["evidence"] == again["evidence"]
    assert first["report"]["sha256"] == again["report"]["sha256"]
    assert workflow.lookup(vault, ref, ordinal=1)["findings"][0]["finding"]["verdict"] == "UNSAT"


def test_scope_required_by_default(case, capsys):
    vault, calls = case
    assert main(["run", "--vault", str(vault), "--ref", "protected"]) == 3
    assert json.loads(capsys.readouterr().out)["errors"][0]["code"] == "scope_required"
    assert not calls and not list(vault.iterdir())
