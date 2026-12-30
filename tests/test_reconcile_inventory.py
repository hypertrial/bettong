"""Independent synthetic obligation inventory and coverage reconciliation."""

from copy import deepcopy

import pytest

from bettong.canonical import digest_of
from bettong.errors import BettongError
from bettong.reconcile_inventory import candidate, inventory
from bettong.reconcile_inventory import compare as compare_inventory


def compare(*args):
    return compare_inventory(*args, expected_digest=args[0]["digest"])


def fixture():
    candidates = [
        candidate(
            clause="balance",
            rule="sum",
            parent=parent,
            entity="shipment",
            period=period,
            population="all",
            roles=["left", "right", "total"],
            occurrence=0,
        )
        for parent, period in (("one", "p1"), ("one", "p2"), ("two", "p1"))
    ]
    query_ids = [digest_of({"reading": "base", "groups": ["a", f"group-{i}"]}) for i in range(3)]
    rows = [
        {
            "candidate": c["id"],
            "bindings": {"left": "4", "right": "5", "total": "9"},
            "guard": {"decision": "applicable", "inputs": {}, "reason": None},
            "queries": [
                {"id": query_ids[i], "reading": "base", "groups": ["a", f"group-{i}"], "purpose": "balance"}
            ],
        }
        for i, c in enumerate(candidates)
    ]
    attempts = [{"id": f"a{i}", "query": query_ids[i], "verdict": "SAT"} for i in range(3)]
    evidence = [{"id": f"e{i}", "attempt": f"a{i}", "checked": True} for i in range(3)]
    findings = [
        {
            "id": f"f{i}",
            "candidate": c["id"],
            "query": query_ids[i],
            "evidence": f"e{i}",
            "ordinal": i,
            "independently_checked": True,
        }
        for i, c in enumerate(candidates)
    ]
    return [
        inventory(
            candidates,
            [
                dict(
                    candidate=r["candidate"],
                    guard=deepcopy(r["guard"]),
                    queries=deepcopy(r["queries"]),
                    dependencies=[],
                    expected_type="balance",
                    consequence="finding",
                    guard_rule="rule",
                    authority="roster",
                )
                for r in rows
            ],
        ),
        deepcopy(rows),
        deepcopy(rows),
        deepcopy(rows),
        attempts,
        evidence,
        findings,
    ]


def test_clean_inventory_and_reordered_rows():
    args = fixture()
    assert compare(*args)["complete"] is True
    for rows in args[1:]:
        rows.reverse()
    assert compare(*args)["complete"] is True


@pytest.mark.parametrize("missing", [1, 2])
def test_shared_omission_including_entire_parent_is_detected(missing):
    args = fixture()
    missing_id = args[1][missing]["candidate"]
    for rows in args[1:4]:
        del rows[missing]
    result = compare(*args)
    assert result["complete"] is False
    assert any(d["candidate"] == missing_id for d in result["differences"])


def test_duplicate_period_cannot_replace_missing_period_with_equal_count():
    args = fixture()
    missing = args[1][1]["candidate"]
    for rows in args[1:4]:
        rows[1] = deepcopy(rows[0])
    result = compare(*args)
    assert not result["complete"]
    assert any(d["candidate"] == missing for d in result["differences"])


def test_changed_binding_detected_even_when_counts_and_total_match():
    args = fixture()
    args[2][0]["bindings"] = {"left": "5", "right": "4", "total": "9"}
    result = compare(*args)
    assert not result["complete"]
    assert any(d["candidate"] == args[1][0]["candidate"] for d in result["differences"])


def test_blank_is_not_zero():
    args = fixture()
    args[2][0]["bindings"]["left"] = ""
    args[1][0]["bindings"]["left"] = "0"
    assert not compare(*args)["complete"]


@pytest.mark.parametrize("boundary", [4, 5, 6])
def test_missing_attempt_checked_evidence_or_finding_blocks_coverage(boundary):
    args = fixture()
    del args[boundary][0]
    assert not compare(*args)["complete"]


def test_extra_query_attempt_is_not_silently_counted():
    args = fixture()
    args[4].append({"id": "extra", "query": "unassigned", "verdict": "SAT"})
    assert not compare(*args)["complete"]


