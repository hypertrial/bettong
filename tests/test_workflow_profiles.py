"""Synthetic comparisons of manual and resumable mixed-profile handoffs."""

import copy
import json
from pathlib import Path

from test_reconcile_balance import SPEC as NESTED
from test_reconcile_balance import period
from test_reconcile_workflow import SPEC as TABLE
from test_reconcile_workflow import case  # noqa: F401

from bettong import reconcile, reconcile_balance, reconcile_rules
from bettong import reconcile_handoff as handoff
from bettong import reconcile_workflow as workflow
from bettong.canonical import file_sha256
from bettong.cli import main


def test_mixed_suite_manual_sequence_matches_one_call(tmp_path, monkeypatch):
    work, vault = tmp_path / "work", tmp_path / "vault"
    work.mkdir()
    vault.mkdir(mode=0o700)
    monkeypatch.chdir(work)
    checker = Path(__file__)
    monkeypatch.setattr(reconcile, "_environment", lambda: ({"checker": file_sha256(checker)}, checker))
    calls = []

    def accept(command, seconds, questions):
        calls.append(len(questions))
        return [True] * len(questions)

    monkeypatch.setattr(reconcile_rules, "check_lines", accept)
    monkeypatch.setattr(reconcile_balance, "check_lines", accept)
    for name in ("table", "nested", "census"):
        Path(name).mkdir()
    Path("table/widgets.csv").write_text("group,id,amount\nA,01,4\nA,02,6\nB,01,4\nB,02,5\nC,01,5\nC,01,5\n")
    Path("table/reports.csv").write_text("group,total\nA,10\nB,10\nC,10\n")
    Path("nested/source.json").write_text(
        json.dumps(
            {"studies": [{"flow": {"groups": [{"id": "A"}, {"id": "B"}], "periods": [period(a=(10, 7, 2))]}}]}
        )
    )
    Path("census/source.csv").write_text(
        "id,category,amount,time,label\nA,10,1,2025-01-01T00:00:00Z,yes\nB,9,2,2025-01-31T23:59:59Z,yes\n"
    )
    Path("census/control.txt").write_text("2\n")
    census = {
        "profile": "threshold-census",
        "basis": "Declared synthetic census.",
        "source": "source.csv",
        "control": "control.txt",
        "id": "id",
        "category": "category",
        "threshold": "10",
        "metric": "amount",
        "minimum": "0",
        "timestamp": "time",
        "from": "2025-01-01T00:00:00Z",
        "through": "2025-01-31T23:59:59Z",
        "label": "label",
        "required": "yes",
    }
    jobs = [
        {"dir": name, "spec": spec}
        for name, spec in (("table", TABLE), ("nested", copy.deepcopy(NESTED)), ("census", census))
    ]
    Path("reconcile.json").write_text(json.dumps({"profile": "suite", "jobs": jobs}))

    frozen = handoff.freeze(False)
    plan, pin = frozen["plan"], frozen["freeze"]["sha256"]
    document = handoff.record(plan)
    handoff.check_freeze(document, pin)
    first = reconcile.run("investigate", plan=plan)
    fresh = reconcile.run("verify", plan=plan, evidence=first["evidence"], details=True, for_handoff=True)
    manual = handoff.report(document, handoff.with_operands(document, fresh), required_freeze=pin)
    manual_calls = calls[:]
    calls.clear()
    automatic = workflow.run(vault, "mixed", exploratory=True)
    assert automatic["state"] == "handed_off"
    observed = automatic["completion"]["observations"]
    assert "observations" not in automatic
    assert observed == manual["observations"]
    assert observed["jobs"][0]["unknown_sum_groups"][0]["difference"] == "0"
    assert observed["jobs"][1]["parent_unit_labels"] == [
        {"locator": ["studies", 0, "flow", "units"], "expected": "people", "status": "absent"}
    ]
    assert observed["jobs"][2]["row_count_minus_control"] == "0"
    assert observed["jobs"][2]["whole_number"] is True
    assert automatic["rerun"] == "bettong run --vault DIR --ref mixed --resume --exploratory"
    assert "unverified" in automatic["completion"]["control_provenance"]
    assert "neither independent derivation" in Path(automatic["report"]["path"]).read_text()
    assert [r["index"] for r in automatic["source_rows"]] == [9, 10]
    assert automatic["completion"]["local_crosscheck"] == "matched"
    assert automatic["completion"]["unresolved_checks"] == automatic["verdicts"]["UNKNOWN"]
    page = workflow.lookup(vault, "mixed", offset=9, limit=2, all_rows=True)
    assert page["mode"] == "existing evidence"
    assert [r["ordinal"] for r in page["findings"]] == [9, 10]
    assert automatic["report_only_ranges"] == [[9, 10]]
    assert sorted(item["index"] for item in automatic["preview"]) == list(range(9))
    assert automatic["findings"] == 11 and automatic["omitted_entries"] == 0
    report = Path(automatic["report"]["path"]).read_text()
    assert "Parent units are checked only when present." in report
    assert "Item units are assumed" in report
    assert automatic["plan"] == plan and automatic["freeze"] == frozen["freeze"]
    assert automatic["evidence"] == first["evidence"]
    assert automatic["report"]["sha256"] == manual["report"]["sha256"]
    assert automatic["index"]["sha256"] == manual["index"]["sha256"]
    assert calls == manual_calls


