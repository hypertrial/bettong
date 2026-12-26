"""Selection must be reproducible from checked individual evidence records."""

import json
from copy import deepcopy

import pytest
from test_declared import LOGS, SEEN, TAG, TANK, TWO, flows, linear

from bettong.contracts import reading_bases
from bettong.review import select_entries


def contract(*, lab=False, exact=False):
    if lab:
        claim = deepcopy(SEEN)
        claim["checker_files"] = [{"path": "checker.py", "sha256": "a" * 64}]
        tables = [TANK, LOGS, TAG]
    elif exact:
        claim = linear(flows("first", "1/2", {"constant": "0"}), flows("second", "1", {"constant": "0"}))
        tables = [TANK, LOGS]
    else:
        claim, tables = deepcopy(TWO), [TANK, LOGS]
    return {"claims": [claim], "tables": deepcopy(tables), "documents": [], "content_sha256": "a" * 64}


def record(n, *, claim="total", reason=None, lab=False, late=False, gap=False):
    unit = f"widget-{n:05d}"
    source_hash = "b" * 64

    def row(ref, values):
        return {"ref": ref, "source_sha256": source_hash, "values": values}

    rows = {
        "tank": [row(f"{unit} tank", {"total": "9.0"})],
        "logs": [row(f"{unit} log", {"n": "0", "rate": "-999" if gap else str(n + 1)})],
    }
    if lab:
        rows["tag"] = [row(f"{unit} tag", {"level": "1"})]
    readings = [
        {
            "id": "half-hours",
            "result": "fails",
            "reason": "",
            "certificate": None,
            "wider": {
                "result": "fits"
                if reason == "fits_wider"
                else "undecided"
                if reason == "wider_undecided"
                else "fails",
                "reason": "",
                "certificate": None,
            },
        },
        {
            "id": "whole-hours",
            "result": "fits" if late else "fails",
            "reason": "",
            "certificate": None,
            "wider": {"result": "fails", "reason": "", "certificate": None},
        },
    ]
    if reason == "assumed_exact":
        readings[0]["id"], readings[1]["id"] = "first", "second"
    payload = json.dumps(
        {"verdict": "UNSAT", "reason": "", "review": [reason] if reason else [], "readings": readings},
        sort_keys=True,
        separators=(",", ":"),
    )
    return {
        "schema": "bettong.evidence/6",
        "digest": "c" * 64,
        "investigation": "widgets",
        "contract": {"version": 1, "content_sha256": "a" * 64},
        "source": {
            "id": "widgets",
            "url": "https://widgets.example/data",
            "sha256": source_hash,
            "ref": unit,
        },
        "subject": {"ref": unit, "grain": {"claim_id": claim}},
        "reported": {"tank.total": "9"},
        "recomputed": {},
        "verdict": "UNSAT",
        "subclaims": [],
        "assumptions": [],
        "derivation": {"kind": "exact" if lab else "declared", "payload_ref": "d" * 64, "payload": payload},
        "rows": rows,
        "late": ["whole-hours"] if late else [],
        "dropped": [],
        "with_late": "SAT" if late else "UNSAT",
    }


def select(c, records):
    # A generator catches implementations that iterate over the input more than once.
    return select_entries(c, (item for item in records))


def reason_entries(entries, reason):
    return [entry for entry in entries if entry["reason"] == reason]


@pytest.mark.parametrize(("count", "singles", "groups"), [(100, 100, 0), (101, 20, 1), (5000, 20, 1)])
def test_group_threshold_and_full_membership(count, singles, groups):
    entries = select(contract(), [record(i, reason="fits_wider") for i in range(count)])
    found = reason_entries(entries, "fits_wider")
    individual = [e for e in found if e["group"] == 0]
    grouped = [e for e in found if e["group"] != 0]
    assert len(individual) == singles
    assert len(grouped) == groups
    assert all(e["unit"] is not None and e["rows"] is not None and e["members"] is None for e in individual)
    for group in grouped:
        assert group["group"] == count
        assert group["unit"] is None and group["rows"] is None
        assert len(group["members"]) == 64


