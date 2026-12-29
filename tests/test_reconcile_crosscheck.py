import copy

import pytest

from bettong.canonical import digest_of, sha256_hex
from bettong.reconcile_crosscheck import check


def test_table_reconstruction_and_mutations(tmp_path):
    records = b"group,id,amount\nA,x,4\nA,y,3\n"
    reports = b"group,total\nA,7\n"
    (tmp_path / "records.csv").write_bytes(records)
    (tmp_path / "reports.csv").write_bytes(reports)
    spec = {
        "groups": ["A"],
        "ids": ["x", "y"],
        "claim": "sum",
        "records": "records.csv",
        "reports": "reports.csv",
        "delimiter": ",",
        "members": {},
        "paths": {},
        "sheets": {},
        "exports": {},
        "columns": {"group": "group", "id": "id", "amount": "amount", "total": "total"},
    }
    binding = {
        "schema": "bettong.reconciliation-plan/1",
        "spec": spec,
        "sources": {"records": sha256_hex(records), "reports": sha256_hex(reports)},
        "content": {"records": sha256_hex(records), "reports": sha256_hex(reports)},
        "exports": {},
    }
    group = {
        "operands": {"records": [[2, "x", "4"], [3, "y", "3"]], "reports": [[2, "7"]]},
        "duplicates": [],
        "missing": [],
        "extra": [],
        "verdict": "SAT",
        "difference": "0",
        "recomputed": "7",
    }
    result = {"mode": "replayed", "plan": digest_of(binding), "groups": {"A": group}}
    check(tmp_path, binding, result)
    altered = copy.deepcopy(result)
    altered["groups"]["A"]["difference"] = "1"
    with pytest.raises(ValueError, match="Local reconstruction"):
        check(tmp_path, binding, altered)
    (tmp_path / "records.csv").write_bytes(records.replace(b"4", b"5"))
    with pytest.raises(ValueError, match="Local reconstruction"):
        check(tmp_path, binding, result)


def test_census_checks_partition_and_unknown(tmp_path):
    data = b"id,category,metric,time,label\na,1,2,2024-01-01T00:00:00Z,yes\n"
    control = b"1\n"
    (tmp_path / "data.csv").write_bytes(data)
    (tmp_path / "control.txt").write_bytes(control)
    spec = {
        "source": "data.csv",
        "control": "control.txt",
        "id": "id",
        "category": "category",
        "metric": "metric",
        "timestamp": "time",
        "label": "label",
        "required": "yes",
        "threshold": "2",
        "minimum": "0",
        "from": "2024-01-01T00:00:00Z",
        "through": "2024-01-02T00:00:00Z",
    }
    binding = {
        "schema": "bettong.threshold-census-plan/1",
        "spec": spec,
        "source": sha256_hex(data),
        "control": sha256_hex(control),
    }
    row = {
        "row": 2,
        "id": "a",
        "category": "1",
        "metric": "2",
        "timestamp": "2024-01-01T00:00:00Z",
        "label": "yes",
        "gaps": [],
        "selected": True,
        "bucket": "below",
    }
    result = {
        "mode": "replayed",
        "plan": digest_of(binding),
        "rows": [row],
        "gaps": 0,
        "count": 1,
        "sum": "2",
        "population": {"verdict": "SAT", "proof": "accepted", "recomputed": "1", "difference": "0"},
        "total_sum_proof": {
            "verdict": "SAT",
            "proof": "accepted",
            "recomputed": "2000000",
            "difference": "0",
        },
        "partition_count_proof": {
            "verdict": "SAT",
            "proof": "accepted",
            "recomputed": "1",
            "difference": "0",
        },
        "buckets": {
            "below": {
                "count": 1,
                "sum": "2",
                "count_proof": {"verdict": "SAT", "proof": "accepted", "recomputed": "1", "difference": "0"},
                "sum_proof": {
                    "verdict": "SAT",
                    "proof": "accepted",
                    "recomputed": "2000000",
                    "difference": "0",
                },
            },
            "at_or_above": {
                "count": 0,
                "sum": "0",
                "count_proof": {"verdict": "UNKNOWN", "proof": "inapplicable", "reason": "empty_population"},
                "sum_proof": {"verdict": "UNKNOWN", "proof": "inapplicable", "reason": "empty_population"},
            },
            "empty": {
                "count": 0,
                "sum": "0",
                "count_proof": {"verdict": "UNKNOWN", "proof": "inapplicable", "reason": "empty_population"},
                "sum_proof": {"verdict": "UNKNOWN", "proof": "inapplicable", "reason": "empty_population"},
            },
        },
    }
    check(tmp_path, binding, result)
    slots = [(key,) for key in ("population", "total_sum_proof", "partition_count_proof")]
    slots += [
        ("buckets", bucket, key)
        for bucket in ("below", "at_or_above", "empty")
        for key in ("count_proof", "sum_proof")
    ]
    for path in slots:
        for mutation in ("missing", "downgraded", "contradictory"):
            changed = copy.deepcopy(result)
            target = changed
            for key in path[:-1]:
                target = target[key]
            if mutation == "missing":
                del target[path[-1]]
            elif mutation == "downgraded":
                target[path[-1]]["proof"] = "other"
            else:
                target[path[-1]]["verdict"] = "UNSAT"
            with pytest.raises(ValueError):
                check(tmp_path, binding, changed)
    changed = copy.deepcopy(result)
    changed["buckets"]["extra"] = {}
    with pytest.raises(ValueError):
        check(tmp_path, binding, changed)
    result["buckets"]["below"]["sum"] = "3"
    with pytest.raises(ValueError):
        check(tmp_path, binding, result)