def test_discovery_trace_includes_path_correction(case, capsys):  # noqa: F811
    vault, _ = case
    workflow.run(vault, "discovery", exploratory=True)
    Path("items.csv").write_text("group,id,amount\nA,01,4\n")
    trace = []
    for args in (
        ["--help"],
        ["capabilities", "--task", "tables"],
        ["run", "--help"],
        ["inspect", "--metadata", "missing.csv"],
        ["inspect", "--metadata", "items.csv"],
        ["inspect", "--metadata", "reports.csv"],
        ["run", "--vault", str(vault), "--ref", "discovery", "--status"],
    ):
        try:
            status = main(args)
        except SystemExit as exc:
            status = exc.code
        out, err = capsys.readouterr()
        trace.append((status, len(out.encode()) + len(err.encode()) + len(f"exit={status}\n".encode())))
    assert [entry[0] for entry in trace] == [0, 0, 0, 2, 0, 0, 0]
    assert sum(entry[1] for entry in trace) <= 3000, trace


def test_mock_profile_suite_sizes(tmp_path, monkeypatch):
    import time

    from test_reconcile_workflow import suite

    work, vault = tmp_path / "work", tmp_path / "vault"
    work.mkdir()
    vault.mkdir(mode=0o700)
    monkeypatch.chdir(work)
    Path("widgets.csv").write_text("group,id,amount\nA,01,4\nA,02,6\nB,01,4\nB,02,5\nC,01,5\nC,01,5\n")
    Path("reports.csv").write_text("group,total\nA,10\nB,10\nC,10\n")
    calls, stages, environments, reads = [], [], [], []
    checker = Path(__file__)

    def environment():
        environments.append(1)
        return {"checker": file_sha256(checker)}, checker

    def accept(command, seconds, questions):
        calls.append(len(questions))
        return [True] * len(questions)

    original_run, original_read = reconcile.run, reconcile._read

    def timed_run(command, **kwargs):
        start = time.perf_counter()
        result = original_run(command, **kwargs)
        stages.append((command, time.perf_counter() - start))
        return result

    def counted_read(path, *args, **kwargs):
        if Path(path).name in {"widgets.csv", "reports.csv"}:
            reads.append(str(path))
        return original_read(path, *args, **kwargs)

    monkeypatch.setattr(reconcile, "_environment", environment)
    monkeypatch.setattr(reconcile_rules, "check_lines", accept)
    monkeypatch.setattr(reconcile, "run", timed_run)
    monkeypatch.setattr(reconcile, "_read", counted_read)
    for count in (1, 2, 8):
        # Each run gets distinct child directories; remove only prior fixture directories.
        for path in work.glob("job*"):
            import shutil

            shutil.rmtree(path)
        suite(count)
        calls.clear()
        stages.clear()
        environments.clear()
        reads.clear()
        start = time.perf_counter()
        result = workflow.run(vault, f"suite{count}", exploratory=True)
        elapsed = time.perf_counter() - start
        print(
            f"profile jobs={count} total={elapsed:.6f} checker_batches={len(calls)} environment_checks={len(environments)} source_reads={len(reads)} stages={stages}"
        )
        assert result["state"] == "handed_off"
        assert len(calls) == 2 * count


def test_missing_parent_does_not_claim_proofs(case, monkeypatch):  # noqa: F811
    vault, calls = case
    spec = copy.deepcopy(NESTED)
    spec["source"] = "source.json"
    Path("source.json").write_text('{"studies":[]}')
    Path("reconcile.json").write_text(json.dumps(spec))
    response = workflow.run(vault, "absent", exploratory=True)
    assert response["proof_execution"] == "no_decisive_checks"
    assert response["completion"]["unresolved_relations"] == 2 * len(spec["parents"][0]["groups"])
    assert response["completion"]["unresolved_checks"] > 0
    assert response["completion"]["remaining_operator_actions"]
    assert "No decisive checks" in Path(response["report"]["path"]).read_text()
    from bettong import reconcile_suite

    manual = reconcile_suite.investigate_verified(response["plan"], False, handoff=True, summary=True)
    assert manual["proof_execution"] == "no_decisive_checks"