def test_group_digest_commits_unsampled_members():
    c = contract()
    records = [record(i, reason="fits_wider") for i in range(101)]
    before = reason_entries(select(c, records), "fits_wider")
    picked = {e["unit"] for e in before if e["group"] == 0}
    unsampled = next(r for r in records if r["subject"]["ref"] not in picked)
    changed = deepcopy(records)
    at = records.index(unsampled)
    changed[at]["rows"]["tank"][0]["values"]["total"] = "10.0"
    after = reason_entries(select(c, changed), "fits_wider")
    assert next(e for e in before if e["group"])["members"] != next(e for e in after if e["group"])["members"]


def test_selection_ignores_order_and_description_but_is_sensitive_to_row_text():
    c = contract()
    records = [record(i) for i in range(80)]
    expected = select(c, records)
    assert len(reason_entries(expected, "sample")) == 20
    altered = deepcopy(c)
    altered["content_sha256"] = "f" * 64
    altered["claims"][0]["description"] = "different explanation"
    assert select(altered, reversed(records)) == expected
    first = select(c, [records[0]])[0]
    changed = deepcopy(records[0])
    changed["rows"]["tank"][0]["values"]["total"] = "9.00"
    second = select(c, [changed])[0]
    assert first["entry"] != second["entry"]
    assert first["rows"] != second["rows"]


def test_raw_references_and_source_hashes_are_not_row_text():
    c = contract()
    original = record(1, reason="fits_wider")
    changed = deepcopy(original)
    changed["source"]["sha256"] = "e" * 64
    changed["source"]["ref"] = "another download"
    for rows in changed["rows"].values():
        for row in rows:
            row["ref"] = "another row reference"
            row["source_sha256"] = "e" * 64
    assert select(c, [original]) == select(c, [changed])
    for entry in select(c, [original]):
        assert set(entry) == {"entry", "reason", "claim", "bases", "unit", "rows", "group", "members"}
        assert entry["bases"] == sorted(entry["bases"])
        assert isinstance(entry["rows"], str)
        assert "9.0" not in json.dumps(entry)


def test_overlapping_reasons_are_independent_and_late_and_gaps_count():
    c = contract()
    combined = record(0, reason="fits_wider", late=True, gap=True)
    entries = select(c, [combined])
    assert {e["reason"] for e in entries} >= {"fits_wider", "late_fits", "with_gaps"}
    assert len({e["entry"] for e in entries}) == len(entries)
    assert all(e["unit"] == combined["subject"]["ref"] for e in entries)


def test_assumed_exact_is_one_entry_per_reading_not_per_unit():
    c = contract(exact=True)
    entries = select(c, [record(i, reason="assumed_exact") for i in range(30)])
    exact = reason_entries(entries, "assumed_exact")
    bases = reading_bases(c)["total"]
    assert len(exact) == 2
    assert {tuple(e["bases"]) for e in exact} == {(bases["first"],), (bases["second"],)}
    assert all(e["unit"] is None and e["rows"] is None and e["group"] == 0 for e in exact)


def test_lab_and_noncontradictions():
    c = contract(lab=True)
    records = [record(i, claim="seen", lab=True) for i in range(45)]
    for verdict in ("SAT", "UNKNOWN", "UNAVAILABLE"):
        other = record(len(records), claim="seen", lab=True)
        other["verdict"] = verdict
        records.append(other)
    entries = select(c, records)
    assert len(entries) == 20
    assert {e["reason"] for e in entries} == {"sample"}
    assert all(
        e["claim"] == "seen" and e["unit"] not in {r["subject"]["ref"] for r in records[-3:]} for e in entries
    )
    assert all(e["bases"] == [reading_bases(c)["seen"]["lab"]] for e in entries)


def test_late_fit_identity_and_ranking_include_the_fitting_basis():
    c = contract()
    item = record(0, late=True)
    before = reason_entries(select(c, [item]), "late_fits")[0]
    bases = reading_bases(c)["total"]
    assert before["bases"] == sorted(bases.values())
    changed = deepcopy(c)
    changed["claims"][0]["readings"][1] = flows("whole-hours", "3/4")
    after = reason_entries(select(changed, [item]), "late_fits")[0]
    assert before["entry"] != after["entry"]
    assert reading_bases(changed)["total"]["whole-hours"] in after["bases"]
