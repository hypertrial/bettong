"""Synthetic worked comparison traces and refusal cases."""

import base64
import copy
import hashlib
import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "score_comparison.py"
spec = importlib.util.spec_from_file_location("score_comparison", SCRIPT)
scorer = importlib.util.module_from_spec(spec)
spec.loader.exec_module(scorer)


def encoded(data):
    return base64.b64encode(data).decode("ascii")


def make_task(name, start, duration, count):
    events = [
        {"kind": "plan", "at_ms": start + 1, "ok": True},
        {"kind": "freeze", "at_ms": start + 2},
        {"kind": "reference", "at_ms": start + 2, "sha256": "e" * 64},
        {"kind": "outcome", "at_ms": start + 3},
        {
            "kind": "call",
            "at_ms": start + 4,
            "discovery": True,
            "help": True,
            "stdout_b64": encoded(b"\xe2\x82"),
            "stderr_b64": encoded(b"x"),
            "exit_status": "1",
            "api_wait_ms": 2,
        },
        {
            "kind": "call",
            "at_ms": start + 5,
            "discovery": True,
            "help": True,
            "stdout_b64": encoded("é".encode()),
            "stderr_b64": "",
            "exit_status": "0",
            "api_wait_ms": 3,
        },
        {"kind": "retry", "at_ms": start + 5},
    ]
    for i in range(count):
        change = {
            "kind": "change",
            "at_ms": start + 6,
            "change_id": str(i),
            "origin": "generated" if i == 0 else "authored",
            "sha256": "a" * 64,
            "min_units": 1,
            "max_units": 1,
        }
        events.append(change)
        if i == 0:
            events.append(copy.copy(change))
    events.extend(
        [
            {"kind": "replay", "at_ms": start + 7, "ok": True},
            {"kind": "handoff", "at_ms": start + 8},
        ]
    )
    for event in events:
        if event["kind"] in ("plan", "freeze", "reference", "outcome", "replay", "handoff"):
            event["ok"] = True
            event["sha256"] = "e" * 64
    return {
        "id": name,
        "start_ms": start,
        "end_ms": start + duration,
        "status": "complete",
        "events": events,
        "independent_review": {
            "independent": True,
            "accepted": True,
            "proofs_replayed": True,
            "sha256": "f" * 64,
            "elapsed_ms": 12,
        },
    }


def make_bundle():
    rounds = []
    now = 100
    for n in range(2):
        arms = []
        for name, duration, changes in (("standalone", 50, 3), ("baseline", 20, 2), ("candidate", 30, 2)):
            tasks = [make_task(str(i), now + i * duration, duration, changes) for i in range(4)]
            end = now + duration * 4 + 4
            arms.append(
                {
                    "name": name,
                    "provider": "synthetic",
                    "model": "model",
                    "effort": "high",
                    "version_sha256": {"standalone": "b", "baseline": "c", "candidate": "d"}[name] * 64,
                    "isolated": True,
                    "trace_complete": True,
                    "start_ms": now,
                    "end_ms": end,
                    "setup_ms": 4,
                    "tasks": tasks,
                }
            )
            now = end + 1
        rounds.append({"id": str(n), "randomization_sha256": str(n) * 64, "arms": arms})
    return {
        "schema": "bettong.comparison/1",
        "provider": "synthetic",
        "model": "model",
        "effort": "high",
        "freeze_sha256": "f" * 64,
        "frozen_at_ms": 0,
        "rounds": rounds,
    }


def test_worked_trace_counts_and_comparison():
    result = scorer.score(make_bundle())
    assert result["thresholds_met"]
    assert not result["accepted"]
    round_result = result["rounds"][0]
    t = round_result["arms"]["candidate"]["tasks"]["0"]
    assert (t["elapsed_ms"], t["time_to_plan_ms"], t["replay_to_handoff_ms"]) == (31, 1, 1)
    assert (t["calls"], t["bytes"], t["discovery_bytes"], t["api_wait_ms"]) == (2, 7, 7, 5)
    assert (t["authored_units"], t["generated_units"], t["custom_min"], t["custom_max"]) == (1, 1, 2, 2)
    assert t["flags"]["repeated_help"] and t["flags"]["retry"]
    assert round_result["candidate_totals"] == {"elapsed_ms": 124, "calls": 8, "bytes": 28}
    assert "elapsed_ms" in round_result["baseline_regressions"]["0"]


