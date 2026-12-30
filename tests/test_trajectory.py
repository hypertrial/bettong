"""Pinned synthetic scoring examples for concurrent trajectory accounting."""

import base64
import copy
import hashlib
import importlib.util
from pathlib import Path

import pytest

spec = importlib.util.spec_from_file_location(
    "trajectory", Path(__file__).resolve().parents[1] / "scripts" / "trajectory.py"
)
trajectory = importlib.util.module_from_spec(spec)
spec.loader.exec_module(trajectory)

PIN = "a" * 64
PIN2 = "b" * 64


def call(at, argv, **extra):
    return {
        "kind": "call",
        "at_ms": at,
        "argv": argv,
        "exit_status": "exit=0",
        "stdout_b64": base64.b64encode(b"ok").decode(),
        "stderr_b64": "",
        **extra,
    }


def test_worked_attribution_and_discovery():
    task = {
        "id": "one",
        "start_ms": 0,
        "end_ms": 30,
        "status": "complete",
        "initial_files": {},
        "events": [
            {"kind": "api", "at_ms": 1, "wait_ms": 1},
            call(
                2,
                ["bettong", "--schema"],
                changed={"data.json": "1234", "config.json": "abc"},
                artifact_classes={"data.json": "raw_result", "config.json": "generated"},
                expanded=["abc"],
            ),
            call(3, ["bettong", "--schema"]),
            call(
                4,
                ["write", "copy.py", "x"],
                changed={"copy.py": "x"},
                artifact_classes={"copy.py": "unchanged_copy"},
            ),
            call(5, ["python", "-c", "x = 1"]),
            call(6, ["python", "-c", "x = 1"]),
            call(7, ["write", "bad.py", "xy"], exit_status="exit=1"),
        ],
    }
    converted, audit = trajectory._task(task, None)
    metrics = trajectory.task_metrics(converted, 0)
    # An identical expansion and published configuration count once.
    # Inline script = 3; discarded failed write = 2. Unchanged copy and data = 0.
    assert (metrics["custom_min"], metrics["custom_max"]) == (8, 8)
    assert metrics["calls"] == 6
    assert metrics["discovery_bytes"] == 2 * len("okexit=0") + len("okexit=1")
    assert metrics["api_wait_ms"] == 1
    assert audit["flags"]["repeated_discovery"] and audit["flags"]["script"]
    assert not audit["ambiguous_work"]


def marker(kind, at):
    return {"kind": kind, "at_ms": at, "ok": True, "sha256": PIN}


def sample_bundle():
    rounds = []
    for r in range(2):
        start = 100 + 1000 * r
        arms = []
        for name, shift in (("standalone", 0), ("baseline", 1), ("candidate", 2)):
            tasks = []
            for i in range(4):
                st = start + shift + i * 20
                change = {
                    "kind": "change",
                    "at_ms": st + 2,
                    "change_id": str(i),
                    "origin": "authored",
                    "sha256": PIN,
                    "min_units": 2 if name != "candidate" else 1,
                    "max_units": 2 if name != "candidate" else 1,
                }
                events = [
                    marker("plan", st),
                    marker("freeze", st),
                    marker("reference", st),
                    {
                        **call(st + 1, ["x"]),
                        "discovery": False,
                        "help": False,
                        "api_wait_ms": 0,
                        "usage": None,
                    },
                    change,
                    marker("outcome", st + 3),
                    marker("replay", st + 4),
                    marker("handoff", st + 5),
                ]
                tasks.append(
                    {
                        "id": str(i),
                        "start_ms": st,
                        "end_ms": st + 10,
                        "events": events,
                        "status": "complete",
                        "trajectory": {"ambiguous_work": False},
                        "independent_review": {
                            "independent": True,
                            "accepted": True,
                            "proofs_replayed": True,
                            "sha256": PIN,
                            "elapsed_ms": 1,
                        },
                    }
                )
            arms.append(
                {
                    "name": name,
                    "provider": "p",
                    "model": "m",
                    "effort": "e",
                    "version_sha256": PIN,
                    "isolated": True,
                    "trace_complete": True,
                    "start_ms": start + shift,
                    "end_ms": start + shift + 70,
                    "setup_ms": 30,
                    "tasks": tasks,
                }
            )
        rounds.append({"id": str(r), "randomization_sha256": PIN if r == 0 else PIN2, "arms": arms})
    return {
        "schema": "bettong.comparison/1",
        "provider": "p",
        "model": "m",
        "effort": "e",
        "freeze_sha256": PIN,
        "frozen_at_ms": 0,
        "rounds": rounds,
    }


