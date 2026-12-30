"""Audit recorded work and score preregistered concurrent comparison rounds.

Raw host events are translated with build(); diagnostics() reports attribution and
usage limitations. score() retains comparison/1 thresholds and scientific gates.
Artifact classes must come from an independent trusted audit. Ambiguous changes
prevent a custom-work advantage. Host isolation remains independently assessed.
"""

import base64
import binascii
import hashlib
import json
import re
from fractions import Fraction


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
    price_complete = True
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
                if cost is None:
                    price_complete = False
                    continue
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
    replay_pins = [
        (e.get("plan_sha256"), e.get("evidence_sha256"))
        for e in events
        if e["kind"] == "replay" and digest(e.get("plan_sha256")) and digest(e.get("evidence_sha256"))
    ]
    flags["duplicate_verification"] |= len(replay_pins) != len(set(replay_pins))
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
        and not review.get("suppressed_uncertainty")
        and review.get("proofs_replayed") is True
        and digest(review.get("sha256"))
        and integer(review.get("elapsed_ms"))
        and review.get("plan_sha256") == next((e.get("sha256") for e in events if e["kind"] == "plan"), None)
        and successful_pair is not None
        and digest(successful_pair[0].get("plan_sha256"))
        and review.get("native_plan_sha256") == successful_pair[0].get("plan_sha256")
        and review.get("replay_sha256") == successful_pair[0].get("sha256")
        and digest(successful_pair[0].get("evidence_sha256"))
        and review.get("evidence_sha256") == successful_pair[0].get("evidence_sha256")
        and review.get("handoff_sha256") == successful_pair[1].get("sha256")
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
        "usage": {**usage_totals, "cost": str(total_cost) if price_complete else None}
        if usage_complete and calls
        else None,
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
        round_starts = []
        round_ends = []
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
            round_starts.append(start)
            round_ends.append(end)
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
            for task in tasks:
                metrics[task["id"]]["trajectory"] = task.get("trajectory")
            arm_reports[arm["name"]] = {"tasks": metrics, "within_arm_budget": end - start <= 600000}
        overlap_ms = min(round_ends) - max(round_starts)
        require(overlap_ms > 0, "three arms must overlap within round")
        previous_end = max(round_ends)
        candidate = arm_reports["candidate"]["tasks"]
        standalone = arm_reports["standalone"]["tasks"]
        base = arm_reports["baseline"]["tasks"]
        totals = {k: sum(t[k] for t in candidate.values()) for k in ("elapsed_ms", "calls", "bytes")}
        faster = sum(candidate[k]["elapsed_ms"] < standalone[k]["elapsed_ms"] for k in task_ids)
        attribution_complete = all(
            isinstance(t.get("trajectory"), dict) and not t["trajectory"].get("ambiguous_work", True)
            for arm in arm_reports.values()
            for t in arm["tasks"].values()
        )
        less_work = attribution_complete and all(
            candidate[k]["custom_max"] < standalone[k]["custom_min"] for k in task_ids
        )
        extra_handoffs = [
            k
            for k, task in candidate.items()
            if task["flags"]["duplicate_reporting"]
            or (task.get("trajectory") or {}).get("flags", {}).get("duplicate_reporting")
        ]
        accepted = (
            not extra_handoffs
            and all(a["within_arm_budget"] for a in arm_reports.values())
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
                "three_way_overlap_ms": overlap_ms,
                "contention": "three arms overlapped; effects are not independently quantified",
                "arms": arm_reports,
                "candidate_totals": totals,
                "faster_tasks": faster,
                "less_custom_work": less_work,
                "attribution_complete": attribution_complete,
                "candidate_duplicate_reports": extra_handoffs,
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


# Classification is supplied by the trusted recorder, never inferred from a JSON
# filename. Unknown artifacts are bounded rather than silently treated as results.
_WORK = {"authored", "generated"}
_EXCLUDED = {"unchanged_copy", "raw_result", "proof_receipt", "replay_artifact"}


def _units(text):
    return sum(not c.isspace() for c in text)


def _introduced(old, new):
    import difflib

    return "".join(
        new[j:k]
        for tag, _, _, j, k in difflib.SequenceMatcher(None, old, new, autojunk=False).get_opcodes()
        if tag in ("insert", "replace")
    )


def _classify_call(event):
    words = [str(x).lower() for x in event["argv"]]
    help_call = any(w in ("-h", "--help", "help") for w in words)
    discovery = help_call or any(
        w
        in (
            "--schema",
            "schema",
            "status",
            "--status",
            "capabilities",
            "version",
            "--version",
            "metadata",
            "inspect",
            "ls",
            "find",
            "cat",
            "head",
            "tail",
            "grep",
            "rg",
            "pwd",
            "wc",
            "sha256sum",
            "which",
            "readlink",
            "stat",
            "tree",
        )
        for w in words
    )
    joined = " ".join(words)
    if words and words[0] != "write":
        discovery |= any(
            x in joined
            for x in (
                "os.listdir",
                "os.walk",
                "glob.glob",
                "pathlib.path",
                "importlib.metadata",
                "inspect.",
                "subprocess.run",
            )
        )
    # A Python read can expose the same data as cat. Conservatively charge
    # read-only probes, including saved scripts, on the same basis in every arm.
    # Persisted computation outputs are separately classified by the reviewer.
    if words and re.search(r"(^|/)python(?:[0-9.]*)?$", words[0]) and not event.get("changed"):
        inline = _script(event["argv"])
        discovery |= not inline or bool(
            re.search(
                r"\b(open|read\w*|load\w*|print|display|listdir|glob|walk|stat|run|check_output|write)\s*\(",
                inline,
            )
        )
    discovery |= event["exit_status"].strip() != "exit=0"
    return discovery, help_call


def _script(argv):
    for i, word in enumerate(argv[:-1]):
        if word == "-c" and i and re.search(r"(^|/)python(?:[0-9.]*)?$", str(argv[i - 1])):
            return str(argv[i + 1])
    return ""


def _task(task, review):
    require("initial_files" in task and isinstance(task["initial_files"], dict), "missing initial file state")
    files = dict(task["initial_files"])
    original_paths = set(files)
    output, audit, pending = [], [], []
    flags = {
        name: False
        for name in (
            "repeated_discovery",
            "repeated_help",
            "duplicate_replay",
            "duplicate_reporting",
            "recovery_loop",
            "script",
            "suppressed_uncertainty",
        )
    }
    seen_scripts, seen_discovery, seen_replays = set(), set(), set()
    help_count = failures = reports = 0
    authored_reports = set()
    report_versions = []
    ambiguous = False
    last_call = None
    tokens = {"cached_input_tokens": 0, "uncached_input_tokens": 0, "output_tokens": 0}
    missing_usage = 0
    accrued = tokens.copy()
    saw_usage = False
    if isinstance(review, dict) and review.get("suppressed_uncertainty") is True:
        flags["suppressed_uncertainty"] = True
    copies = review.get("copies", []) if isinstance(review, dict) else []
    require(
        isinstance(copies, list) and (not copies or review.get("independent") is True), "invalid copy review"
    )
    pending_copies = {}
    for item in copies:
        require(
            isinstance(item, dict)
            and integer(item.get("call"))
            and integer(item.get("at_ms"))
            and isinstance(item.get("path"), str)
            and isinstance(item.get("source"), str)
            and digest(item.get("sha256")),
            "invalid copy evidence",
        )
        key = (item["call"], item["path"])
        require(key not in pending_copies, "duplicate copy evidence")
        pending_copies[key] = item
    previous_at = task["start_ms"]
    call_no = 0
    for event in task["events"]:
        at = event.get("at_ms")
        require(integer(at) and previous_at <= at <= task["end_ms"], "invalid raw event chronology")
        previous_at = at
        kind = event["kind"]
        if kind == "api":
            require(integer(event.get("wait_ms")), "invalid API wait")
            pending.append(event["wait_ms"])
            usage = event.get("usage")
            details = usage.get("input_tokens_details") if isinstance(usage, dict) else None
            total = usage.get("input_tokens") if isinstance(usage, dict) else None
            cached = details.get("cached_tokens") if isinstance(details, dict) else None
            generated = usage.get("output_tokens") if isinstance(usage, dict) else None
            if all(integer(x) for x in (total, cached, generated)) and cached <= total:
                saw_usage = True
                tokens["cached_input_tokens"] += cached
                tokens["uncached_input_tokens"] += total - cached
                tokens["output_tokens"] += generated
            else:
                missing_usage += 1
            continue
        if kind != "call":
            if kind == "replay" and event.get("ok") is True:
                pair = (event.get("plan_sha256"), event.get("evidence_sha256"))
                if all(digest(x) for x in pair):
                    flags["duplicate_replay"] |= pair in seen_replays
                    seen_replays.add(pair)
            output.append(dict(event))
            if kind == "handoff":
                reports += 1
            if kind == "suppressed_uncertainty":
                flags["suppressed_uncertainty"] = True
                output.pop()  # not a comparison/1 marker
            continue
        call_no += 1
        argv = event["argv"]
        require(isinstance(argv, list) and all(isinstance(x, str) for x in argv), "invalid argv")
        discovery, help_call = _classify_call(event)
        help_count += help_call
        key = tuple(argv)
        if discovery and key in seen_discovery:
            flags["repeated_discovery"] = True
        if discovery:
            seen_discovery.add(key)
        failed = event["exit_status"].strip() != "exit=0"
        failures = failures + 1 if failed else 0
        flags["recovery_loop"] |= failures >= 2
        call = {k: event[k] for k in ("kind", "at_ms", "exit_status", "stdout_b64", "stderr_b64")}
        call.update(discovery=discovery, help=help_call, api_wait_ms=sum(pending), usage=None)
        if saw_usage and not missing_usage:
            call["usage"] = {k: v - accrued[k] for k, v in tokens.items()}
            accrued = tokens.copy()
        pending.clear()
        output.append(call)
        last_call = call
        script = _script(argv)
        pieces = []
        if argv and argv[0] == "freeze":
            for arg in argv[1:]:
                if arg.lstrip().startswith(("{", "[")):
                    try:
                        value = json.loads(arg)
                    except ValueError:
                        continue
                    if isinstance(value, (dict, list)):
                        pieces.append(("authored", "decision_json", arg))
        if script and script not in seen_scripts:
            seen_scripts.add(script)
            flags["script"] = True
            pieces.append(("authored", "inline_script", script))
        # Only an independent review may identify a cross-path copy. Compare
        # to the pre-call snapshot so renames do not depend on path order.
        copied, sources = set(), set()
        changes = event.get("changed", {})
        for path in changes:
            item = pending_copies.pop((call_no, path), None)
            if item is None:
                continue
            source = item["source"]
            require(
                item["at_ms"] == at
                and path != source
                and source in files
                and isinstance(files[source], str)
                and changes[path] == files[source]
                and hashlib.sha256(files[source].encode()).hexdigest() == item["sha256"],
                "invalid copy evidence",
            )
            copied.add(path)
            sources.add(source)
        for path, content in changes.items():
            old = files.get(path, "")
            if content is None:
                if old and path in original_paths and path not in sources and path.endswith(".py"):
                    pieces.append(("authored", path + ":deletion", old))
                original_paths.discard(path)
                files.pop(path, None)
                continue
            require(isinstance(content, str) and isinstance(old, str), "invalid file content")
            files[path] = content
            added = _introduced(old, content)
            if not added and old != content:
                added = _introduced(content, old)
            classification = event.get("artifact_classes", {}).get(path)
            if content in task.get("original_programs", []):
                classification = "unchanged_copy"
            if path in copied:
                classification = "unchanged_copy"
            if old != content:
                original_paths.discard(path)
            if old == content:
                classification = "unchanged_copy"
            elif classification is None:
                classification = "unknown"
            require(classification in _WORK | _EXCLUDED | {"unknown"}, "invalid artifact class")
            audit.append(
                {
                    "path": path,
                    "class": classification,
                    "introduced_units": _units(added),
                    "at_ms": event["at_ms"],
                }
            )
            if old != content and classification in {"authored", "unknown"}:
                name = path.rsplit("/", 1)[-1].lower()
                if name.endswith(".py"):
                    flags["script"] = True
                # A final response is already a handoff. Count additional authored
                # reports once per path, excluding classified receipts and results.
                if re.fullmatch(r"(?:.*[-_.])?(?:handoff|report|readme)(?:[-_.].*)?\.(?:txt|md|rst)", name):
                    authored_reports.add(path)
                    report_versions.append(
                        {
                            "at_ms": at,
                            "path": path,
                            "sha256": hashlib.sha256(content.encode()).hexdigest(),
                            "class": classification,
                        }
                    )
            if classification == "unknown" and _units(added):
                ambiguous = True
            if classification in _WORK | {"unknown"} and _units(added):
                pieces.append((classification, path, added))
        for expansion in event.get("expanded", []):
            require(isinstance(expansion, str), "invalid expansion")
            if expansion and expansion not in event.get("changed", {}).values():
                pieces.append(("generated", "template_expansion", expansion))
        # A failed write may have no changed file snapshot. Its attempted text is work.
        if failed and len(argv) == 3 and argv[0] == "write" and not event.get("changed"):
            pieces.append(("authored", "discarded_write", argv[2]))
        if pieces:
            sizes = [_units(p[2]) for p in pieces]
            # Multiple representations in one call may overlap. Preserve both bounds.
            low = max((n for n, p in zip(sizes, pieces, strict=True) if p[0] != "unknown"), default=0)
            high = sum(sizes)
            if low == 0:
                # Comparison/1 requires a positive minimum. Unknown-only work has a
                # separate audit range and blocks work-advantage claims in score().
                low = 1
            if high:
                raw = json.dumps(pieces, ensure_ascii=False, separators=(",", ":")).encode()
                output.append(
                    dict(
                        kind="change",
                        at_ms=event["at_ms"],
                        change_id=f"call-{len(output)}",
                        origin="generated" if all(p[0] == "generated" for p in pieces) else "authored",
                        sha256=hashlib.sha256(raw).hexdigest(),
                        min_units=low,
                        max_units=high,
                    )
                )
        if (
            isinstance(review, dict)
            and review.get("independent") is True
            and review.get("accepted") is True
            and not any(e.get("kind") == "replay" for e in task["events"])
            and review.get("audited_replay_call") == call_no
            and digest(review.get("replay_sha256"))
            and digest(review.get("evidence_sha256"))
            and not failed
            and argv
            and argv[0] in ("python", "python3")
            and digest(review.get("sha256"))
        ):
            output.append(
                dict(
                    kind="replay",
                    at_ms=event["at_ms"],
                    ok=True,
                    sha256=review["replay_sha256"],
                    plan_sha256=review.get("plan_sha256"),
                    evidence_sha256=review.get("evidence_sha256"),
                )
            )
        replay = event.get("replay")
        if isinstance(replay, dict) and replay.get("ok") is True and replay.get("fresh") is True:
            pin = (replay.get("plan_sha256"), replay.get("evidence_sha256"))
            require(all(digest(x) for x in pin), "invalid replay pins")
            flags["duplicate_replay"] |= pin in seen_replays
            seen_replays.add(pin)
            output.append(
                dict(
                    kind="replay",
                    at_ms=event["at_ms"],
                    ok=True,
                    sha256=replay["evidence_sha256"],
                    plan_sha256=pin[0],
                    evidence_sha256=pin[1],
                )
            )
    require(not pending_copies, "unmatched copy evidence")
    if pending:
        require(last_call is not None, "unassigned API wait")
        last_call["api_wait_ms"] += sum(pending)
        if missing_usage:
            last_call["usage"] = None
        elif last_call.get("usage") is not None:
            for k, v in tokens.items():
                last_call["usage"][k] += v - accrued[k]
    flags["repeated_help"] = help_count > 1
    # Names flag possible extra reports. A pinned independent review can
    # distinguish a necessary supplement from a duplicate of covered findings.
    suspected = reports + len(authored_reports) > 1
    flags["extra_report_file"] = bool(authored_reports)
    reviewed = None
    if isinstance(review, dict) and "duplicate_reporting" in review:
        reviewed = review["duplicate_reporting"]
        require(
            type(reviewed) is bool and review.get("independent") is True and digest(review.get("sha256")),
            "invalid reporting review",
        )
        if not reviewed and suspected:
            artifacts = review.get("artifact_classes")
            require(
                isinstance(artifacts, list)
                and all(
                    version["class"] == "authored" and version in artifacts for version in report_versions
                ),
                "report version was not independently reviewed",
            )
    flags["duplicate_reporting"] = reports > 1 or (suspected if reviewed is None else reviewed)
    return (
        {
            "id": task["id"],
            "start_ms": task["start_ms"],
            "end_ms": task["end_ms"],
            "status": task["status"],
            "events": output,
            "independent_review": review,
            "trajectory": {"flags": flags, "artifacts": audit, "ambiguous_work": ambiguous},
        },
        {
            "ambiguous_work": ambiguous,
            "artifacts": audit,
            "flags": flags,
            "tokens": tokens,
            "missing_usage_responses": missing_usage,
        },
    )


def _assemble(freeze, arms, reviews):
    rounds, diagnostics = [], {}
    for rid in (1, 2):
        selected = [a for a in arms if a["round"] == rid]
        require(len(selected) == 3, "three arms required")
        pins = {a.get("randomization_sha256") for a in selected}
        require(len(pins) == 1, "inconsistent randomization")
        rd = {"id": str(rid), "randomization_sha256": pins.pop(), "arms": []}
        for arm in selected:
            tasks = []
            for task in arm["tasks"]:
                key = f"{rid}/{arm['arm']}/{task['id']}"
                t, diagnostics[key] = _task(task, reviews.get(key))
                tasks.append(t)
            setup = arm["end_ms"] - arm["start_ms"] - sum(t["end_ms"] - t["start_ms"] for t in tasks)
            rd["arms"].append(
                dict(
                    name=arm["arm"],
                    provider=freeze.get("provider", "openai"),
                    model=freeze["model"],
                    effort=freeze["effort"],
                    version_sha256=arm.get("version_sha256"),
                    isolated=arm.get("isolated"),
                    trace_complete=arm.get("trace_complete"),
                    start_ms=arm["start_ms"],
                    end_ms=arm["end_ms"],
                    setup_ms=setup,
                    tasks=tasks,
                )
            )
        rounds.append(rd)
    return (
        {
            "schema": "bettong.comparison/1",
            "provider": freeze.get("provider", "openai"),
            "model": freeze["model"],
            "effort": freeze["effort"],
            "freeze_sha256": freeze["sha256"],
            "frozen_at_ms": freeze["frozen_at_ms"],
            "rounds": rounds,
        },
        diagnostics,
    )


def build(freeze, arms, reviews):
    return _assemble(freeze, arms, reviews)[0]


def diagnostics(freeze, arms, reviews):
    return _assemble(freeze, arms, reviews)[1]


# Independent of the comparison/1 score. The supervisor provides a complete,
# authenticated, serial journal and the separate, pre-outcome work roster.
_COUNTERS = ("attempts", "custom_steps", "source_bytes", "decoded_bytes", "returned_bytes")
_PEAKS = ("query_ms", "rss_bytes", "workers")
_LIMITS = {
    "attempts": 65536,
    "workers": 8,
    "source_bytes": 256 << 30,
    "decoded_bytes": 1 << 40,
    "retained_bytes": 1 << 40,
    "elapsed_ms": 86400000,
    "query_ms": 3600000,
}
_METRICS = {*_COUNTERS, *_PEAKS, "elapsed_ms", "retained_bytes", "calls"}
_LABELS = {"role", "stage", "purpose", "operation", "category", "inputs"}
_EVENT = {
    "id",
    "work",
    "attempt",
    "start_ms",
    "end_ms",
    "status",
    "cache_origin",
    "objects",
    *_COUNTERS,
    *_PEAKS,
}


def _bounded(value, depth=0):
    require(depth <= 32, "record too deep")
    if isinstance(value, (list, dict)):
        require(len(value) <= 65536, "collection too large")
        if isinstance(value, dict):
            for key in value:
                require(isinstance(key, str), "invalid key")
                _bounded(key, depth + 1)
        for child in value.values() if isinstance(value, dict) else value:
            _bounded(child, depth + 1)
    elif isinstance(value, str):
        require(len(value.encode()) <= 65536, "text too large")
    else:
        require(value is None or type(value) is bool or (integer(value) and value < 2**53), "invalid counter")


def _pin(value):
    try:
        _bounded(value)
        raw = json.dumps(
            value, sort_keys=True, separators=(",", ":"), allow_nan=False, ensure_ascii=False
        ).encode()
        require(len(raw) <= 8 << 20, "asset too large")
    except (TypeError, ValueError, RecursionError) as exc:
        raise InvalidTrace("bad record encoding") from exc
    return hashlib.sha256(raw).hexdigest()


def _label(name):
    return isinstance(name, str) and re.fullmatch(r"[a-z][a-z0-9_-]{0,63}", name) is not None


def _check_limits(row):
    require(isinstance(row, dict) and row.keys() == _METRICS, "missing budget")
    for key, value in row.items():
        require(integer(value) and 0 < value <= _LIMITS.get(key, value), "invalid budget")


def _charge(totals, call, retained, retry):
    totals["calls"] += 1
    totals["retries"] += int(retry)
    totals["retained_bytes"] += retained
    for name in _COUNTERS:
        totals[name] += call[name]
    for name in _PEAKS:
        totals[name] = max(totals[name], call[name])


def _totals():
    return dict.fromkeys(sorted(_METRICS | {"retries"}), 0)


def audit_work(plan, journal, *, plan_sha256, journal_sha256):
    """Measure all calls against two independently supplied supervisor pins.

    Inputs include the entire history across restarts. A work item is an
    immutable intended call, independent of session, purpose labels and retries.
    The inputs digest must cover original arguments and evidence, never volatile
    IDs. Object entries identify newly retained immutable assets with stable
    storage IDs. The host resolves reservations and records peak use before
    sealing the journal. Missing observations cannot pass as zero usage.
    """
    require(_pin(plan) == plan_sha256 and _pin(journal) == journal_sha256, "stale trace")
    require(
        isinstance(plan, dict)
        and plan.keys() == {"schema", "roles", "aggregate", "retries_per_role", "work"}
        and plan["schema"] == "bettong.work-plan/1",
        "invalid plan",
    )
    roles, work = plan["roles"], plan["work"]
    require(
        isinstance(roles, dict) and roles and "aggregate" not in roles and all(map(_label, roles)),
        "invalid roles",
    )
    require(integer(plan["retries_per_role"]), "invalid retry allowance")
    for budget in [plan["aggregate"], *roles.values()]:
        _check_limits(budget)
    require(isinstance(work, dict) and 0 < len(work) <= 65536, "invalid work roster")
    for name, item in work.items():
        require(
            _label(name)
            and isinstance(item, dict)
            and item.keys() == _LABELS
            and all(_label(item[k]) for k in _LABELS - {"inputs"})
            and digest(item["inputs"]),
            "invalid work item",
        )
        require(
            item["role"] in roles and item["category"] in ("comparable", "independent", "joint"),
            "unassigned work",
        )
    require({v["role"] for v in work.values()} == roles.keys(), "empty role")
    require(
        isinstance(journal, dict)
        and journal.keys() == {"schema", "plan", "start_ms", "end_ms", "calls"}
        and journal["schema"] == "bettong.work-journal/1"
        and journal["plan"] == plan_sha256,
        "wrong journal",
    )
    start, end, calls = journal["start_ms"], journal["end_ms"], journal["calls"]
    require(
        integer(start) and integer(end) and start <= end and isinstance(calls, list) and len(calls) <= 65536,
        "invalid clock or call count",
    )
    aggregate = _totals()
    aggregate["elapsed_ms"] = end - start
    by_role = {role: _totals() for role in roles}
    categories = {}
    seen, attempts, objects, first = {}, {}, {}, {}
    duplicates, attribution = [], []
    complete, completed_bindings = set(), set()
    previous = start
    for call in calls:
        require(
            isinstance(call, dict)
            and call.keys() == _EVENT
            and _label(call["id"])
            and call["id"] not in seen
            and _label(call["work"])
            and call["work"] in work,
            "unknown or repeated call",
        )
        require(
            all(integer(call[k]) for k in (*_COUNTERS, *_PEAKS, "start_ms", "end_ms", "attempt"))
            and previous <= call["start_ms"] <= call["end_ms"] <= end,
            "invalid usage or chronology",
        )
        require(
            call["workers"] and call["rss_bytes"] and call["query_ms"] <= call["end_ms"] - call["start_ms"],
            "missing peak or invalid duration",
        )
        previous = call["end_ms"]
        name = call["work"]
        item = work[name]
        role = item["role"]
        binding = (role, item["operation"], item["inputs"])
        status = call["status"]
        require(
            status in ("completed", "interrupted", "failed") and call["attempt"] == attempts.get(name, 0) + 1,
            "invalid attempt",
        )
        attempts[name] = call["attempt"]
        origin = call["cache_origin"]
        if origin is not None:
            require(_label(origin) and seen.get(origin) == (binding, "completed"), "invalid cached evidence")
        seen[call["id"]] = (binding, status)
        duplicate = binding in completed_bindings
        if duplicate:
            duplicates.append(call["id"])
        if status == "completed":
            complete.add(name)
            completed_bindings.add(binding)
        retained = 0
        require(isinstance(call["objects"], dict), "invalid retention")
        for key, size in call["objects"].items():
            require(digest(key) and integer(size) and objects.get(key, size) == size, "invalid object")
            if key not in objects:
                objects[key] = size
                retained += size
        role_total = by_role[role]
        group = categories.setdefault(item["category"], _totals())
        for total in (aggregate, role_total, group):
            _charge(total, call, retained, call["attempt"] > 1)
        role_total["elapsed_ms"] = previous - first.setdefault(role, call["start_ms"])
        group["elapsed_ms"] += previous - call["start_ms"]
        attribution.append(dict(item, id=call["id"], work=name, attempt=call["attempt"], status=status))
    over = []
    for scope, total, limits in [
        ("aggregate", aggregate, plan["aggregate"]),
        *((r, by_role[r], roles[r]) for r in sorted(roles)),
    ]:
        for metric in sorted(limits):
            if total[metric] > limits[metric]:
                over.append([scope, metric])
        if scope != "aggregate" and total["retries"] > plan["retries_per_role"]:
            over.append([scope, "retries"])
    missing = sorted(work.keys() - complete)
    result = dict(
        schema="bettong.work-cost/1",
        plan=plan_sha256,
        journal=journal_sha256,
        aggregate=aggregate,
        roles=by_role,
        categories=categories,
        attribution=attribution,
        duplicates=duplicates,
        missing=missing,
        overruns=over,
        within_budget=not (missing or duplicates or over),
    )
    _pin(result)
    return result
