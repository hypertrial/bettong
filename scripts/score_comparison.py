#!/usr/bin/env python3
"""Score externally pinned comparison traces; run with TRACE and its SHA-256.

The input is canonical-independent JSON, pinned by SHA-256 of its exact bytes. Each
arm has four task traces and shared setup milliseconds, apportioned equally to
those tasks. Times are integer milliseconds on the arm's monotonic clock. A task
contains ordered events: call (base64 stdout/stderr and UTF-8 exit status), change
(change_id, origin, sha256, min_units, max_units), intervention, plan, replay,
handoff, freeze, reference and outcome. Review and proof attestations are separate
from operator time. Change units count distinct edits,
including discarded edits; repeated IDs must describe the same change. The range
captures reasonable accounting choices. The raw trace must include failed calls.

A successful task requires freeze before outcome, in-session replay before handoff,
a precommitted reference, and independent review and proof attestations. This
script verifies recorded facts, not host isolation or the independence of reviewers.
"""

import argparse
import base64
import binascii
import hashlib
import json
import re
from fractions import Fraction
from pathlib import Path


class InvalidTrace(ValueError):
    """The trace cannot support a comparison."""


def require(condition, message):
    if not condition:
        raise InvalidTrace(message)


def integer(value):
    return type(value) is int and value >= 0


def digest(value):
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) is not None


def bytes_field(value):
    require(isinstance(value, str), "missing encoded output")
    try:
        return len(base64.b64decode(value, validate=True))
    except (ValueError, binascii.Error) as exc:
        raise InvalidTrace("invalid encoded output") from exc


