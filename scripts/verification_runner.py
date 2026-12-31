"""Run a freshly collected pytest suite in audited, bounded shards."""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import stat
import subprocess
import sys
import tempfile
import time
from collections import Counter
from contextlib import ExitStack
from pathlib import Path

SLOW = {
    "tests/test_evidence_packs.py::test_peak_memory_from_the_check_on_does_not_grow_with_the_population",
    "tests/test_streaming.py::test_peak_memory_does_not_grow_with_the_population",
}


# Approximate elapsed seconds from baseline-prod.log progress timestamps. The
# two opt-in memory tests are scheduled separately and excluded here. These
# estimates affect scheduling only, never selection or acceptance.
FILE_SECONDS = {
    "test_before_freezing.py": 17,
    "test_can_promote.py": 23,
    "test_cli.py": 22,
    "test_declared.py": 35,
    "test_evidence_packs.py": 58,
    "test_example.py": 9,
    "test_held.py": 9,
    "test_lab_cli.py": 6,
    "test_review.py": 7,
    "test_review_recovery.py": 5,
    "test_rules.py": 12,
    "test_second.py": 18,
    "test_second_reader.py": 14,
    "test_streaming.py": 8,
    "test_tables.py": 14,
    "test_worker.py": 6,
    "test_engine_protocol.py": 15,
    "test_packs.py": 10,
    "test_pipeline_population.py": 15,
    "test_pipeline_publication.py": 55,
    "test_problems.py": 14,
    "test_processes.py": 39,
}
# Cargo is a module-scoped fixture: keep its tests in one process.
FILE_GROUPS = {"test_engine_protocol.py", "test_demo.py"}
# These individual cases dominated both 4- and 8-worker runs. Values are
# conservative scheduling estimates, not performance assertions.
OUTLIER_SECONDS = {
    "tests/test_can_promote.py::test_junk_at_any_depth_never_raises[audit]": 25,
    "tests/test_can_promote.py::test_junk_at_any_depth_never_raises[evidence]": 21,
    "tests/test_can_promote.py::test_junk_at_any_depth_never_raises[contract]": 8,
    "tests/test_can_promote.py::test_junk_at_any_depth_never_raises[attestation]": 4,
    "tests/test_can_promote.py::test_junk_at_any_depth_never_raises[regression_results]": 3,
    "tests/test_processes.py::test_damage_gives_the_same_error_with_1_2_and_8_workers": 14,
    "tests/test_processes.py::test_any_number_of_workers_writes_the_same": 9,
    "tests/test_second.py::test_memory_does_not_grow_with_the_population": 9,
    "tests/test_input_diagnostics.py::test_float_paths_use_depth_bounded_workspace_and_keep_paths": 6,
    "tests/test_lean_checker.py::test_good_and_altered_certificates_agree": 5,
}
# Two buckets retain module-fixture locality without making the large file
# an indivisible shard.
BUCKETED_FILES = {"test_evidence_packs.py": 2}
SERIAL_FILES = {"test_second_timing.py"}
SERIAL_TESTS = {
    "tests/test_pipeline_publication.py::test_a_failed_re_decision_stops_qualify_and_attest_and_publishes_nothing"
}


def schedule(collection, workers):
    """Return disjoint ordinary shards and isolated selections in stable order."""
    if not 1 <= workers <= 8:
        raise ValueError("workers must be between 1 and 8")
    from pathlib import PurePosixPath

    serial = [
        node
        for node in collection
        if PurePosixPath(node.split("::", 1)[0]).name in SERIAL_FILES or node.split("[", 1)[0] in SERIAL_TESTS
    ]
    ordinary = [node for node in collection if node not in SLOW and node not in serial]
    counts = Counter(PurePosixPath(node.split("::", 1)[0]).name for node in ordinary)
    groups = {}
    bucket_counts = Counter()
    bucket_for = {}
    for index, node in enumerate(ordinary):
        path = node.split("::", 1)[0]
        filename = PurePosixPath(path).name
        function = node.split("[", 1)[0]
        if filename in FILE_GROUPS:
            key = path
        elif filename in BUCKETED_FILES:
            if function not in bucket_for:
                bucket_for[function] = bucket_counts[path] % BUCKETED_FILES[filename]
                bucket_counts[path] += 1
            key = (path, bucket_for[function])
        else:
            key = node if node in OUTLIER_SECONDS else function
        cost = OUTLIER_SECONDS.get(key, FILE_SECONDS.get(filename, 1.0) / counts[filename])
        groups.setdefault(key, []).append((index, node, cost))
    bins = [[] for _ in range(workers)]
    loads = [0.0] * workers
    for group in sorted(groups.values(), key=lambda g: (-sum(x[2] for x in g), g[0][0])):
        target = min(range(workers), key=lambda i: (loads[i], i))
        bins[target].extend(group)
        loads[target] += sum(item[2] for item in group)
    shards = [[item[1] for item in sorted(group)] for group in bins if group]
    isolated = ([serial] if serial else []) + [[node] for node in collection if node in SLOW]
    return shards, isolated