def test_concurrent_score_and_refusals():
    bundle = sample_bundle()
    result = trajectory.score(bundle)
    assert result["rounds"][0]["three_way_overlap_ms"] == 68
    assert result["rounds"][0]["candidate_totals"]["calls"] == 4
    assert result["rounds"][0]["less_custom_work"]
    assert not result["accepted"]  # independent host evidence is still required
    broken = copy.deepcopy(bundle)
    broken["rounds"][1]["arms"][0]["start_ms"] = 101
    with pytest.raises(trajectory.InvalidTrace):
        trajectory.score(broken)
    broken = copy.deepcopy(bundle)
    broken["rounds"][0]["arms"][0]["tasks"][0]["trajectory"]["ambiguous_work"] = True
    assert not trajectory.score(broken)["rounds"][0]["less_custom_work"]


def test_unknown_outputs_and_fresh_replay():
    replay = {"ok": True, "fresh": True, "plan_sha256": PIN, "evidence_sha256": PIN2}
    task = {
        "id": "x",
        "start_ms": 0,
        "end_ms": 10,
        "status": "complete",
        "initial_files": {},
        "events": [
            call(1, ["write", "x.json", "{}"], changed={"x.json": "{}"}),
            call(2, ["bettong", "verify"], replay=replay),
            call(3, ["bettong", "lookup"], replay={**replay, "fresh": False}),
            call(4, ["bettong", "verify"], replay=replay),
        ],
    }
    result, audit = trajectory._task(task, None)
    assert audit["ambiguous_work"] and audit["flags"]["duplicate_replay"]
    assert sum(e["kind"] == "replay" for e in result["events"]) == 2


def test_review_binds_all_pins_and_counts_final_usage():
    task = sample_bundle()["rounds"][0]["arms"][0]["tasks"][0]
    review = task["independent_review"]
    for field in ("plan_sha256", "native_plan_sha256", "replay_sha256", "handoff_sha256", "evidence_sha256"):
        review[field] = PIN
    replay = next(e for e in task["events"] if e["kind"] == "replay")
    replay.update(plan_sha256=PIN, evidence_sha256=PIN)
    assert trajectory.task_metrics(task, 0)["accepted"]
    for key in ("plan_sha256", "native_plan_sha256", "replay_sha256", "evidence_sha256", "handoff_sha256"):
        swapped = copy.deepcopy(task)
        swapped["independent_review"][key] = PIN2
        assert not trajectory.task_metrics(swapped, 0)["accepted"]
    api = {
        "kind": "api",
        "at_ms": 1,
        "wait_ms": 1,
        "usage": {"input_tokens": 11, "output_tokens": 4, "input_tokens_details": {"cached_tokens": 3}},
    }
    raw = {
        "id": "one",
        "start_ms": 0,
        "end_ms": 5,
        "status": "complete",
        "initial_files": {},
        "events": [api, call(2, ["ls"]), api | {"at_ms": 4}],
    }
    translated, _ = trajectory._task(raw, None)
    result = trajectory.task_metrics(translated, 0)
    assert result["api_wait_ms"] == 2
    assert result["usage"] == {
        "cached_input_tokens": 6,
        "uncached_input_tokens": 16,
        "output_tokens": 8,
        "cost": None,
    }


@pytest.mark.parametrize("delete_first", [False, True])
def test_existing_work_copy_and_rename_across_paths(delete_first):
    changes = {"repair.py": None, "backup.py": "abc"}
    if not delete_first:
        changes = dict(reversed(list(changes.items())))
    task = {
        "id": "copy",
        "start_ms": 0,
        "end_ms": 10,
        "status": "complete",
        "initial_files": {"backup.py": "xyz"},
        "events": [
            call(
                1,
                ["execute-revision"],
                changed={"repair.py": "abc"},
                artifact_classes={"repair.py": "generated"},
            ),
            call(2, ["copy"], changed={"initial.py": "abc"}, artifact_classes={"initial.py": "authored"}),
            call(3, ["rename"], changed=changes, artifact_classes={"backup.py": "authored"}),
            call(4, ["edit"], changed={"backup.py": "abcd"}, artifact_classes={"backup.py": "authored"}),
        ],
    }
    review = {
        "independent": True,
        "copies": [
            {
                "path": name,
                "source": "repair.py",
                "sha256": hashlib.sha256(b"abc").hexdigest(),
                "at_ms": i,
                "call": i,
            }
            for i, name in ((2, "initial.py"), (3, "backup.py"))
        ],
    }
    converted, audit = trajectory._task(task, review)
    assert [a["class"] for a in audit["artifacts"]] == [
        "generated",
        "unchanged_copy",
        "unchanged_copy",
        "authored",
    ]
    assert sum(e["max_units"] for e in converted["events"] if e["kind"] == "change") == 4
    # Equal text without a verified copy is charged for each authored edit.
    independent, _ = trajectory._task(task, None)
    assert sum(e["max_units"] for e in independent["events"] if e["kind"] == "change") == 10
    review["copies"][0]["sha256"] = PIN
    with pytest.raises(trajectory.InvalidTrace, match="copy evidence"):
        trajectory._task(task, review)


