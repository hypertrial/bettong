from copy import deepcopy

import pytest

from bettong import reconcile_handoff as handoff
from bettong.canonical import digest_of, sha256_hex


def table():
    binding = {"spec": {"groups": ["a"], "claim": "sum", "exports": {"records": {}}}}
    group = {
        "verdict": "UNKNOWN",
        "operands": {"records": [[3, "x", "2"], [2, "x", "4"]], "reports": [[2, "5"]]},
    }
    return {"bindings": [binding]}, {"groups": {"a": group}}


def test_table_observations_keep_duplicates_and_exact_order():
    document, fresh = table()
    entry = handoff._observations(document, fresh)["jobs"][0]
    assert entry["unknown_sum_groups"][0]["difference"] == "+1"
    assert entry["row_totals"] == {"records": 2, "reports": 1}
    assert entry["export_match"] == {"records": "matched"}
    assert entry["mapped_sequences_sha256"]["records"] == digest_of([["a", "x", "4"], ["a", "x", "2"]])
    shifted = deepcopy(fresh)
    for rows in shifted["groups"]["a"]["operands"].values():
        for row in rows:
            row[0] -= 2
    assert handoff._observations(document, shifted)["jobs"][0] == entry
    changed = deepcopy(fresh)
    changed["groups"]["a"]["operands"]["records"][0][0] = 1
    assert (
        handoff._observations(document, changed)["jobs"][0]["mapped_sequences_sha256"]
        != entry["mapped_sequences_sha256"]
    )


@pytest.mark.parametrize("bad", ["", "1.5", "hostile"])
def test_unknown_sum_never_drops_invalid_amounts(bad):
    document, fresh = table()
    fresh["groups"]["a"]["operands"]["records"][0][2] = bad
    group = handoff._observations(document, fresh)["jobs"][0]["unknown_sum_groups"][0]
    assert group["status"] == "unavailable" and group["difference"] is None


def test_ambiguous_reports_unavailable():
    document, fresh = table()
    fresh["groups"]["a"]["operands"]["reports"].append([3, "5"])
    assert handoff._observations(document, fresh)["jobs"][0]["unknown_sum_groups"][0]["difference"] is None


def test_census_checks_and_pinned_control(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    raw = b"3\n"
    (tmp_path / "control.txt").write_bytes(raw)
    document = {"bindings": [{"spec": {"control": "control.txt"}, "control": sha256_hex(raw)}]}
    fresh = {"buckets": {}, "rows": [{"metric": "1.5", "gaps": []}, {"metric": "0", "gaps": []}], "gaps": 0}
    result = handoff._observations(document, fresh)["jobs"][0]
    assert result["row_count_minus_control"] == "-1"
    assert result["whole_number"] is False and result["nonnegative"] is True
    fresh["rows"][1]["gaps"] = ["invalid_metric"]
    fresh["gaps"] = 1
    result = handoff._observations(document, fresh)["jobs"][0]
    assert result["metric_checks"] == "unavailable" and result["whole_number"] is None
    assert result["invalid_metrics"] == 1 and result["gap_free_metric_rows"] == 1
    fresh["rows"] = []
    assert handoff._observations(document, fresh)["jobs"][0]["nonnegative"] is None
    (tmp_path / "control.txt").write_bytes(b"4\n")
    with pytest.raises(ValueError):
        handoff._observations(document, fresh)


def test_report_crosscheck_failure_prevents_observations(monkeypatch):
    def fail(*args):
        raise ValueError("tamper")

    monkeypatch.setattr(handoff, "_crosscheck", fail)
    monkeypatch.setattr(handoff, "_observations", lambda *args: pytest.fail("must not observe"))
    with pytest.raises(ValueError):
        handoff.report({"plan": "p"}, {"plan": "p", "mode": "replayed"})


def test_report_observations_are_bound(monkeypatch):
    captured = {}

    def save(pin, data):
        digest = sha256_hex(data) if isinstance(data, bytes) else digest_of(data)
        captured[digest] = data
        return {"sha256": digest, "path": "private"}

    monkeypatch.setattr(handoff, "_save", save)
    monkeypatch.setattr(handoff, "_crosscheck", lambda *args: None)
    monkeypatch.setattr(handoff, "_observations", lambda *args: {"marker": "checked"})
    binding = {"spec": {"profile": "table"}}
    pin = digest_of(binding)
    document = {"plan": pin, "bindings": [binding]}
    fresh = {
        "plan": pin,
        "evidence": "e",
        "mode": "replayed",
        "replay": "replay",
        "independent_review": "pending",
        "qualification": "pending",
        "groups": {},
    }
    current = handoff.report(document, fresh)
    assert b'Observations {"marker": "checked"}' in captured[current["report"]["sha256"]]
    assert current["observations"] == {"marker": "checked"}
    monkeypatch.setattr(handoff, "_observations", lambda *args: {"marker": "changed"})
    assert handoff.report(document, fresh)["report"]["sha256"] != current["report"]["sha256"]


def test_changed_control_fails_closed_at_publication(monkeypatch):
    from bettong.errors import BettongError

    monkeypatch.setattr(handoff, "_crosscheck", lambda *args: None)

    def changed(*args):
        raise ValueError("untrusted data")

    monkeypatch.setattr(handoff, "_observations", changed)
    with pytest.raises(BettongError) as err:
        handoff.report({"plan": "p"}, {"plan": "p", "mode": "replayed"})
    assert err.value.code == "reconciliation_mismatch"


def test_sheet_observations_only_show_bound_name_and_rectangle():
    document, fresh = table()
    document["bindings"][0]["spec"]["sheets"] = {
        "records": {"name": "Widgets", "range": "A1:C3", "namespace": "private"}
    }
    labels = handoff._observations(document, fresh)["jobs"][0]["validated_inline_text_rectangles"]
    assert labels == {"records": {"sheet": "Widgets", "range": "A1:C3"}}


@pytest.mark.parametrize(
    ("parent", "status"),
    [
        (None, "parent_unavailable"),
        ({}, "absent"),
        ({"units": None}, "mismatch"),
        ({"units": "items"}, "mismatch"),
        ({"units": "people"}, "matched"),
    ],
)
def test_parent_label_status_comes_from_checked_source(tmp_path, monkeypatch, parent, status):
    import json
    from pathlib import Path

    from test_reconcile_balance import SPEC

    from bettong import reconcile, reconcile_crossbalance, reconcile_rules
    from bettong.canonical import file_sha256

    monkeypatch.chdir(tmp_path)
    checker = Path(__file__)
    monkeypatch.setattr(reconcile, "_environment", lambda: ({"checker": file_sha256(checker)}, checker))
    monkeypatch.setattr(reconcile_rules, "check_lines", lambda *a: pytest.fail("no decisive checks"))
    Path("reconcile.json").write_text(json.dumps(SPEC))
    path = Path("source.json")
    path.write_text(json.dumps({"studies": [{"flow": parent}]}))
    document = handoff.record(reconcile.run("plan")["plan"])
    first = reconcile.run("investigate", plan=document["plan"])
    fresh = reconcile.run(
        "verify", plan=document["plan"], evidence=first["evidence"], details=True, for_handoff=True
    )
    labels = handoff._crosscheck(document, fresh)
    assert labels[0] == [{"locator": ["studies", 0, "flow", "units"], "expected": "people", "status": status}]
    path.write_text("{}")
    with pytest.raises(ValueError):
        reconcile_crossbalance.check(tmp_path, document["bindings"][0], fresh)