def execution_plan(collection, workers, slow):
    # The two memory tests measure their own fresh child processes, each in
    # a private tree. Only share the ordinary wave when both fit the cap.
    overlap = slow and workers > len(SLOW)
    shards, isolated = schedule(collection, workers - len(SLOW) if overlap else workers)
    if overlap:
        memory = [group for group in isolated if set(group) <= SLOW]
        isolated = [group for group in isolated if group not in memory]
        shards = memory + shards
    audit_partition(collection, shards, isolated)
    return shards, isolated


def audit_partition(collection, shards, isolated):
    """Refuse missing, duplicated or extraneous test IDs."""
    selected = [item for shard in shards + isolated for item in shard]
    if len(set(collection)) != len(collection) or Counter(selected) != Counter(collection):
        raise RuntimeError("shards do not partition the complete collection")


# Pytest imports this module in child processes. A worker validates its full
# collection before selecting assigned IDs, and records every terminal result.
def pytest_collection_modifyitems(session, config, items):
    mode = os.environ.get("BETTONG_VERIFY_MODE")
    if not mode:
        return
    ids = [item.nodeid for item in items]
    path = Path(os.environ["BETTONG_VERIFY_DATA"])
    if mode == "collect":
        path.write_text(json.dumps(ids), encoding="utf-8")
        return
    expected = json.loads(path.read_text(encoding="utf-8"))
    if ids != expected["collection"]:
        raise RuntimeError("worker collection differs from the original collection")
    chosen = set(expected["selected"])
    items[:] = [item for item in items if item.nodeid in chosen]
    if len(items) != len(chosen):
        raise RuntimeError("worker selection is incomplete")


def pytest_runtest_logreport(report):
    if os.environ.get("BETTONG_VERIFY_MODE") != "worker":
        return
    # A failure in setup or teardown is as significant as a failed call.
    results = _results
    results.setdefault(report.nodeid, []).append(
        [report.when, report.outcome, str(report.longrepr) if report.skipped else ""]
    )


_results = {}


def pytest_sessionfinish(session, exitstatus):
    if os.environ.get("BETTONG_VERIFY_MODE") == "worker":
        Path(os.environ["BETTONG_VERIFY_RESULT"]).write_text(json.dumps(_results), encoding="utf-8")


def allowed_skip(nodeid, reason, slow, lean_required):
    if nodeid in SLOW and not slow and "slow; set BETTONG_SLOW=1" in reason:
        return True
    if (
        not lean_required
        and (
            nodeid.startswith(("tests/test_lean_checker.py::", "tests/test_lean_conclusions.py::"))
            or nodeid
            == "tests/test_report_proof.py::test_actual_lean_checker_rejects_swapped_and_substituted_answers"
            or nodeid == "tests/test_declared.py::test_the_proven_checker_accepts_a_whole_investigation"
            or nodeid.partition("[")[0]
            in {
                "tests/test_stream_certificates.py::test_certificates_checked_by_lean",
                "tests/test_stream_certificates.py::test_max_plateau_and_mixed_selected_values",
                "tests/test_stream_certificates.py::test_certificate_checks_flush_and_receipt_actual_checker",
                "tests/test_stream_certificates.py::test_allocation_limits_and_expired_deadline",
            }
        )
        and "the Lean checker is not built" in reason
    ):
        return True
    return False


