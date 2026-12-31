"""Synthetic supervisor journals for work accounting."""

import copy
import hashlib
import importlib.util
import json
from pathlib import Path

import pytest

spec = importlib.util.spec_from_file_location(
    "trajectory", Path(__file__).resolve().parents[1] / "scripts/trajectory.py"
)
trajectory = importlib.util.module_from_spec(spec)
spec.loader.exec_module(trajectory)


def pin(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def budget():
    return dict(
        attempts=100,
        custom_steps=100,
        source_bytes=1000,
        decoded_bytes=1000,
        returned_bytes=1000,
        query_ms=100,
        rss_bytes=1000,
        workers=8,
        elapsed_ms=1000,
        retained_bytes=1000,
        calls=100,
    )


def item(**changes):
    value = dict(
        role="reader",
        stage="read",
        purpose="audit",
        operation="parse",
        category="comparable",
        inputs="a" * 64,
    )
    value.update(changes)
    return value


def call(id, work, start, **changes):
    value = dict(
        id=id,
        work=work,
        attempt=1,
        start_ms=start,
        end_ms=start + 10,
        status="completed",
        cache_origin=None,
        objects={},
        attempts=1,
        custom_steps=2,
        source_bytes=10,
        decoded_bytes=20,
        returned_bytes=3,
        query_ms=5,
        rss_bytes=40,
        workers=2,
    )
    value.update(changes)
    return value


def bundle(work, calls):
    plan = dict(
        schema="bettong.work-plan/1",
        roles={"reader": budget()},
        aggregate=budget(),
        retries_per_role=2,
        work=work,
    )
    journal = dict(schema="bettong.work-journal/1", plan=pin(plan), start_ms=0, end_ms=100, calls=calls)
    return plan, journal


def audit(plan, journal):
    return trajectory.audit_work(plan, journal, plan_sha256=pin(plan), journal_sha256=pin(journal))


def test_restart_charges_interrupted_attempt_and_deduplicates_retained_objects():
    obj = "c" * 64
    plan, journal = bundle(
        {"one": item()},
        [
            call("first", "one", 0, status="interrupted", objects={obj: 12}),
            call("second", "one", 20, attempt=2, objects={obj: 12}),
        ],
    )
    result = audit(plan, journal)
    assert result["within_budget"]
    assert result["aggregate"]["source_bytes"] == 20
    assert result["aggregate"]["retained_bytes"] == 12
    assert result["aggregate"]["retries"] == 1
    assert result["aggregate"]["query_ms"] == 5
    assert result["aggregate"]["rss_bytes"] == 40
    assert result["aggregate"]["workers"] == 2


def test_changed_labels_do_not_hide_duplicate_binding_or_cached_work():
    plan, journal = bundle(
        {"one": item(), "two": item(stage="verify", purpose="review", category="independent")},
        [call("first", "one", 0), call("second", "two", 20, cache_origin="first")],
    )
    result = audit(plan, journal)
    assert result["duplicates"] == ["second"]
    assert result["aggregate"]["calls"] == 2
    assert not result["within_budget"]


def test_overrun_and_missing_work_are_reported():
    plan, journal = bundle({"one": item(), "two": item(inputs="b" * 64)}, [call("first", "one", 0)])
    plan["roles"]["reader"]["source_bytes"] = 9
    journal["plan"] = pin(plan)
    result = audit(plan, journal)
    assert ["reader", "source_bytes"] in result["overruns"]
    assert result["missing"] == ["two"]
    assert not result["within_budget"]


@pytest.mark.parametrize("mutation", ["pin", "plan_binding", "cache", "clock", "attempt", "object"])
def test_invalid_or_unpinned_journals_are_refused(mutation):
    plan, journal = bundle({"one": item()}, [call("first", "one", 0), call("second", "one", 20, attempt=2)])
    if mutation == "pin":
        with pytest.raises(trajectory.InvalidTrace):
            trajectory.audit_work(plan, journal, plan_sha256=pin(plan), journal_sha256="0" * 64)
        return
    if mutation == "plan_binding":
        journal["plan"] = "0" * 64
    elif mutation == "cache":
        journal["calls"][1]["cache_origin"] = "unknown"
    elif mutation == "clock":
        journal["calls"][1]["start_ms"] = 5
    elif mutation == "attempt":
        journal["calls"][1]["attempt"] = 1
    else:
        journal["calls"][0]["objects"] = {"c" * 64: 1}
        journal["calls"][1]["objects"] = {"c" * 64: 2}
    with pytest.raises(trajectory.InvalidTrace):
        audit(copy.deepcopy(plan), journal)


def test_retry_limit_applies_across_interrupted_and_failed_attempts():
    plan, journal = bundle(
        {"one": item()},
        [
            call("first", "one", 0, status="interrupted"),
            call("second", "one", 20, attempt=2, status="failed"),
            call("third", "one", 40, attempt=3),
        ],
    )
    plan["retries_per_role"] = 1
    journal["plan"] = pin(plan)
    result = audit(plan, journal)
    assert result["roles"]["reader"]["retries"] == 2
    assert ["reader", "retries"] in result["overruns"]
    assert not result["within_budget"]


def test_interrupted_call_cannot_be_a_cache_origin():
    plan, journal = bundle(
        {"one": item()},
        [
            call("first", "one", 0, status="interrupted"),
            call("second", "one", 20, attempt=2, cache_origin="first"),
        ],
    )
    with pytest.raises(trajectory.InvalidTrace):
        audit(plan, journal)


@pytest.mark.parametrize("values", [[2**53], [2**53 - 1, 1]])
def test_oversized_counter_or_total_is_refused(values):
    plan, journal = bundle(
        {"one": item()},
        [
            call(f"call{i}", "one", i * 10, attempt=i + 1, returned_bytes=value)
            for i, value in enumerate(values)
        ],
    )
    with pytest.raises(trajectory.InvalidTrace):
        audit(plan, journal)


def test_oversized_journal_collection_is_refused():
    plan, journal = bundle({"one": item()}, [call("first", "one", 0)] * 65537)
    with pytest.raises(trajectory.InvalidTrace):
        audit(plan, journal)


def test_oversized_serialized_journal_is_refused():
    plan, journal = bundle({"one": item()}, [call("first", "one", 0)])
    journal["calls"] = [call(f"call{i}", "one", i * 10, attempt=i + 1) for i in range(40000)]
    journal["end_ms"] = 400000
    assert len(json.dumps(journal, separators=(",", ":")).encode()) > 8 * 1024 * 1024
    with pytest.raises(trajectory.InvalidTrace):
        audit(plan, journal)