def test_partial_chronology_and_accounting_uncertainty_fail_closed():
    b = make_bundle()
    t = b["rounds"][0]["arms"][2]["tasks"][0]
    t["status"] = "timeout"
    assert not scorer.score(b)["thresholds_met"]
    t["status"] = "complete"
    t["events"][1]["kind"] = "outcome"
    t["events"][3]["kind"] = "freeze"
    assert not scorer.score(b)["thresholds_met"]
    t["events"][1]["kind"] = "freeze"
    t["events"][3]["kind"] = "outcome"
    for e in t["events"]:
        if e["kind"] == "change" and e["change_id"] == "1":
            e["max_units"] = 2
    assert not scorer.score(b)["thresholds_met"]


@pytest.mark.parametrize("mutation", ["missing", "mixed", "time", "duplicate", "setup", "randomization"])
def test_invalid_evidence_is_refused(mutation):
    b = make_bundle()
    arm = b["rounds"][0]["arms"][2]
    if mutation == "missing":
        del arm["tasks"][0]["events"][4]["stderr_b64"]
    elif mutation == "mixed":
        arm["model"] = "different"
    elif mutation == "time":
        arm["tasks"][0]["events"][4]["at_ms"] = 0
    elif mutation == "duplicate":
        arm["tasks"][1]["id"] = "0"
    elif mutation == "setup":
        arm["setup_ms"] = 0
    else:
        b["rounds"][1]["randomization_sha256"] = b["rounds"][0]["randomization_sha256"]
    with pytest.raises(scorer.InvalidTrace):
        scorer.score(b)


def test_cli_requires_exact_external_pin(tmp_path):
    raw = json.dumps(make_bundle()).encode()
    path = tmp_path / "trace.json"
    path.write_bytes(raw)
    run = subprocess.run(
        [sys.executable, str(SCRIPT), str(path), hashlib.sha256(raw).hexdigest()],
        capture_output=True,
        text=True,
        check=False,
    )
    assert run.returncode == 0
    assert json.loads(run.stdout)["thresholds_met"]
    assert not json.loads(run.stdout)["accepted"]
    path.write_bytes(raw + b" ")
    run = subprocess.run(
        [sys.executable, str(SCRIPT), str(path), hashlib.sha256(raw).hexdigest()],
        capture_output=True,
        text=True,
        check=False,
    )
    assert run.returncode == 2


@pytest.mark.parametrize("kind", ["plan", "freeze", "reference", "outcome", "replay", "handoff"])
@pytest.mark.parametrize("missing", ["failed", "ok", "sha256"])
def test_failed_or_missing_marker_evidence_cannot_score(kind, missing):
    b = make_bundle()
    t = b["rounds"][0]["arms"][2]["tasks"][0]
    event = next(e for e in t["events"] if e["kind"] == kind)
    if missing == "failed":
        event["ok"] = False
    else:
        del event[missing]
    assert not scorer.score(b)["thresholds_met"]


def test_zero_calls_and_usage_accounting():
    b = make_bundle()
    t = b["rounds"][0]["arms"][2]["tasks"][0]
    calls = [e for e in t["events"] if e["kind"] == "call"]
    for e in calls:
        e["usage"] = {
            "cached_input_tokens": 1,
            "uncached_input_tokens": 2,
            "output_tokens": 3,
            "cost": "0.01",
        }
    result = scorer.score(b)["rounds"][0]["arms"]["candidate"]["tasks"]["0"]
    assert result["usage"] == {
        "cached_input_tokens": 2,
        "uncached_input_tokens": 4,
        "output_tokens": 6,
        "cost": "1/50",
    }
    assert result["bytes"] == 7  # includes the failed call and truncated multibyte output
    del calls[0]["usage"]
    assert scorer.score(b)["rounds"][0]["arms"]["candidate"]["tasks"]["0"]["usage"] is None
    t["events"] = [e for e in t["events"] if e["kind"] != "call"]
    assert not scorer.score(b)["thresholds_met"]