def test_unchecked_evidence_does_not_establish_coverage():
    args = fixture()
    args[5][0]["checked"] = False
    assert not compare(*args)["complete"]


def test_finding_cannot_link_another_candidates_query():
    args = fixture()
    args[6][0]["candidate"] = args[1][1]["candidate"]
    assert not compare(*args)["complete"]


def test_query_with_same_id_but_different_groups_is_detected():
    args = fixture()
    args[3][0]["queries"][0]["groups"] = ["a", "c"]
    assert not compare(*args)["complete"]


def test_all_maps_missing_a_required_operand_is_not_complete():
    args = fixture()
    for rows in args[1:4]:
        del rows[0]["bindings"]["total"]
    assert not compare(*args)["complete"]


def test_unknown_guard_cannot_be_a_complete_result():
    args = fixture()
    for rows in args[1:4]:
        rows[0]["guard"] = {"decision": "unknown", "inputs": {}, "reason": "unknown population"}
    assert not compare(*args)["complete"]


def test_checked_timeout_is_not_a_decisive_finding():
    args = fixture()
    args[4][0]["verdict"] = "TIMEOUT"
    assert not compare(*args)["complete"]


def test_conflicting_decisive_attempts_are_not_complete():
    args = fixture()
    args[4].append({"id": "conflict", "query": args[4][0]["query"], "verdict": "UNSAT"})
    args[5].append({"id": "conflict-evidence", "attempt": "conflict", "checked": True})
    assert not compare(*args)["complete"]


def test_duplicate_finding_is_detected():
    args = fixture()
    args[6].append(deepcopy(args[6][0]))
    assert not compare(*args)["complete"]


def test_wrong_external_inventory_pin_is_rejected():
    args = fixture()
    with pytest.raises(BettongError) as error:
        compare_inventory(*args, expected_digest="0" * 64)
    assert error.value.code == "binding_mismatch"


def test_integer_one_is_not_a_checked_boolean():
    args = fixture()
    args[5][0]["checked"] = 1
    with pytest.raises(BettongError) as error:
        compare(*args)
    assert error.value.code == "record_invalid"


def test_shared_false_exclusion_does_not_override_pinned_guard():
    args = fixture()
    for rows in args[1:4]:
        rows[0]["guard"] = {"decision": "excluded", "inputs": {}, "reason": "excluded"}
    assert not compare(*args)["complete"]


def test_shared_query_omission_does_not_override_inventory():
    args = fixture()
    query = {
        "id": digest_of({"reading": "base", "groups": ["other"]}),
        "reading": "base",
        "groups": ["other"],
        "purpose": "balance",
    }
    requirements = deepcopy(args[0]["requirements"])
    key = args[1][0]["candidate"]
    next(r for r in requirements if r["candidate"] == key)["queries"].append(query)
    args[0] = inventory(args[0]["candidates"], requirements)
    assert not compare(*args)["complete"]


@pytest.mark.parametrize("dependency", ["dangling", "cycle"])
def test_invalid_dependency_graph_rejected(dependency):
    pin = fixture()[0]
    requirements = deepcopy(pin["requirements"])
    ids = [r["candidate"] for r in requirements]
    requirements[0]["dependencies"] = ["missing" if dependency == "dangling" else ids[1]]
    if dependency == "cycle":
        requirements[1]["dependencies"] = [ids[0]]
    with pytest.raises(BettongError) as error:
        inventory(pin["candidates"], requirements)
    assert error.value.code == "record_invalid"


def test_shared_undeclared_operand_is_not_complete():
    args = fixture()
    for rows in args[1:4]:
        rows[0]["bindings"]["undeclared"] = "42"
    assert not compare(*args)["complete"]


def test_duplicate_finding_ordinals_are_not_complete():
    args = fixture()
    args[6][1]["ordinal"] = args[6][0]["ordinal"]
    assert not compare(*args)["complete"]


def test_unlinked_conflicting_attempt_is_not_complete():
    args = fixture()
    args[4].append({"id": "unlinked", "query": args[4][0]["query"], "verdict": "UNSAT"})
    assert not compare(*args)["complete"]