def test_revision_detects_missing_state_and_updates(tmp_path):
    contents = {
        "original": b"original",
        "restored": b"original",
        "s.csv": b"id,value\na,1\n",
        "p.csv": b"id,value\na,\n",
        "r.csv": b"id,value\na,1\n",
    }
    for name, content in contents.items():
        (tmp_path / name).write_bytes(content)
    spec = {
        "original": "original",
        "restored": "restored",
        "ids": ["a"],
        "key": "id",
        "value": "value",
        "editions": [{"source": "s.csv", "proposed": "p.csv", "repaired": "r.csv"}],
    }
    binding = {
        "schema": "bettong.keyed-revision-plan/1",
        "spec": spec,
        "original": sha256_hex(contents["original"]),
        "restored": sha256_hex(contents["restored"]),
        "sources": {k: sha256_hex(contents[k]) for k in ("s.csv", "p.csv", "r.csv")},
    }

    def table(value):
        return {
            "rows": [{"row": 2, "key": "a", "value": value}],
            "missing": [],
            "extra": [],
            "duplicates": [],
            "unknown": [] if value else ["a"],
            "mismatched": [],
            "changed_missing_state": [] if value else ["a"],
            "source_only": [],
            "table_only": [],
            "population": {
                "missing": [],
                "extra": [],
                "duplicates": [],
                "verdict": "SAT",
                "recomputed": "1",
                "difference": "0",
            },
        }

    result = {
        "mode": "replayed",
        "plan": digest_of(binding),
        "editions": [
            {"updates": [], "tables": {"source": table("1"), "proposed": table(""), "repaired": table("1")}}
        ],
    }
    check(tmp_path, binding, result)
    result["editions"][0]["tables"]["proposed"]["unknown"] = []
    with pytest.raises(ValueError):
        check(tmp_path, binding, result)


def test_real_detailed_table_replay_with_unknown(tmp_path, monkeypatch):
    import json
    from pathlib import Path

    from bettong import reconcile, reconcile_rules
    from bettong.canonical import file_sha256

    monkeypatch.chdir(tmp_path)
    Path("records.csv").write_text("group,id,amount\nA,x,4\nA,y,3\nB,x,2\nB,x,2\n")
    Path("reports.csv").write_text("group,total\nA,7\nB,4\n")
    Path("reconcile.json").write_text(
        json.dumps(
            {
                "records": "records.csv",
                "reports": "reports.csv",
                "groups": ["A", "B"],
                "ids": ["x", "y"],
                "basis": "Declared register.",
            }
        )
    )
    checker = Path(__file__)
    monkeypatch.setattr(reconcile, "_environment", lambda: ({"checker": file_sha256(checker)}, checker))
    monkeypatch.setattr(
        reconcile_rules, "check_lines", lambda command, seconds, questions: [True] * len(questions)
    )
    bindings = []
    plan = reconcile.run("plan", bindings=bindings)["plan"]
    evidence = reconcile.run("investigate", plan=plan)["evidence"]
    fresh = reconcile.run("verify", plan=plan, evidence=evidence, details=True)
    check(tmp_path, bindings[-1], fresh)
    assert fresh["groups"]["B"]["verdict"] == "UNKNOWN"
    fresh["groups"]["B"]["operands"]["records"][0][2] = "3"
    with pytest.raises(ValueError):
        check(tmp_path, bindings[-1], fresh)