def test_round_reuse_cannot_qualify():
    bundle = make_bundle()
    bundle["rounds"][1]["arms"] = copy.deepcopy(bundle["rounds"][0]["arms"])
    with pytest.raises(scorer.InvalidTrace, match="chronology"):
        scorer.score(bundle)


def worked_scoring_cases():
    """Return independently checkable traces and their fixed expected outcomes."""
    positive = make_bundle()
    task = positive["rounds"][0]["arms"][2]["tasks"][0]
    # The authored edit is discarded, but still consumes one unit of work.
    task["events"].insert(
        -2,
        {
            "kind": "change",
            "at_ms": task["start_ms"] + 6,
            "change_id": "discarded",
            "origin": "authored",
            "sha256": "9" * 64,
            "min_units": 1,
            "max_units": 1,
        },
    )
    # Increase the standalone task's work so the candidate's three units remain strictly lower.
    standalone = positive["rounds"][0]["arms"][0]["tasks"][0]
    standalone["events"].insert(
        -2,
        {
            "kind": "change",
            "at_ms": standalone["start_ms"] + 6,
            "change_id": "extra",
            "origin": "authored",
            "sha256": "8" * 64,
            "min_units": 1,
            "max_units": 1,
        },
    )
    missing = make_bundle()
    del missing["rounds"][0]["arms"][2]["tasks"][0]["events"][4]["stderr_b64"]
    timeout = make_bundle()
    timeout["rounds"][0]["arms"][2]["tasks"][0]["status"] = "timeout"
    retried = make_bundle()
    task = retried["rounds"][0]["arms"][2]["tasks"][0]
    task["events"].insert(
        -2, {"kind": "replay", "at_ms": task["start_ms"] + 7, "ok": False, "sha256": "e" * 64}
    )
    task["events"].insert(
        -2, {"kind": "handoff", "at_ms": task["start_ms"] + 7, "ok": False, "sha256": "e" * 64}
    )
    sensitive = make_bundle()
    for event in sensitive["rounds"][0]["arms"][2]["tasks"][0]["events"]:
        if event["kind"] == "change" and event["change_id"] == "1":
            event["max_units"] = 2
    return {
        "discarded_edit": (positive, {"thresholds_met": True, "custom_min": 3, "custom_max": 3}),
        "missing_output": (missing, {"error": "missing encoded output"}),
        "timeout": (timeout, {"thresholds_met": False, "task_accepted": False}),
        "failed_then_successful_replay": (
            retried,
            {
                "thresholds_met": True,
                "task_accepted": True,
                "calls": 2,
                "bytes": 7,
                "duplicate_verification": True,
                "duplicate_reporting": True,
                "replay_to_handoff_ms": 1,
            },
        ),
        "accounting_sensitivity": (sensitive, {"thresholds_met": False, "custom_min": 2, "custom_max": 3}),
    }


def test_named_worked_scoring_cases():
    for bundle, expected in worked_scoring_cases().values():
        if "error" in expected:
            with pytest.raises(scorer.InvalidTrace, match=expected["error"]):
                scorer.score(bundle)
            continue
        result = scorer.score(bundle)
        task = result["rounds"][0]["arms"]["candidate"]["tasks"]["0"]
        actual = {
            "thresholds_met": result["thresholds_met"],
            "task_accepted": task["accepted"],
            **task,
            **task["flags"],
        }
        assert {key: actual[key] for key in expected} == expected


def test_successful_handoff_requires_prior_successful_replay_and_independent_review():
    bundle = make_bundle()
    task = bundle["rounds"][0]["arms"][2]["tasks"][0]
    replay = next(e for e in task["events"] if e["kind"] == "replay")
    replay["ok"] = False
    task["events"].append({"kind": "replay", "at_ms": task["start_ms"] + 9, "ok": True, "sha256": "e" * 64})
    assert not scorer.score(bundle)["thresholds_met"]
    task["events"].append({"kind": "handoff", "at_ms": task["start_ms"] + 10, "ok": True, "sha256": "e" * 64})
    assert scorer.score(bundle)["thresholds_met"]
    task["independent_review"]["independent"] = False
    assert not scorer.score(bundle)["thresholds_met"]
    assert not scorer.score(bundle)["accepted"]