def test_disposable_copy_cleanup_preserves_original_deletion_charge():
    task = {
        "id": "copy",
        "start_ms": 0,
        "end_ms": 10,
        "status": "complete",
        "initial_files": {"old.py": "abc"},
        "events": [
            call(1, ["copy"], changed={"temp.py": "abc"}, artifact_classes={"temp.py": "unchanged_copy"}),
            call(2, ["delete"], changed={"temp.py": None}),
            call(3, ["delete"], changed={"old.py": None}),
        ],
    }
    converted, _ = trajectory._task(task, None)
    assert [(e["at_ms"], e["max_units"]) for e in converted["events"] if e["kind"] == "change"] == [(3, 3)]


@pytest.mark.parametrize("delete_first", [False, True])
def test_reviewed_initial_move_has_no_authored_deletion(delete_first):
    changes = {"original.py": None, "working.py": "abc"}
    if not delete_first:
        changes = dict(reversed(list(changes.items())))
    task = {
        "id": "move",
        "start_ms": 0,
        "end_ms": 10,
        "status": "complete",
        "initial_files": {"original.py": "abc"},
        "events": [call(1, ["move"], changed=changes, artifact_classes={"working.py": "authored"})],
    }
    item = {
        "path": "working.py",
        "source": "original.py",
        "sha256": hashlib.sha256(b"abc").hexdigest(),
        "at_ms": 1,
        "call": 1,
    }
    review = {"independent": True, "copies": [item]}
    converted, _ = trajectory._task(task, review)
    assert not any(e["kind"] == "change" for e in converted["events"])
    for bad in ([item, item], [item | {"call": 2}], [item | {"at_ms": 2}], [item | {"call": True}]):
        with pytest.raises(trajectory.InvalidTrace, match="copy evidence"):
            trajectory._task(task, review | {"copies": bad})


@pytest.mark.parametrize(
    "argv",
    [
        ["cat", "snapshot.json"],
        ["wc", "-l", "records.csv"],
        ["sha256sum", "records.csv"],
        ["python", "-c", "import json; d=json.load(open('snapshot.json')); print(d['studies'])"],
        ["python3.12", "-c", "from pathlib import Path; print(Path('source').read_bytes())"],
        ["python", "inspect_inputs.py"],
    ],
)
def test_probe_discovery_includes_python_and_shell_reads(argv):
    assert trajectory._classify_call(call(1, argv)) == (True, False)
    assert trajectory._classify_call(call(1, ["python", "calculate.py"], changed={"out.csv": "1"})) == (
        False,
        False,
    )
    assert trajectory._classify_call(
        call(1, ["python", "calculate.py"], changed={"partial": "1"}, exit_status="exit=2")
    ) == (True, False)


@pytest.mark.parametrize(
    ("path", "kind", "flag"),
    [
        ("handoff.txt", "authored", True),
        ("job/README-revision.md", "authored", True),
        ("HANDOFF.txt", "unknown", True),
        ("report.txt", "raw_result", False),
        ("handoff.md", "proof_receipt", False),
        ("census_supplement.json", "raw_result", False),
        ("check.py", "authored", False),
        (None, None, False),
    ],
)
def test_authored_handoff_with_one_final_marker(path, kind, flag):
    events = [marker("handoff", 5)]
    if path:
        events.insert(0, call(2, ["write", path, "a"], changed={path: "a"}, artifact_classes={path: kind}))
    task = {
        "id": "job",
        "start_ms": 0,
        "end_ms": 8,
        "initial_files": {},
        "events": events,
        "status": "complete",
    }
    converted, audit = trajectory._task(task, None)
    assert audit["flags"]["duplicate_reporting"] is flag
    assert audit["flags"]["script"] is (path == "check.py")
    assert converted["trajectory"]["flags"] == audit["flags"]