@pytest.mark.parametrize("invalid_first", [False, True])
def test_census_empty_category_and_invalid_rows(tmp_path, invalid_first):
    data = b"id,category,metric,time,label\na,,2,2024-01-01T00:00:00Z,yes\nb,2,bad,2024-01-01T00:00:00Z,yes\n"
    if invalid_first:
        header, first, last = data.splitlines(keepends=True)
        data = header + last + first
    control = b"2\n"
    (tmp_path / "data.csv").write_bytes(data)
    (tmp_path / "control.txt").write_bytes(control)
    spec = {
        "source": "data.csv",
        "control": "control.txt",
        "id": "id",
        "category": "category",
        "metric": "metric",
        "timestamp": "time",
        "label": "label",
        "required": "yes",
        "threshold": "2",
        "minimum": "0",
        "from": "2024-01-01T00:00:00Z",
        "through": "2024-01-02T00:00:00Z",
    }
    binding = {
        "schema": "bettong.threshold-census-plan/1",
        "spec": spec,
        "source": sha256_hex(data),
        "control": sha256_hex(control),
    }
    rows = [
        {
            "row": 2,
            "id": "a",
            "category": "",
            "metric": "2",
            "timestamp": "2024-01-01T00:00:00Z",
            "label": "yes",
            "gaps": [],
            "selected": True,
            "bucket": "empty",
        },
        {
            "row": 3,
            "id": "b",
            "category": "2",
            "metric": "bad",
            "timestamp": "2024-01-01T00:00:00Z",
            "label": "yes",
            "gaps": ["invalid_metric"],
            "selected": None,
            "bucket": None,
        },
    ]
    if invalid_first:
        rows.reverse()
        for ordinal, row in enumerate(rows, 2):
            row["row"] = ordinal
    unknown = {"verdict": "UNKNOWN", "proof": "inapplicable", "reason": "invalid_rows"}
    result = {
        "mode": "replayed",
        "plan": digest_of(binding),
        "rows": rows,
        "gaps": 1,
        "count": None,
        "sum": None,
        "population": unknown,
        "total_sum_proof": unknown,
        "partition_count_proof": unknown,
        "buckets": {
            k: {"count": None, "sum": None, "count_proof": unknown, "sum_proof": unknown}
            for k in ("below", "at_or_above", "empty")
        },
    }
    check(tmp_path, binding, result)
    altered = copy.deepcopy(result)
    altered["buckets"]["empty"]["sum"] = "2"
    with pytest.raises(ValueError):
        check(tmp_path, binding, altered)


def test_table_count_does_not_parse_amounts(tmp_path):
    records = b"group,id,amount\nA,x,\nA,y,not-a-number\n"
    reports = b"group,total\nA,2\n"
    (tmp_path / "records.csv").write_bytes(records)
    (tmp_path / "reports.csv").write_bytes(reports)
    spec = {
        "groups": ["A"],
        "ids": ["x", "y"],
        "claim": "count",
        "records": "records.csv",
        "reports": "reports.csv",
        "delimiter": ",",
        "members": {},
        "paths": {},
        "sheets": {},
        "exports": {},
        "columns": {"group": "group", "id": "id", "amount": "amount", "total": "total"},
    }
    binding = {
        "schema": "bettong.reconciliation-plan/1",
        "spec": spec,
        "sources": {"records": sha256_hex(records), "reports": sha256_hex(reports)},
        "content": {"records": sha256_hex(records), "reports": sha256_hex(reports)},
        "exports": {},
    }
    group = {
        "operands": {"records": [[2, "x", ""], [3, "y", "not-a-number"]], "reports": [[2, "2"]]},
        "duplicates": [],
        "missing": [],
        "extra": [],
        "verdict": "SAT",
        "difference": "0",
        "recomputed": "2",
    }
    check(tmp_path, binding, {"mode": "replayed", "plan": digest_of(binding), "groups": {"A": group}})


@pytest.mark.parametrize("data", [b"", b"id,category,metric,time,label\n"])
def test_census_rejects_empty_population(tmp_path, data):
    control = b"0\n"
    (tmp_path / "data.csv").write_bytes(data)
    (tmp_path / "control.txt").write_bytes(control)
    spec = {
        "source": "data.csv",
        "control": "control.txt",
        "id": "id",
        "category": "category",
        "metric": "metric",
        "timestamp": "time",
        "label": "label",
    }
    binding = {
        "schema": "bettong.threshold-census-plan/1",
        "spec": spec,
        "source": sha256_hex(data),
        "control": sha256_hex(control),
    }
    with pytest.raises(ValueError, match="Local reconstruction"):
        check(tmp_path, binding, {"mode": "replayed", "plan": digest_of(binding)})
