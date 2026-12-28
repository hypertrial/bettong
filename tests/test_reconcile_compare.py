"""Comparison preserves occurrences and does not infer a cause."""

from copy import deepcopy
from typing import Any

from bettong.reconcile_compare import compare


def summary() -> dict[str, Any]:
    return {
        "sources": {"records": "source-a", "reports": "source-b"},
        "rule": "rule",
        "plan": "plan",
        "evidence": "evidence",
        "environment": "env",
        "claim": "sum",
        "population": "population",
        "mapping": "mapping",
        "groups": {
            "A": {
                "operands": {"records": [[1, "one", "5"], [2, "two", "5"]], "reports": [[1, "10"]]},
                "verdict": "SAT",
                "difference": "0",
                "reason": "equal",
            }
        },
    }


def test_unchanged_and_restored() -> None:
    old = summary()
    changed = deepcopy(old)
    changed["groups"]["A"]["operands"]["records"][0][2] = "4"
    assert compare(old, changed, False)["counts"]["groups_changed"] == 1
    assert compare(old, old, False)["counts"]["groups_changed"] == 0
    assert compare(old, deepcopy(old), True)["groups"] == {}


def test_revision_reports_occurrences_and_preserves_privacy() -> None:
    old, new = summary(), summary()
    new["groups"]["A"]["operands"]["records"] = [[1, "one", "5"], [3, "one", "5"]]
    new["groups"]["A"].update(verdict="UNKNOWN", difference=None, reason="duplicate")
    compact = compare(old, new, False)
    assert compact["counts"]["records_added"] == compact["counts"]["records_removed"] == 1
    assert compact["counts"]["outcomes_changed"] == 1
    assert "groups" not in compact and "one" not in str(compact) and "two" not in str(compact)
    group = compare(old, new, True)["groups"]["A"]
    assert group["records"] == {"removed": [[2, "two", "5"]], "added": [[3, "one", "5"]]}
    assert group["outcome"]["after"]["difference"] is None


def test_repeated_rows_and_report_changes() -> None:
    old, new = summary(), summary()
    old["groups"]["A"]["operands"]["records"] = [[1, "one", "5"]] * 2
    new["groups"]["A"]["operands"]["records"] = [[1, "one", "5"]] * 3
    new["groups"]["A"]["operands"]["reports"] = [[2, "11"]]
    result = compare(old, new, True)
    assert result["groups"]["A"]["records"]["added"] == [[1, "one", "5"]]
    assert result["counts"]["reports_added"] == result["counts"]["reports_removed"] == 1


def test_authority_method_claim_changes_and_confounding() -> None:
    old, new = summary(), summary()
    for field in ("rule", "environment", "claim", "population", "mapping"):
        new[field] += "-new"
    new["groups"]["A"]["operands"]["records"][0][2] = "6"
    result = compare(old, new, False)
    assert all(
        result["bindings"][field]["changed"]
        for field in ("rule", "environment", "claim", "population", "mapping")
    )
    assert result["counts"]["groups_changed"] == 1
    assert "attribution" not in result


def test_added_removed_groups_and_order_irrelevant() -> None:
    old, new = summary(), summary()
    new["groups"]["A"]["operands"]["records"].reverse()
    assert compare(old, new, False)["counts"]["groups_changed"] == 0
    new["groups"]["B"] = new["groups"].pop("A")
    counts = compare(old, new, False)["counts"]
    assert counts["groups_added"] == counts["groups_removed"] == 1
    assert counts["records_added"] == counts["records_removed"] == 2


def test_mapping_only_change_can_change_the_verdict():
    before, after = summary(), summary()
    after["mapping"] = "different"
    after["groups"]["A"]["operands"]["records"][0][2] = "3"
    after["groups"]["A"].update(verdict="UNSAT", difference="-2")
    result = compare(before, after, False)
    assert result["changed_factors"] == ["mapping"]
    assert result["interpretation"].startswith("mapping changed")
    assert result["counts"]["outcomes_changed"] == 1