@pytest.mark.parametrize("reason", ["flag", "handoff", "duplicate_reporting"])
def test_duplicate_report_blocks_round_without_changing_scientific_review(reason):
    bundle = sample_bundle()
    candidate = next(a for a in bundle["rounds"][0]["arms"] if a["name"] == "candidate")
    for arm in bundle["rounds"][0]["arms"]:
        for task in arm["tasks"]:
            replay = next(e for e in task["events"] if e["kind"] == "replay")
            replay.update(plan_sha256=PIN, evidence_sha256=PIN)
            for key in (
                "plan_sha256",
                "native_plan_sha256",
                "replay_sha256",
                "handoff_sha256",
                "evidence_sha256",
            ):
                task["independent_review"][key] = PIN
    standalone = next(a for a in bundle["rounds"][0]["arms"] if a["name"] == "standalone")
    standalone["end_ms"] += 4
    standalone["setup_ms"] += 4
    before = trajectory.score(bundle)["rounds"][0]
    assert before["thresholds_met"]
    target = candidate["tasks"][0]
    if reason == "flag":
        target["trajectory"]["flags"] = {"duplicate_reporting": True}
    else:
        target["events"].append(marker(reason, target["end_ms"]))
    after = trajectory.score(bundle)["rounds"][0]
    assert after["candidate_duplicate_reports"] == ["0"] and not after["thresholds_met"]
    assert (
        before["arms"]["candidate"]["tasks"]["0"]["accepted"]
        == after["arms"]["candidate"]["tasks"]["0"]["accepted"]
    )


def test_only_independent_review_can_clear_suspected_supplement():
    write = call(
        2,
        ["write", "report.md", "uncovered"],
        changed={"report.md": "uncovered"},
        artifact_classes={"report.md": "authored"},
    )
    task = {
        "id": "job",
        "start_ms": 0,
        "end_ms": 8,
        "initial_files": {},
        "events": [write, marker("handoff", 5)],
        "status": "complete",
    }
    review = {"independent": True, "sha256": PIN, "duplicate_reporting": False}
    review["artifact_classes"] = [
        {
            "at_ms": 2,
            "path": "report.md",
            "sha256": hashlib.sha256(b"uncovered").hexdigest(),
            "class": "authored",
        }
    ]
    for path in ("report.md", "other-handoff.txt"):
        changed = copy.deepcopy(task)
        changed["events"][0]["changed"][path] = "altered"
        changed["events"][0]["artifact_classes"][path] = "authored"
        with pytest.raises(trajectory.InvalidTrace):
            trajectory._task(changed, review)
    flags = trajectory._task(task, review)[1]["flags"]
    assert flags["extra_report_file"] and not flags["duplicate_reporting"]
    for change in ({"independent": False}, {"sha256": None}, {"duplicate_reporting": 0}):
        with pytest.raises(trajectory.InvalidTrace):
            trajectory._task(task, review | change)
    task["events"].append(marker("handoff", 6))
    assert trajectory._task(task, review)[1]["flags"]["duplicate_reporting"]


@pytest.mark.parametrize(
    ("updated", "status"),
    [("scope", "exit=0"), ("scope and extras", "exit=1"), ("scope   details", "exit=0")],
)
def test_reporting_clearance_requires_all_persisted_versions(updated, status):
    path = "handoff.txt"
    old = "scope details"
    writes = [
        call(1, ["write", path, old], changed={path: old}, artifact_classes={path: "authored"}),
        call(
            2,
            ["write", path, updated],
            changed={path: updated},
            artifact_classes={path: "authored"},
            exit_status=status,
        ),
    ]
    task = {
        "id": "job",
        "start_ms": 0,
        "end_ms": 8,
        "initial_files": {},
        "events": [*writes, marker("handoff", 5)],
        "status": "complete",
    }
    versions = [
        {"at_ms": i, "path": path, "class": "authored", "sha256": hashlib.sha256(text.encode()).hexdigest()}
        for i, text in enumerate([old, updated], 1)
    ]
    review = {"independent": True, "sha256": PIN, "duplicate_reporting": False, "artifact_classes": versions}
    with pytest.raises(trajectory.InvalidTrace):
        trajectory._task(task, review | {"artifact_classes": versions[:1]})
    assert not trajectory._task(task, review)[1]["flags"]["duplicate_reporting"]