def task_metrics(task, setup_ms):
    require(isinstance(task, dict), "invalid task")
    require(isinstance(task.get("id"), str) and task["id"], "missing task id")
    start, end = task.get("start_ms"), task.get("end_ms")
    require(integer(start) and integer(end) and start <= end, "invalid task duration")
    events = task.get("events")
    require(isinstance(events, list), "missing events")
    calls = returned = discovery = waits = interventions = 0
    usage_totals = {"cached_input_tokens": 0, "uncached_input_tokens": 0, "output_tokens": 0}
    total_cost = Fraction(0)
    usage_complete = True
    changes = {}
    markers = {}
    flags = {
        "repeated_help": False,
        "manual_digest_copy": False,
        "retry": False,
        "duplicate_verification": False,
        "duplicate_reporting": False,
    }
    help_count = 0
    previous = start
    for event in events:
        require(isinstance(event, dict), "invalid event")
        at = event.get("at_ms")
        require(integer(at) and previous <= at <= end, "invalid event chronology")
        previous = at
        kind = event.get("kind")
        if kind == "call":
            require(
                type(event.get("discovery")) is bool and type(event.get("help")) is bool,
                "missing call classification",
            )
            require(isinstance(event.get("exit_status"), str) and event["exit_status"], "missing exit status")
            require(integer(event.get("api_wait_ms")), "missing API wait")
            size = bytes_field(event.get("stdout_b64")) + bytes_field(event.get("stderr_b64"))
            size += len(event["exit_status"].encode("utf-8"))
            calls += 1
            returned += size
            discovery += size if event["discovery"] else 0
            waits += event["api_wait_ms"]
            help_count += event["help"]
            usage = event.get("usage")
            if usage is None:
                usage_complete = False
            else:
                require(isinstance(usage, dict), "invalid usage")
                for field in usage_totals:
                    require(integer(usage.get(field)), "invalid token count")
                    usage_totals[field] += usage[field]
                cost = usage.get("cost")
                require(isinstance(cost, str) and re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", cost), "invalid cost")
                total_cost += Fraction(cost)
        elif kind == "change":
            change_id = event.get("change_id")
            require(isinstance(change_id, str) and change_id, "missing change id")
            origin, sha = event.get("origin"), event.get("sha256")
            low, high = event.get("min_units"), event.get("max_units")
            require(origin in ("authored", "generated") and digest(sha), "invalid change")
            require(integer(low) and integer(high) and 1 <= low <= high, "invalid change units")
            value = (origin, sha, low, high)
            require(change_id not in changes or changes[change_id] == value, "changed edit identity")
            changes[change_id] = value
        elif kind == "intervention":
            interventions += 1
        elif kind in ("plan", "freeze", "reference", "outcome", "replay", "handoff"):
            markers.setdefault(kind, []).append((at, event.get("ok")))
            if not digest(event.get("sha256")):
                markers[kind][-1] = (at, False)
        elif kind in flags:
            flags[kind] = True
        else:
            raise InvalidTrace("unknown event kind")
    flags["repeated_help"] = help_count > 1
    flags["duplicate_verification"] |= len(markers.get("replay", [])) > 1
    flags["duplicate_reporting"] |= len(markers.get("handoff", [])) > 1
    require(waits <= end - start, "API waits exceed task time")
    complete = task.get("status") == "complete"
    require(task.get("status") in ("complete", "failed", "timeout"), "missing task status")
    # Event list order matters even when timestamps have the same resolution.
    kinds = [event["kind"] for event in events]
    valid = (
        complete
        and calls > 0
        and all(kinds.count(k) == 1 for k in ("plan", "freeze", "reference", "outcome"))
    )
    successful_pair = None
    if valid:
        valid = (
            kinds.index("freeze") < kinds.index("outcome")
            and kinds.index("plan") < kinds.index("freeze")
            and kinds.index("reference") < kinds.index("outcome")
            and all(markers[k][0][1] is True for k in ("plan", "freeze", "reference", "outcome"))
        )
        replay = None
        if valid:
            for event in events[kinds.index("outcome") + 1 :]:
                if event["kind"] == "replay" and event.get("ok") is True and digest(event.get("sha256")):
                    replay = event
                elif (
                    event["kind"] == "handoff"
                    and replay is not None
                    and event.get("ok") is True
                    and digest(event.get("sha256"))
                ):
                    successful_pair = (replay, event)
                    break
        valid = valid and successful_pair is not None
    review = task.get("independent_review")
    valid = (
        valid
        and isinstance(review, dict)
        and review.get("independent") is True
        and review.get("accepted") is True
        and review.get("proofs_replayed") is True
        and digest(review.get("sha256"))
        and integer(review.get("elapsed_ms"))
    )
    authored = sum(v[2] for v in changes.values() if v[0] == "authored")
    generated = sum(v[2] for v in changes.values() if v[0] == "generated")
    return {
        "elapsed_ms": Fraction(end - start) + Fraction(setup_ms, 4),
        "time_to_plan_ms": (markers["plan"][0][0] - start if markers.get("plan") else None),
        "replay_to_handoff_ms": (
            successful_pair[1]["at_ms"] - successful_pair[0]["at_ms"] if successful_pair else None
        ),
        "calls": calls,
        "bytes": returned,
        "discovery_bytes": discovery,
        "api_wait_ms": waits,
        "usage": {**usage_totals, "cost": str(total_cost)} if usage_complete and calls else None,
        "authored_units": authored,
        "generated_units": generated,
        "custom_min": authored + generated,
        "custom_max": sum(v[3] for v in changes.values()),
        "interventions": interventions,
        "independent_review_ms": (review.get("elapsed_ms") if isinstance(review, dict) else None),
        "accepted": valid,
        "flags": flags,
        "status": task["status"],
    }


def score(bundle):
    require(isinstance(bundle, dict) and bundle.get("schema") == "bettong.comparison/1", "invalid schema")
    rounds = bundle.get("rounds")
    require(isinstance(rounds, list) and len(rounds) == 2, "two rounds required")
    require(isinstance(bundle.get("provider"), str) and bundle["provider"], "missing provider")
    require(isinstance(bundle.get("model"), str) and bundle["model"], "missing model")
    require(isinstance(bundle.get("effort"), str) and bundle["effort"], "missing effort")
    require(digest(bundle.get("freeze_sha256")), "missing comparison freeze")
    require(integer(bundle.get("frozen_at_ms")), "missing freeze chronology")
    reports = []
    round_ids = set()
    randomizations = set()
    versions = {}
    previous_end = -1
    for round_data in rounds:
        require(isinstance(round_data, dict), "invalid round")
        rid = round_data.get("id")
        require(isinstance(rid, str) and rid and rid not in round_ids, "duplicate round")
        round_ids.add(rid)
        randomization = round_data.get("randomization_sha256")
        require(digest(randomization) and randomization not in randomizations, "missing fresh randomization")
        randomizations.add(randomization)
        arms = round_data.get("arms")
        require(isinstance(arms, list) and len(arms) == 3, "three arms required")
        require(
            {a.get("name") for a in arms if isinstance(a, dict)} == {"standalone", "baseline", "candidate"},
            "invalid arms",
        )
        arm_reports = {}
        task_ids = None
        for arm in arms:
            require(
                arm.get("provider") == bundle["provider"]
                and arm.get("model") == bundle["model"]
                and arm.get("effort") == bundle["effort"],
                "mixed provider or model",
            )
            require(digest(arm.get("version_sha256")), "missing arm version")
            require(arm.get("isolated") is True and arm.get("trace_complete") is True, "missing arm evidence")
            require(
                arm["name"] not in versions or versions[arm["name"]] == arm["version_sha256"],
                "mixed versions",
            )
            versions[arm["name"]] = arm["version_sha256"]
            start, end, setup = arm.get("start_ms"), arm.get("end_ms"), arm.get("setup_ms")
            require(
                integer(start)
                and integer(end)
                and integer(setup)
                and previous_end <= start <= end
                and bundle["frozen_at_ms"] <= start,
                "invalid arm chronology",
            )
            previous_end = end
            tasks = arm.get("tasks")
            require(isinstance(tasks, list) and len(tasks) == 4, "four tasks required")
            ids = [t.get("id") for t in tasks if isinstance(t, dict)]
            require(len(ids) == 4 and len(set(ids)) == 4, "duplicate task")
            require(task_ids is None or set(ids) == task_ids, "mismatched tasks")
            task_ids = set(ids)
            last_end = start
            for task in tasks:
                require(
                    integer(task.get("start_ms"))
                    and integer(task.get("end_ms"))
                    and last_end <= task["start_ms"] <= task["end_ms"] <= end,
                    "overlapping tasks",
                )
                last_end = task["end_ms"]
            require(
                setup + sum(t["end_ms"] - t["start_ms"] for t in tasks) == end - start, "unaccounted setup"
            )
            metrics = {t["id"]: task_metrics(t, setup) for t in tasks}
            arm_reports[arm["name"]] = {"tasks": metrics, "within_arm_budget": end - start <= 600000}
        candidate = arm_reports["candidate"]["tasks"]
        standalone = arm_reports["standalone"]["tasks"]
        base = arm_reports["baseline"]["tasks"]
        totals = {k: sum(t[k] for t in candidate.values()) for k in ("elapsed_ms", "calls", "bytes")}
        faster = sum(candidate[k]["elapsed_ms"] < standalone[k]["elapsed_ms"] for k in task_ids)
        less_work = all(candidate[k]["custom_max"] < standalone[k]["custom_min"] for k in task_ids)
        accepted = (
            all(a["within_arm_budget"] for a in arm_reports.values())
            and all(t["accepted"] for a in arm_reports.values() for t in a["tasks"].values())
            and totals["elapsed_ms"] <= 210000
            and totals["calls"] <= 45
            and totals["bytes"] <= 80000
            and all(t["discovery_bytes"] <= 3000 for t in candidate.values())
            and faster >= 3
            and less_work
        )
        regressions = {
            k: [
                field
                for field in ("elapsed_ms", "calls", "bytes", "custom_max", "interventions")
                if candidate[k][field] > base[k][field]
            ]
            for k in task_ids
        }
        reports.append(
            {
                "id": rid,
                "arms": arm_reports,
                "candidate_totals": totals,
                "faster_tasks": faster,
                "less_custom_work": less_work,
                "baseline_regressions": regressions,
                "thresholds_met": accepted,
            }
        )
    return {
        "rounds": reports,
        "thresholds_met": all(r["thresholds_met"] for r in reports),
        "accepted": False,
        "acceptance_blocker": "host evidence and frozen manifest not independently verified",
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("trace", type=Path)
    parser.add_argument("sha256", help="externally retained SHA-256 of the exact trace bytes")
    args = parser.parse_args()
    try:
        raw = args.trace.read_bytes()
        require(
            digest(args.sha256) and hashlib.sha256(raw).hexdigest() == args.sha256, "trace digest mismatch"
        )
        result = score(json.loads(raw))
        print(json.dumps(result, sort_keys=True, default=lambda x: str(x)))
    except (InvalidTrace, OSError, UnicodeError, json.JSONDecodeError, TypeError, KeyError) as exc:
        parser.exit(2, f"invalid trace: {exc}\n")


if __name__ == "__main__":
    main()
