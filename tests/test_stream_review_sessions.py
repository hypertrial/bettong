"""Review sessions retain their qualified inputs and ordered ledger history."""

import copy
import time

import pytest
from test_stream_review import hourly, make_case
from test_stream_review import review_contract as review_contract

from bettong import stream_audit, stream_selection
from bettong.errors import ValidationError


def event(phase, status="ok"):
    return {"phase": phase, "status": status}


@pytest.mark.parametrize(
    ("history", "allowed"),
    [
        ([], False),
        ([event("build_audit_report")], False),
        ([event("build_audit_report"), event("qualify_investigation")], True),
        (
            [
                event("build_audit_report", "failed"),
                event("build_audit_report"),
                event("qualify_investigation", "failed"),
                event("qualify_investigation"),
            ],
            True,
        ),
        (
            [
                event("build_audit_report"),
                event("qualify_investigation"),
                event("review_sheets", "failed"),
                event("review_contradictions", "failed"),
                event("review_contradictions"),
            ],
            True,
        ),
        ([event("build_audit_report", "failed"), event("qualify_investigation")], False),
        ([event("build_audit_report"), event("qualify_investigation", "failed")], False),
        (
            [
                event("build_audit_report"),
                event("qualify_investigation"),
                event("build_publication_candidate"),
            ],
            False,
        ),
        ([event("build_audit_report"), event("qualify_investigation"), event("correction")], False),
        (
            [
                event("build_audit_report"),
                event("qualify_investigation"),
                event("review_sheets"),
                event("qualify_investigation"),
            ],
            False,
        ),
        ([event("build_audit_report"), event("qualify_investigation"), event("unrelated")], False),
    ],
)
def test_review_suffix(history, allowed):
    events = [event("check_population"), *history]
    before = copy.deepcopy(events)
    assert stream_audit.review_suffix(events, 1) is allowed
    assert events == before


@pytest.fixture
def selection(tmp_path, review_contract):
    specs = [(f"u{i:04}/day", "1.0", "1.2", hourly(True)) for i in range(101)]
    directory, artifact, result, _ = make_case(tmp_path, specs)
    selected = stream_selection.Selection(
        review_contract, tmp_path / "selection.db", 101, time.monotonic() + 30
    )
    try:
        selected.part(directory, artifact, result)
        yield selected
    finally:
        selected.close()


def test_selected_records_include_complete_rows_and_deduplicate_overlaps(selection):
    entries = selection.entries()
    assert any(entry["group"] == 101 for entry in entries)
    rows = selection.selected_records(entries)
    pairs = [(row["subject"]["grain"]["claim_id"], row["subject"]["ref"]) for row in rows]
    expected = {(entry["claim"], entry["unit"]) for entry in entries if entry["unit"] is not None}
    assert len(pairs) == len(set(pairs)) and set(pairs) == expected
    for row in rows:
        assert row["verdict"] == "UNSAT" and row["late"] == []
        assert len(row["rows"]["daily"]) == 1
        assert len(row["rows"]["hourly"]) == 24
        assert row["rows"]["daily"][0]["values"] == {"mean": "1.0", "max": "1.2"}
        assert {r["values"]["hour"] for r in row["rows"]["hourly"]} == {f"{i:02}" for i in range(24)}


@pytest.mark.parametrize("damage", ["changed", "duplicate", "missing", "unknown"])
def test_selected_records_reject_changed_or_incomplete_entry_set(selection, damage):
    entries = copy.deepcopy(selection.entries())
    if damage == "changed":
        entries[0]["reason"] = "changed"
    elif damage == "duplicate":
        entries.append(copy.deepcopy(entries[0]))
    elif damage == "missing":
        entries.pop()
    else:
        entries[0]["entry"] = "0" * 64
    with pytest.raises(ValidationError):
        selection.selected_records(entries)


def test_selected_records_reject_expired_deadline(selection):
    entries = selection.entries()
    selection.deadline = time.monotonic() - 1
    with pytest.raises(ValidationError):
        selection.selected_records(entries)
