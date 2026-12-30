"""Synthetic threshold census controls and replay cases."""

import json
from pathlib import Path

import pytest

from bettong import reconcile, reconcile_rules
from bettong.canonical import file_sha256
from bettong.errors import BettongError


@pytest.fixture
def case(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    spec = {
        "profile": "threshold-census",
        "basis": "Declared exact synthetic census.",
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
    Path("reconcile.json").write_text(json.dumps(spec))
    Path("control.txt").write_text("4\n")
    Path("source.csv").write_text(
        "id,category,amount,time,label\n"
        "A,9.999999,0,2025-01-01T00:00:00Z,yes\n"
        "B,10,1.25,2025-01-31T23:59:59Z,yes\n"
        "C,10.000001,2.50,2025-01-15T00:00:00Z,yes\n"
        "D,,0,2025-01-15T00:00:00Z,yes\n"
    )
    checker = Path(__file__)
    monkeypatch.setattr(reconcile, "_environment", lambda: ({"checker": file_sha256(checker)}, checker))
    calls = []

    def accept(command, seconds, questions):
        calls.append(questions)
        return [True] * len(questions)

    monkeypatch.setattr(reconcile_rules, "check_lines", accept)
    return spec, calls


def write_spec(spec):
    Path("reconcile.json").write_text(json.dumps(spec))


def refused(code, command, **options):
    with pytest.raises(BettongError) as error:
        reconcile.run(command, **options)
    assert error.value.code == code


def investigate():
    pin = reconcile.run("plan")["plan"]
    return pin, reconcile.run("investigate", plan=pin, details=True)


@pytest.mark.parametrize(
    "field,value",
    [
        ("control", "-1"),
        ("control", "1.0"),
        ("threshold", "1e2"),
        ("threshold", "0.0000001"),
        ("minimum", "NaN"),
        ("from", "2025-01-01"),
        ("through", "2024-12-31T23:59:59Z"),
        ("id", "amount"),
        ("basis", ""),
    ],
)
def test_invalid_declarations_are_refused(case, field, value):
    spec, calls = case
    spec[field] = value
    write_spec(spec)
    refused("population_required" if field == "basis" else "reconciliation_invalid", "plan")
    assert not calls


def test_drift_and_resealed_evidence_refused(case):
    pin, result = investigate()
    root = Path.cwd() / (".bettong-" + pin)
    evidence = reconcile._asset(root / result["evidence"], result["evidence"])
    evidence["plan"] = "0" * 64
    forged = reconcile._save(root, evidence)
    refused("reconciliation_mismatch", "verify", plan=pin, evidence=forged)
    Path("source.csv").write_text(Path("source.csv").read_text().replace("A,9.999999", "A,9"))
    refused("reconciliation_mismatch", "verify", plan=pin, evidence=result["evidence"])


def test_checker_rejection_cannot_claim_proof(case, monkeypatch):
    pin = reconcile.run("plan")["plan"]
    result = reconcile.run("investigate", plan=pin)
    monkeypatch.setattr(
        reconcile_rules, "check_lines", lambda command, seconds, questions: [False] * len(questions)
    )
    refused("reconciliation_unverified", "investigate", plan=pin)
    refused("reconciliation_unverified", "verify", plan=pin, evidence=result["evidence"])


def test_exact_boundaries_partition_proofs_and_replay(case):
    _, calls = case
    pin, result = investigate()
    assert result["gaps"] == 0
    assert result["count"] == 4 and result["sum"] == "15/4"
    assert result["population"]["verdict"] == "SAT"
    assert result["total_sum_proof"]["proof"] == "accepted"
    assert result["partition_count_proof"]["proof"] == "accepted"
    buckets = result["buckets"]
    assert (buckets["below"]["count"], buckets["below"]["sum"]) == (1, "0")
    assert (buckets["at_or_above"]["count"], buckets["at_or_above"]["sum"]) == (2, "15/4")
    assert (buckets["empty"]["count"], buckets["empty"]["sum"]) == (1, "0")
    assert sum(bucket["count"] for bucket in buckets.values()) == result["count"]
    assert all(bucket["count_proof"]["proof"] == "accepted" for bucket in buckets.values())
    assert all(bucket["sum_proof"]["proof"] == "accepted" for bucket in buckets.values())
    assert len(calls) == 1 and len(calls[0]) >= 9
    assert "proof_execution" not in result
    assert [r["id"] for r in result["rows"] if r["selected"]] == ["A", "B", "C", "D"]
    replay = reconcile.run("verify", plan=pin, evidence=result["evidence"], details=True)
    assert replay["proof_execution"] == "fresh" and len(calls) == 2
    assert replay["evidence"] == result["evidence"] and replay["qualification"] == "pending"
    assert replay["rows"] == result["rows"] and replay["buckets"] == buckets


@pytest.mark.parametrize("mutation", ["duplicate", "blank_id", "bad_metric", "bad_category", "bad_time"])
def test_invalid_occurrences_block_decisive_census(case, mutation):
    text = Path("source.csv").read_text()
    if mutation == "duplicate":
        text = text.replace("B,10,", "A,10,")
    elif mutation == "blank_id":
        text = text.replace("B,10,", ",10,")
    elif mutation == "bad_metric":
        text = text.replace("B,10,1.25,", "B,10,1e2,")
    elif mutation == "bad_category":
        text = text.replace("B,10,1.25,", "B,ten,1.25,")
    else:
        text = text.replace("2025-01-31T23:59:59Z", "2025-02-30T00:00:00Z")
    Path("source.csv").write_text(text)
    pin, result = investigate()
    assert result["gaps"] >= 1
    assert any(row["gaps"] for row in result["rows"])
    assert result["population"]["verdict"] == "UNKNOWN"
    assert result["population"]["proof"] == "inapplicable"
    assert all(b["sum_proof"]["proof"] == "inapplicable" for b in result["buckets"].values())
    replay = reconcile.run("verify", plan=pin, evidence=result["evidence"])
    assert "proof_execution" not in replay


def test_wrong_independent_control_is_unsat(case):
    Path("control.txt").write_text("5\n")
    _, result = investigate()
    assert result["population"]["verdict"] == "UNSAT"
    assert result["population"]["proof"] == "accepted"


def test_empty_bucket_is_explicitly_inapplicable(case):
    spec, _ = case
    spec["threshold"] = "100"
    write_spec(spec)
    _, result = investigate()
    empty = result["buckets"]["at_or_above"]
    assert empty["count"] == 0 and empty["sum"] == "0"
    assert empty["sum_proof"]["proof"] == "inapplicable"
    assert empty["count_proof"]["proof"] == "inapplicable"


@pytest.mark.parametrize("size", [0, 257])
def test_row_limit_refuses_before_proof(case, size):
    _, calls = case
    rows = "".join(f"id{i},1,1,2025-01-01T00:00:00Z,yes\n" for i in range(size))
    Path("source.csv").write_text("id,category,amount,time,label\n" + rows)
    pin = reconcile.run("plan")["plan"]
    refused("reconciliation_invalid", "investigate", plan=pin)
    assert not calls


@pytest.mark.parametrize(
    "replacement,reason",
    [
        ("B,10,1.25,2025-01-31T23:59:59Z,YES", "label_mismatch"),
        ("B,10,1.25,2025-02-01T00:00:00Z,yes", "timestamp_outside_window"),
        ("B,10,1.25,2024-12-31T23:59:59Z,yes", "timestamp_outside_window"),
        ("B,10,-0.000001,2025-01-31T23:59:59Z,yes", "metric_below_minimum"),
        ("   ,10,1.25,2025-01-31T23:59:59Z,yes", "missing_id"),
    ],
)
def test_out_of_scope_occurrence_is_a_gap_not_a_filter(case, replacement, reason):
    original = "B,10,1.25,2025-01-31T23:59:59Z,yes"
    Path("source.csv").write_text(Path("source.csv").read_text().replace(original, replacement))
    _, calls = case
    _, result = investigate()
    assert len(result["rows"]) == 4
    assert reason in result["rows"][1]["gaps"]
    assert result["count"] is None and result["sum"] is None
    assert result["population"]["verdict"] == "UNKNOWN"
    assert all(bucket["count"] is None and bucket["sum"] is None for bucket in result["buckets"].values())
    assert not calls


@pytest.mark.parametrize("content", [b"", b"-1", b"1.0", b" 4", b"4\n\n", b"4\r", b"4x", b"4\x00"])
def test_malformed_control_file_blocks_calculation(case, content):
    _, calls = case
    Path("control.txt").write_bytes(content)
    pin = reconcile.run("plan")["plan"]
    refused("reconciliation_invalid", "investigate", plan=pin)
    assert not calls


@pytest.mark.parametrize("content", [b"4", b"4\n", b"4\r\n"])
def test_control_file_valid_encodings_are_pinned(case, content):
    Path("control.txt").write_bytes(content)
    plan, result = investigate()
    assert result["population"]["verdict"] == "SAT"
    Path("control.txt").write_bytes(b"4\n" if content != b"4\n" else b"4")
    refused("reconciliation_mismatch", "verify", plan=plan, evidence=result["evidence"])


def test_control_alias_source_is_refused(case):
    Path("control.txt").unlink()
    import os

    os.link("source.csv", "control.txt")
    refused("reconciliation_invalid", "plan")


def test_missing_metric_is_null_in_sealed_evidence_and_replay(case):
    Path("source.csv").write_text(Path("source.csv").read_text().replace("B,10,1.25,", "B,10,,"))
    pin, result = investigate()
    root = Path.cwd() / (".bettong-" + pin)
    evidence = reconcile._asset(root / result["evidence"], result["evidence"])
    replay = reconcile.run("verify", plan=pin, evidence=result["evidence"], details=True)
    for value in (result, evidence, replay):
        assert value["count"] is None and value["sum"] is None
        assert all(b["count"] is None and b["sum"] is None for b in value["buckets"].values())


@pytest.mark.parametrize(
    "options", [{"checkpoint_only": True}, {"resume": "x"}, {"retry": "x"}, {"directory": "old"}]
)
def test_unsupported_recovery_options_refused(case, options):
    refused("reconciliation_invalid", "investigate", plan=reconcile.run("plan")["plan"], **options)


def test_deadline_exhaustion_refuses(case, monkeypatch):
    from types import SimpleNamespace

    from bettong import reconcile_census

    times = iter([0.0, 121.0])
    monkeypatch.setattr(reconcile_census, "time", SimpleNamespace(monotonic=lambda: next(times)))
    refused("budget_exceeded", "investigate", plan=reconcile.run("plan")["plan"])


def test_plan_discloses_execution_policy(case):
    plan = reconcile.run("plan")
    assert plan["selection"] == "check every decisive result"
    assert plan["checker"] == file_sha256(Path(__file__))
    assert plan["solver_required"] is False
    assert isinstance(plan["z3_available"], bool)
    assert plan["limits"]["calculation_seconds"] == 120


def test_report_includes_population_buckets_and_row_locations(case):
    from bettong.reconcile_handoff import finding, freeze
    from bettong.reconcile_suite import investigate_verified

    pin = freeze(False)["plan"]
    handoff = investigate_verified(pin, True, handoff=True)
    assert handoff["findings"] == 8
    item = finding(pin, handoff["evidence"], "4")["finding"]
    assert item["source_row"]["row"] == 2 and item["source_row"]["id"] == "A"
    assert '"bucket": "below"' in Path(handoff["report"]["path"]).read_text()


def test_replayed_census_handoff(case):
    from bettong.reconcile_suite import investigate_verified

    summary = investigate_verified(reconcile.run("plan")["plan"], False, handoff=True, summary=True)
    assert summary["verified"] == 9 and summary["verdicts"] == {"SAT": 9}
    assert len(summary["preview"]) == 4
    assert summary["preview"][0]["sum"] == "15/4"


@pytest.mark.parametrize("line", [1, 4])
def test_private_census_handoff_keeps_inconclusive_results_in_any_order(case, line):
    from bettong.reconcile_suite import investigate_verified

    source = Path("source.csv")
    lines = source.read_text().splitlines()
    lines[line] = lines[line].replace(",yes", ",no")
    source.write_text("\n".join(lines) + "\n")
    summary = investigate_verified(reconcile.run("plan")["plan"], False, handoff=True, summary=True)
    assert summary["verified"] == 0 and summary["verdicts"] == {"UNKNOWN": 9}
    assert summary["preview"][-1]["row"] == line + 1
    assert summary["preview"][-1]["gaps"] == ["label_mismatch"]
    assert all(item["sum"] is None for item in summary["preview"] if "bucket" in item)