def run(tier, workers):
    root = Path(__file__).resolve().parent.parent
    lock_dir = root / ".pytest_cache"
    lock_dir.mkdir(mode=0o700, exist_ok=True)
    directory_fd = os.open(lock_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        lock_fd = os.open(
            "bettong-verification.lock",
            os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW,
            0o600,
            dir_fd=directory_fd,
        )
    finally:
        os.close(directory_fd)
    with os.fdopen(lock_fd, "r+") as lock:
        info = os.fstat(lock.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.getuid():
            raise RuntimeError("unsafe verification lock file")
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SystemExit("Another full-suite verification is running") from None
        with tempfile.TemporaryDirectory(prefix="bettong-verify-") as directory:
            tmp = Path(directory)
            env = os.environ.copy()
            # Uncontrolled pytest configuration could silently omit or alter tests.
            for key in ("PYTEST_ADDOPTS", "PYTEST_PLUGINS"):
                env.pop(key, None)
            env["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"
            env["PYTHONPATH"] = str(root / "scripts") + os.pathsep + env.get("PYTHONPATH", "")
            slow = tier == "full" or env.get("BETTONG_SLOW") == "1"
            lean_required = env.get("BETTONG_LEAN_REQUIRED") == "1"
            env["BETTONG_SLOW"] = "1" if slow else "0"
            collection_file = tmp / "collection.json"
            collect_env = env | {
                "BETTONG_VERIFY_MODE": "collect",
                "BETTONG_VERIFY_DATA": str(collection_file),
            }
            command = [sys.executable, "-m", "pytest", "-p", "verification_runner"]
            started = time.monotonic()
            subprocess.run(
                command
                + [
                    "--collect-only",
                    "-q",
                    "-o",
                    f"cache_dir={tmp / 'collection-cache'}",
                ],
                env=collect_env,
                check=True,
                stdout=subprocess.DEVNULL,
            )
            collection = json.loads(collection_file.read_text(encoding="utf-8"))
            if not collection or len(set(collection)) != len(collection) or not SLOW.issubset(collection):
                raise RuntimeError("collection is empty, duplicated, or missing a required memory test")
            shards, isolated = execution_plan(collection, workers, slow)

            def launch(stack, index, selected):
                data, result, output = (
                    tmp / f"{index}-{name}" for name in ("data.json", "result.json", "output.log")
                )
                data.write_text(
                    json.dumps({"collection": collection, "selected": selected}),
                    encoding="utf-8",
                )
                worker_env = env | {
                    "BETTONG_VERIFY_MODE": "worker",
                    "BETTONG_VERIFY_DATA": str(data),
                    "BETTONG_VERIFY_RESULT": str(result),
                }
                stream = stack.enter_context(output.open("w", encoding="utf-8"))
                proc = subprocess.Popen(
                    command
                    + [
                        "-q",
                        "--durations=100",
                        *(["-s"] if set(selected) <= SLOW else []),
                        "--basetemp",
                        str(tmp / f"base-{index}"),
                        "-o",
                        f"cache_dir={tmp / f'cache-{index}'}",
                    ],
                    env=worker_env,
                    stdout=stream,
                    stderr=subprocess.STDOUT,
                )
                stack.enter_context(proc)
                return proc, stream, result, output, selected

            def finish(job):
                proc, stream, result, output, selected = job
                code = proc.wait()
                stream.close()
                print(output.read_text(encoding="utf-8"), flush=True)
                if code or not result.exists():
                    raise RuntimeError(f"pytest shard failed with exit code {code}")
                records = json.loads(result.read_text(encoding="utf-8"))
                if set(records) != set(selected):
                    raise RuntimeError("pytest did not report every selected test")
                for node, reports in records.items():
                    if any(outcome == "failed" for _, outcome, _ in reports):
                        raise RuntimeError(f"failed test: {node}")
                    skips = [reason for _, outcome, reason in reports if outcome == "skipped"]
                    if skips:
                        if not all(allowed_skip(node, reason, slow, lean_required) for reason in skips):
                            raise RuntimeError(f"unexpected skip: {node}: {skips}")
                    elif not any(when == "call" and outcome == "passed" for when, outcome, _ in reports):
                        raise RuntimeError(f"missing passing call: {node}")
                return sum(
                    any(outcome == "skipped" for _, outcome, _ in reports) for reports in records.values()
                )

            def wave(start, groups):
                # Keep ownership of every launched child even if starting a
                # later one fails or a result is malformed.
                errors, skipped = [], 0
                with ExitStack() as stack:
                    jobs = [launch(stack, i, group) for i, group in enumerate(groups, start)]
                    for job in jobs:
                        try:
                            skipped += finish(job)
                        except (RuntimeError, OSError, ValueError) as exc:
                            errors.append(str(exc))
                if errors:
                    raise RuntimeError("; ".join(errors))
                return skipped

            skipped = wave(0, shards)
            for i, shard in enumerate(isolated, len(shards)):
                skipped += wave(i, [shard])
            print(
                f"{tier}: {len(collection)} collected, {len(collection) - skipped} passed, {skipped} skipped; {time.monotonic() - started:.2f}s",
                flush=True,
            )


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--tier", choices=("routine", "full"), required=True)
    parser.add_argument("--workers", type=int, default=4, choices=range(1, 9))
    args = parser.parse_args()
    run(args.tier, args.workers)


if __name__ == "__main__":
    main()
