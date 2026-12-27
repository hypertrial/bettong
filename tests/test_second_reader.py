"""The second reader in the pipeline, from freeze to the replay kit. tests/test_second.py tests second.py alone.

The second reader here is PUPPET: it writes the lines that plan.json beside the contract names, so a test says
exactly what the second reader reads, and can change that between two phases. Each of its runs is noted in
plan.json.runs, with its pid and environment. The first reader is that of tests/lab.py.
"""

import contextlib
import copy
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from lab import (
    CASES,
    VERIFIER,
    Lab,
    Reader,
    UnitLean,
    adapters,
    asset,
    evidence_packs,
    independent,
    pairs,
    patched,
    publishable,
    reading,
    refused,
    remembered_events,
    write_redecider,
)
from test_declared import with_second
from test_lab_cli import OPERATOR, WINDOW, make_lab, phases, verb

from bettong import pipeline, second, worker
from bettong.canonical import canonical_json_bytes, digest_of, load_json, sha256_hex
from bettong.contracts import load_contract
from bettong.leanbridge import LeanBridge
from bettong.ledger import STATEMENTS, Actor
from bettong.publication import claim_digest_for
from bettong.replaykit import _build_replay_kit, verify_replay_kit
from bettong.scaffold import init_investigation
from bettong.store import Store
from bettong.testing import exploratory_contract

TESTS = Path(__file__).parent
COMPARE, CHECK, AUDIT = "compare_readers", "check_population", "build_audit_report"
QUALIFY, CANDIDATE = "qualify_investigation", "build_publication_candidate"
ATTEST, PROMOTE = "attest_publication", "promote_publication"
Said = dict[str, Any]

PUPPET = """\
import json, os, signal, sys, time

plan_path, job_path = json.loads(sys.argv[1])["plan"], sys.argv[-1]
with open(plan_path, encoding="utf-8") as handle:
    plan = json.load(handle)
with open(job_path, encoding="utf-8") as handle:
    job = json.load(handle)
note = {"pid": os.getpid(), "env": dict(os.environ), "script": os.path.abspath(__file__), "job": job}
note["stdin"] = sys.stdin.read()
with open(plan_path + ".runs", "a", encoding="utf-8") as log:
    log.write(json.dumps(note) + "\\n")
with open(plan_path + ".runs", encoding="utf-8") as log:
    if sum(1 for _ in log) > plan.get("after", 1):
        plan |= plan.get("later", {})
do = plan.get("do", "")
sys.stderr.write(plan.get("stderr", ""))
sys.stderr.flush()
if do == "write sources":
    for source in job["sources"]:
        os.chmod(source["path"], 0o600)
        with open(source["path"], "a", encoding="utf-8") as handle:
            handle.write("changed by the second reader")
if do == "none":
    sys.exit(0)
target = job["output"] + ".real" if do == "link" else job["output"]
shas = {source["id"]: source["sha256"] for source in job["sources"]}
with open(target, "w", encoding="utf-8") as output:
    for line in plan["lines"]:
        if "verdicts" in line and not job.get("verdicts", True) and not plan.get("premature"):
            continue
        if "rows" in line:
            line["rows"][2] = shas[line["rows"][2]]
        output.write(json.dumps(line) + "\\n")
    if do == "half":
        output.write('{"pairs": ["mea')
    if do == "flood":
        output.write("x" * 65536)
if do == "link":
    os.symlink(target, job["output"])
if do in ("sleep", "flood"):
    time.sleep(plan["seconds"])
if do == "kill":
    os.kill(os.getpid(), signal.SIGKILL)
sys.exit(plan.get("exit", 0))
"""


@pytest.fixture(scope="module", autouse=True)
def quick_ledger() -> Iterator[None]:
    with remembered_events():
        yield


@pytest.fixture(autouse=True)
def temp(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Where the second reader's private folders go. None may be left."""
    folder = tmp_path / "temp"
    folder.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(folder))
    return folder


def honest() -> Said:
    """What a correct second reader reads of the sources of tests/lab.py."""
    one = [{"n": "1", "reading": "1"}, {"n": "2", "reading": "3"}]
    return {
        "rows": {
            "widget-1": {"published": [{"mean": "2"}], "readings": one},
            "widget-2": {"published": [{"mean": "5/2"}], "readings": [{"n": "1", "reading": "2"}]},
            "widget-3": {"published": [{"mean": ""}]},
        },
        "pairs": list(CASES),
        "verdicts": {"widget-1": "SAT", "widget-2": "UNSAT", "widget-3": "UNAVAILABLE"},
    }


def lines(said: Said) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for unit, tables in said["rows"].items():
        source = "archive" if unit == "widget-3" else "feed"
        out += [{"rows": [unit, table, source, values]} for table, values in tables.items()]
    return [*out, {"pairs": ["mean", said["pairs"]]}, {"verdicts": ["mean", said["verdicts"]]}]


def with_verdicts(**words: str) -> Said:
    said = honest()
    said["verdicts"] |= {f"widget-{name[1:]}": word for name, word in words.items()}
    return said


def tell(root: Path, said: Said | None = None, **plan: Any) -> None:
    """What the second reader in root does from now on; plan["later"] changes that from its second run on."""
    plan.setdefault("lines", lines(said or honest()))
    (root / "plan.json").write_text(json.dumps(plan), encoding="utf-8")


def program(root: Path, *, timeout: int = 60, first: str = sys.executable) -> dict[str, Any]:
    """Write PUPPET in root, and return the contract's second_reader for it."""
    (root / "puppet.py").write_text(PUPPET, encoding="utf-8")
    return {
        "command": [first, "puppet.py", json.dumps({"plan": str(root / "plan.json")})],
        "files": [{"path": "puppet.py", "sha256": sha256_hex(PUPPET.encode())}],
        "timeout_seconds": timeout,
    }


def make(root: Path, *, timeout: int = 60, first: str = sys.executable, **changes: Any) -> Lab:
    """A frozen lab that can be promoted, whose second reader is PUPPET, telling the truth."""
    root.mkdir(exist_ok=True)
    lab = publishable(root, second_reader=program(root, timeout=timeout, first=first), **changes)
    tell(root)
    return lab


def ran(lab: Lab) -> list[dict[str, Any]]:
    """The runs of the second reader."""
    path = lab.root / "plan.json.runs"
    return (
        [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []
    )


def first_reader(change: Callable[[list[dict[str, Any]]], list[dict[str, Any]]]) -> Any:
    """The lab's reader with change applied to the rows of each file."""
    expected = patched(Reader, expected_units=lambda self, contract: pairs(list(CASES)))
    return patched(type(expected), decode=type(reading(change)).decode)


def gone(pid: int, seconds: float = 3) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        time.sleep(0.01)
    return False


def failed_outputs(lab: Lab, code: str) -> dict[str, str]:
    """The outputs of the last event, which must be the refusal named."""
    event = lab.ledger.events()[-1]
    assert event["status"] != "ok" and code in json.dumps(event), event
    return event["outputs"]


def differences(lab: Lab, **changes: Any) -> dict[str, Any]:
    """Compare, expect a disagreement before any verdict, and return the differences kept."""
    with lab.open(**changes) as run:
        lab.advance(run, "validate_population")
        refused("readers_disagree", lab.phase, run, COMPARE)
        kept = run.store.get_asset(failed_outputs(lab, "readers_disagree")["second"])
        assert "second" not in run.state.digests
        refused("phase_out_of_order", lab.phase, run, CHECK)
    return kept["differences"]


def both(only_ours: int, only_theirs: int) -> dict[str, int]:
    return {"only_ours": only_ours, "only_theirs": only_theirs}


# Rows and pairs


def test_two_opposite_errors_that_cancel_in_every_total(tmp_path: Path) -> None:
    lab = make(tmp_path / "lab")
    said = honest()
    said["rows"]["widget-1"]["readings"][0]["reading"] = "2"  # one more here
    said["rows"]["widget-2"]["readings"][0]["reading"] = "1"  # one less there: rows and sums are unchanged
    tell(lab.root, said)

    found = differences(lab)

    assert found["rows"]["counts"] == {"readings": both(2, 2)}
    assert found["pairs"] == {"counts": {}, "first": []}
    first = json.dumps(found["rows"]["first"])
    assert "widget-1" in first and "widget-2" in first


def test_one_wrong_value_is_located(tmp_path: Path) -> None:
    lab = make(tmp_path / "lab")
    said = honest()
    said["rows"]["widget-2"]["readings"][0]["reading"] = "7"
    tell(lab.root, said)

    found = differences(lab)["rows"]

    assert found["counts"] == {"readings": both(1, 1)}
    text = [json.dumps(item) for item in found["first"]]
    assert len(text) == 2 and all("widget-2" in item for item in text)
    assert sum('"7"' in item for item in text) == 1


def doubled(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    twice = [row for row in rows if row["unit_ref"] == "widget-1" and row["table"] == "published"]
    return rows + [{**row, "ref": "row 99"} for row in twice]


@pytest.mark.parametrize("who", ["second", "first"])
def test_one_lost_duplicate_row(tmp_path: Path, who: str) -> None:
    lab = make(tmp_path / "lab")
    if who == "second":  # the file holds the row twice, and only the first reader sees both
        lab.adapters["reader"] = first_reader(doubled)
    else:
        said = honest()
        said["rows"]["widget-1"]["published"] *= 2
        tell(lab.root, said)

    found = differences(lab)["rows"]

    assert found["counts"] == {"published": both(1, 0) if who == "second" else both(0, 1)}


@pytest.mark.parametrize(
    ("units", "counts"),
    [
        ([*CASES, "widget-4"], both(0, 1)),
        (["widget-1", "widget-2"], both(1, 0)),
        (["widget-1", "widget-2", "widget-9"], both(1, 1)),
    ],
    ids=["only theirs", "only ours", "one for another"],
)
def test_a_pair_that_only_one_reader_expects(
    tmp_path: Path, units: list[str], counts: dict[str, int]
) -> None:
    lab = make(tmp_path / "lab")
    said = honest()
    said["pairs"] = units
    said["verdicts"] = {unit: "UNKNOWN" for unit in units}
    tell(lab.root, said)

    found = differences(lab)

    assert found["rows"]["counts"] == {}
    assert found["pairs"]["counts"] == {"mean": counts}


@pytest.mark.parametrize(
    "text", ["2.0", "02", "4/2", "2\t", ""], ids=["decimal", "zero", "ratio", "tab", "empty"]
)
def test_a_number_that_is_equal_in_value_but_not_in_text_differs(tmp_path: Path, text: str) -> None:
    lab = make(tmp_path / "lab")
    said = honest()
    said["rows"]["widget-1"]["published"] = [{"mean": text}]
    tell(lab.root, said)

    assert differences(lab)["rows"]["counts"] == {"published": both(1, 1)}


def test_spaces_at_the_ends_of_a_value_block_decisions(tmp_path: Path) -> None:
    lab = make(tmp_path / "lab")
    lab.adapters["reader"] = first_reader(
        lambda rows: [
            {**row, "values": {name: f"{value} " for name, value in row["values"].items()}} for row in rows
        ]
    )
    said = honest()
    said["rows"]["widget-1"]["published"] = [{"mean": "  2"}]
    tell(lab.root, said)

    found = differences(lab)
    assert found["rows"]["counts"] == {"published": both(3, 3), "readings": both(3, 3)}
    assert found["pairs"] == {"counts": {}, "first": []}
    assert all(event["phase"] != "results_started" for event in lab.ledger.events())


@pytest.mark.parametrize(("theirs", "agrees"), [("NA", True), ("", False), ("0", False), ("na", False)])
def test_missing_codes_are_compared_as_text(tmp_path: Path, theirs: str, agrees: bool) -> None:
    tables = copy.deepcopy(exploratory_contract()["tables"])
    tables[0]["fields"][0]["missing"] = ["", "NA"]
    lab = make(tmp_path / "lab", tables=tables)

    def coded(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return [
            {**row, "values": {name: value or "NA" for name, value in row["values"].items()}} for row in rows
        ]

    lab.adapters["reader"] = first_reader(coded)
    said = honest()
    said["rows"]["widget-3"]["published"] = [{"mean": theirs}]
    tell(lab.root, said)

    if agrees:
        lab.reach(COMPARE)
    else:
        assert differences(lab)["rows"]["counts"] == {"published": both(1, 1)}


# Order


@pytest.mark.parametrize(
    ("done", "early"),
    [
        ("decode_population", COMPARE),
        ("validate_population", CHECK),
        ("validate_population", AUDIT),
        ("validate_population", QUALIFY),
        ("validate_population", CANDIDATE),
    ],
)
def test_no_phase_runs_ahead_of_the_comparison(tmp_path: Path, done: str, early: str) -> None:
    lab = make(tmp_path / "lab")
    with lab.open() as run:
        lab.advance(run, done)
        refused("phase_out_of_order", lab.phase, run, early)
    assert not ran(lab)


def test_an_earlier_phase_run_again_drops_the_comparison(tmp_path: Path) -> None:
    lab = make(tmp_path / "lab")
    with lab.open() as run:
        lab.advance(run, COMPARE)
        lab.phase(run, "validate_population")
        refused("phase_out_of_order", lab.phase, run, CHECK)


@pytest.mark.parametrize("role", ["verifier", "scaffolder"])
def test_only_the_operator_compares(tmp_path: Path, role: str) -> None:
    lab = make(tmp_path / "lab")
    lab.reach("validate_population")
    with lab.open(f"session-{role}", role=role) as run:
        refused("role_not_allowed", lab.phase, run, COMPARE)
    assert not ran(lab)


# The program and the sources


def linked(path: Path) -> None:
    copied = path.with_name("copy.py")
    copied.write_bytes(path.read_bytes())
    path.unlink()
    path.symlink_to(copied)


@pytest.mark.parametrize(
    "change",
    [
        lambda path: path.write_text(PUPPET + "# one line more\n", encoding="utf-8"),
        lambda path: path.write_text("raise SystemExit(0)\n", encoding="utf-8"),
        lambda path: path.unlink(),
        linked,
    ],
    ids=["changed", "replaced", "removed", "a link to the same bytes"],
)
def test_a_program_that_is_not_the_listed_one_never_runs(
    tmp_path: Path, change: Callable[[Path], None]
) -> None:
    lab = make(tmp_path / "lab")
    lab.reach("validate_population")
    change(lab.root / "puppet.py")
    with lab.open() as run:
        refused("second_reader_changed", lab.phase, run, COMPARE)
        failed_outputs(lab, "second_reader_changed")
        refused("phase_out_of_order", lab.phase, run, CHECK)
    assert not ran(lab)


def test_a_source_changed_after_acquisition_is_not_read(tmp_path: Path) -> None:
    lab = make(tmp_path / "lab")
    lab.reach("validate_population")
    with lab.open() as run:
        raw = run.store.raw_path(sha256_hex(lab.archive_path.read_bytes()))
        raw.chmod(0o600)
        raw.write_bytes(raw.read_bytes() + b" ")
        refused("object_corrupt", lab.phase, run, COMPARE)
        assert "second" not in run.state.digests
    assert not ran(lab)


def test_what_the_program_gets_and_that_writing_a_source_changes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, temp: Path
) -> None:
    monkeypatch.setenv("WIDGETS_FEED_TOKEN", "marker-not-for-the-program")
    lab = make(tmp_path / "lab")
    tell(lab.root, do="write sources")
    with lab.open() as run:
        lab.advance(run, COMPARE)
        held = [run.store.raw_path(item["sha256"]) for item in asset(run, "sources")]  # hashed here
        lab.advance(run, AUDIT)

    seen, audit_run = ran(lab)
    assert not seen["job"]["verdicts"] and audit_run["job"]["verdicts"]
    assert "marker-not-for-the-program" not in json.dumps(seen["env"])
    assert {"PATH", "HOME", "TMPDIR", "LANG"} <= seen["env"].keys()
    assert seen["env"].keys() - {"PATH", "HOME", "TMPDIR", "LANG"} <= {"LC_CTYPE", "__CF_USER_TEXT_ENCODING"}
    scratch = lab.data_root.resolve() / "scratch"
    assert Path(seen["env"]["HOME"]).parent == scratch and seen["env"]["TMPDIR"] == seen["env"]["HOME"]
    assert seen["stdin"] == ""
    assert Path(seen["script"]).is_relative_to(seen["env"]["HOME"])
    job = seen["job"]
    assert {(item["id"], item["owner"]) for item in job["sources"]} == {
        ("feed", "synthetic owner"),
        ("archive", "synthetic owner"),
    }
    assert [item["sha256"] for item in job["sources"]] == [path.name for path in held]
    assert not {item["path"] for item in job["sources"]} & {str(path) for path in held}
    contract = load_contract(lab.contract_path)
    assert (job["tables"], job["claims"]) == (contract["tables"], contract["claims"])
    assert not list((lab.data_root / "scratch").iterdir())


# Failures of the program


FAILURES: dict[str, tuple[dict[str, Any], int, str]] = {
    "hangs": ({"do": "sleep", "seconds": 20}, 1, "second_reader_timeout"),
    "exits 3": ({"exit": 3}, 60, "second_reader_failed"),
    "is killed": ({"do": "kill"}, 60, "second_reader_failed"),
    "half a line": ({"do": "half"}, 60, "second_reader_invalid"),
    "no output": ({"do": "none"}, 60, "second_reader_invalid"),
    "too much output": ({"do": "flood", "seconds": 8}, 60, "second_reader_invalid"),
    "a link as output": ({"do": "link"}, 60, "second_reader_invalid"),
}


@pytest.mark.parametrize("failure", FAILURES)
def test_a_program_that_fails_leaves_nothing_and_blocks_the_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, temp: Path, failure: str
) -> None:
    plan, timeout, code = FAILURES[failure]
    monkeypatch.setattr(second, "MAX_OUTPUT_BYTES", 32_768)
    lab = make(tmp_path / "lab", timeout=timeout)
    tell(lab.root, **plan)
    with lab.open() as run:
        lab.advance(run, "validate_population")
        started = time.monotonic()
        error = refused(code, lab.phase, run, COMPARE)
        assert time.monotonic() - started < 6  # stopped at the cap or the timeout, not at the program's end
        failed_outputs(lab, code)
        refused("phase_out_of_order", lab.phase, run, CHECK)
    if failure == "exits 3":
        assert "3" in error.message
    (seen,) = ran(lab)
    assert gone(seen["pid"])
    assert not list((lab.data_root / "scratch").iterdir())


def test_a_program_that_is_not_installed(tmp_path: Path) -> None:
    lab = make(tmp_path / "lab", first="no-such-second-reader")
    with lab.open() as run:
        lab.advance(run, "validate_population")
        refused("second_reader_missing", lab.phase, run, COMPARE)


def test_a_machine_without_the_program_cannot_attest_and_is_told(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tools = tmp_path / "tools"
    tools.mkdir()
    (tools / "widget-reader").write_text(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n', encoding="utf-8")
    (tools / "widget-reader").chmod(0o755)
    with monkeypatch.context() as here:
        here.setenv("PATH", f"{tools}{os.pathsep}{os.environ.get('PATH', os.defpath)}")
        lab = make(tmp_path / "lab", first="widget-reader")
        lab.reach(CANDIDATE)
    with lab.open(**VERIFIER) as run:
        error = refused("second_reader_missing", lab.phase, run, ATTEST)
        assert "attestation" not in run.state.digests
    assert "widget-reader" in error.message and error.next_action


# Budget


def test_without_runtime_left_the_program_does_not_start(tmp_path: Path) -> None:
    lab = make(tmp_path / "lab")
    with lab.open() as run:
        lab.advance(run, "validate_population")
        run.usage.runtime_seconds = run.policy.max_runtime_seconds
        refused("budget_exceeded", lab.phase, run, COMPARE)
    assert not ran(lab)


@pytest.mark.parametrize("phase", [COMPARE, ATTEST])
def test_the_budget_cuts_the_program_short_and_the_time_is_charged(tmp_path: Path, phase: str) -> None:
    lab = make(tmp_path / "lab")
    lab.reach("validate_population" if phase == COMPARE else CANDIDATE)
    tell(lab.root, do="sleep", seconds=20)
    with lab.open(**(VERIFIER if phase == ATTEST else {})) as run:
        run.usage.runtime_seconds = run.policy.max_runtime_seconds - 2
        started = time.monotonic()
        refused("budget_exceeded", lab.phase, run, phase)
        assert time.monotonic() - started < 8  # stopped with the budget, not at the program's end
        assert run.usage.runtime_seconds > run.policy.max_runtime_seconds - 2
    assert gone(ran(lab)[-1]["pid"])


# No second reader


def test_without_a_second_reader_nothing_is_ever_promoted(tmp_path: Path) -> None:
    reason = "No other description of this format exists."
    publication = {**exploratory_contract()["publication"], "allow_preliminary": True}
    lab = publishable(tmp_path, freeze=False, second_reader={"none_because": reason}, publication=publication)
    with lab.open() as run:
        lab.advance(run, "validate_population")
        refused("phase_out_of_order", lab.phase, run, CHECK)  # the reason must be recorded first
        lab.phase(run, COMPARE)
        lab.advance(run, AUDIT)
        lab.phase(run, CANDIDATE)
        manifest, audit, packs = asset(run, "manifest"), asset(run, "audit"), evidence_packs(run)
    assert manifest["status"] == "preliminary"
    assert (
        manifest["result"]
        == f"Bettong headline: {canonical_json_bytes(manifest['headline']).decode()}. Bettong knows only the runs in this ledger. "
        f"1 of 3 published means disagree The worked example covers 1 case. The ledger records 0 refused freezes. No second reader: {reason}"
    )
    with lab.open(**VERIFIER) as run:
        refused("exploratory_not_promotable", lab.phase, run, ATTEST)
    with lab.open() as run:
        refused("phase_out_of_order", lab.phase, run, PROMOTE)
    with lab.open("session-kit") as run:
        pipeline.export_kit(run, tmp_path / "kit")
    assert verify_replay_kit(tmp_path / "kit").second_reader == {"none_because": reason}
    claimed = {"program_sha256": "0" * 64, "rows": {}, "pairs": {"mean": 3}, "verdicts": {}}
    for other in ({"none_because": "Another reason."}, claimed):
        refused(
            "contract_mismatch",
            _build_replay_kit,
            tmp_path / "other",
            contract=load_contract(lab.contract_path),
            audit={**audit, "second_reader": other},
            evidence=packs,
            guard=contextlib.nullcontext,
        )


@pytest.mark.parametrize("mode", ["exploratory", "frozen", "prospective"])
def test_a_contract_that_can_be_promoted_cannot_be_frozen_without_one(tmp_path: Path, mode: str) -> None:
    lab = publishable(tmp_path, freeze=False, second_reader={"none_because": "none"}, mode=mode)
    before = load_json(lab.contract_path)
    if mode == "frozen":  # a frozen contract carries its hash
        lab.contract_path.write_text(
            json.dumps({**before, "content_sha256": digest_of(before)}), encoding="utf-8"
        )
    refused("contract_invalid", lab.freeze)


# Verdicts


@pytest.mark.parametrize(
    ("words", "unit"),
    [({"w1": "UNSAT"}, "widget-1"), ({"w2": "SAT"}, "widget-2")],
    ids=["ours SAT", "ours UNSAT"],
)
def test_opposite_verdicts_are_refused_only_once_the_check_is_finished(
    tmp_path: Path, words: dict[str, str], unit: str
) -> None:
    lab = make(tmp_path / "lab")
    tell(lab.root, with_verdicts(**words))
    with lab.open() as run:
        lab.advance(run, COMPARE)  # passes: no verdict has been compared
        run.usage.runtime_seconds = run.policy.max_runtime_seconds
        refused("budget_exceeded", lab.phase, run, CHECK)
        run.usage.runtime_seconds = 0
        refused("phase_out_of_order", lab.phase, run, AUDIT)
        lab.phase(run, CHECK)
        error = refused("verdicts_disagree", lab.phase, run, AUDIT)
        kept = run.store.get_asset(failed_outputs(lab, "verdicts_disagree")["disagreement"])
        refused("phase_out_of_order", lab.phase, run, QUALIFY)
    assert kept["counts"] == {"mean": both(1, 1)}
    assert unit in json.dumps(kept["first"])
    assert unit not in error.message + error.next_action + lab.ledger.path.read_text(encoding="utf-8")


def test_the_audit_and_the_headline_say_what_the_second_reader_agreed_on(tmp_path: Path) -> None:
    lab = make(tmp_path / "lab")
    # Theirs undecided for our SAT and UNSAT, and theirs decided where ours is UNAVAILABLE.
    tell(lab.root, with_verdicts(w1="UNKNOWN", w2="UNAVAILABLE", w3="SAT"))
    lab.reach(AUDIT)
    with lab.open() as run:
        audit = asset(run, "audit")
        error = refused("not_qualified", lab.phase, run, QUALIFY)
    assert "second_reader_undecided" in error.message
    files = load_contract(lab.contract_path)["second_reader"]["files"]
    block = {
        "program_sha256": digest_of(files),
        "rows": {"published": 3, "readings": 3},
        "pairs": {"mean": 3},
        "verdicts": {"mean": {"agreed": 0, "second_decides": 1, "first_decides": 2}},
    }
    assert audit["second_reader"] == block  # and so no path and no time
    told = make(tmp_path / "told")  # the truth, which is what can be promoted
    told.reach(CANDIDATE)
    with told.open() as run:
        manifest = asset(run, "manifest")
    assert manifest["result"] == (
        f"Bettong headline: {canonical_json_bytes(manifest['headline']).decode()}. Bettong knows only the runs in this ledger. "
        "1 of 3 published means disagree The worked example covers 1 case. The ledger records 0 refused freezes. A second reader read the raw files again and agreed on 6 rows, 3 pairs "
        "and 2 verdicts."
    )


def test_a_unit_without_data_is_still_a_pair_of_both_and_its_verdict_is_counted(tmp_path: Path) -> None:
    lab = make(tmp_path / "lab")
    del lab.adapters["reader"]  # the lab's own, which expects widget-4 too
    said = with_verdicts(w4="SAT")
    said["pairs"] = [*CASES, "widget-4"]
    tell(lab.root, said)
    with lab.open() as run:
        lab.advance(run, AUDIT)
        block = asset(run, "audit")["second_reader"]
    assert block["pairs"] == {"mean": 4}
    assert block["verdicts"] == {"mean": {"agreed": 2, "second_decides": 1, "first_decides": 0}}


@pytest.mark.parametrize("fault", ["missing", "extra"])
def test_the_second_reader_gives_one_verdict_for_each_pair(tmp_path: Path, fault: str) -> None:
    lab = make(tmp_path / "lab")
    said = honest()
    if fault == "missing":
        del said["verdicts"]["widget-1"]
    else:
        said["verdicts"]["widget-4"] = "SAT"
    tell(lab.root, said)
    with lab.open() as run:
        lab.advance(run, CHECK)
        refused("second_reader_invalid", lab.phase, run, AUDIT)


@pytest.mark.parametrize("how", ["state", "file"])
def test_the_asset_second_cannot_be_replaced(tmp_path: Path, how: str) -> None:
    lab = make(tmp_path / "lab")
    tell(lab.root, with_verdicts(w1="UNSAT"))
    with lab.open() as run:
        lab.advance(run, CHECK)
        kept = asset(run, "second")
        silent = {**kept, "rows_sha256": "0" * 64}  # change the commitment to the first reading
        if how == "state":
            digests = {**run.state.digests, "second": run.store.put_asset(silent)}
            run.state = replace(run.state, digests=digests)
            refused("phase_out_of_order", lab.phase, run, AUDIT)
        else:
            path = run.store.root / "assets" / f"{run.state.digests['second']}.json"
            path.chmod(0o600)
            path.write_text(json.dumps(silent), encoding="utf-8")
            refused("object_corrupt", lab.phase, run, AUDIT)


# Attestation and promotion


def test_only_comparison_audit_and_attestation_run_the_program(tmp_path: Path) -> None:
    lab = make(tmp_path / "lab")
    lab.reach(CANDIDATE)
    assert [r["job"]["verdicts"] for r in ran(lab)] == [False, True]
    lab.reach(PROMOTE)
    assert [r["job"]["verdicts"] for r in ran(lab)] == [False, True, True]
    with lab.open() as run:
        assert "second_reader_agrees" in asset(run, "attestation")["statements"]


WRONG_ROW = honest()
WRONG_ROW["rows"]["widget-1"]["readings"][0]["reading"] = "9"
WRONG_PAIR = {
    **honest(),
    "pairs": [*CASES, "widget-4"],
    "verdicts": {**honest()["verdicts"], "widget-4": "UNKNOWN"},
}
SECOND_TIME: dict[str, tuple[dict[str, Any], str]] = {
    "another value": ({"later": {"lines": lines(WRONG_ROW)}}, "readers_disagree"),
    "another pair": ({"later": {"lines": lines(WRONG_PAIR)}}, "readers_disagree"),
    "an opposite verdict": ({"later": {"lines": lines(with_verdicts(w1="UNSAT"))}}, "verdicts_disagree"),
    "decides less": ({"later": {"lines": lines(with_verdicts(w1="UNKNOWN"))}}, "audit_mismatch"),
    "a crash": ({"later": {"exit": 1}}, "second_reader_failed"),
}


@pytest.mark.parametrize("answer", SECOND_TIME)
def test_a_program_that_changes_at_attestation_is_not_attested(tmp_path: Path, answer: str) -> None:
    plan, code = SECOND_TIME[answer]
    lab = make(tmp_path / "lab")
    tell(lab.root, after=2, **plan)
    lab.reach(CANDIDATE)  # both earlier runs are right
    with lab.open(**VERIFIER) as run:
        refused(code, lab.phase, run, ATTEST)
        assert not {"attestation", "attested"} & run.state.digests.keys()
    outputs = failed_outputs(lab, code)
    assert "attestation" not in outputs and ("reread" in outputs) is (code == "readers_disagree")
    with lab.open() as run:
        refused("phase_out_of_order", lab.phase, run, PROMOTE)
    assert len(ran(lab)) == 3


def test_an_attestation_without_the_statement_promotes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lab = make(tmp_path / "lab")
    lab.reach(CANDIDATE)
    with monkeypatch.context() as old:
        kept = tuple(name for name in STATEMENTS if name != "second_reader_agrees")
        old.setattr(pipeline, "STATEMENTS", kept)
        lab.reach(ATTEST)
    with lab.open() as run:
        refused("attestation_incomplete", lab.phase, run, PROMOTE)
    assert not list(lab.publication_dir.iterdir())


# Nothing of the data leaves

DATA = ("widget-", "8888625", "7777125")


def silent(*texts: str) -> None:
    for text in texts:
        assert not [value for value in DATA if value in text], text


@pytest.mark.parametrize("fault", ["disagrees", "bad line", "crash"])
def test_no_value_of_the_data_in_an_error_or_the_ledger(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], fault: str
) -> None:
    lab = make(tmp_path / "lab")

    def marked(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return [
            {**row, "values": {**row["values"], "reading": "8888625"}} if row["table"] == "readings" else row
            for row in rows
        ]

    lab.adapters["reader"] = first_reader(marked)
    said = honest()
    said["rows"]["widget-1"]["readings"][0]["reading"] = "7777125"
    plan: dict[str, Any] = {}
    if fault == "bad line":
        said["rows"]["widget-1"]["published"] = [{"mean": "7777125", "widget-8888625": "1"}]
    if fault == "crash":
        plan = {"exit": 1, "stderr": "widget-1 read 7777125\n"}
    tell(lab.root, said, **plan)
    codes = {
        "disagrees": "readers_disagree",
        "bad line": "second_reader_invalid",
        "crash": "second_reader_failed",
    }
    with lab.open() as run:
        lab.advance(run, "validate_population")
        error = refused(codes[fault], lab.phase, run, COMPARE)
        silent(run.state_path.read_text(encoding="utf-8"))
    silent(error.message, error.next_action, str(error), str(error.__cause__), str(error.__context__))
    silent(lab.ledger.path.read_text(encoding="utf-8"))
    console = capsys.readouterr()
    assert ("widget-1 read 7777125" in console.err) is (fault == "crash")
    silent(console.out)


# Determinism


def test_the_same_bytes_with_any_order_of_the_output_and_1_or_8_workers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(worker, "_FEW", 1)  # start workers however few the packs are
    lab = make(tmp_path / "lab")
    lab.reach("validate_population")
    seen = []
    for workers in (1, 8):
        twin = lab.copy(tmp_path / f"twin-{workers}")
        said = honest()
        output = lines(said)
        if workers == 8:  # backwards, a unit to a line, and the rows of a table one at a time
            output = [
                {"rows": [*line["rows"][:3], [values]]} for line in output[:-2] for values in line["rows"][3]
            ][::-1]
            output += [{"pairs": ["mean", [unit]]} for unit in said["pairs"][::-1]]
            output += [{"verdicts": ["mean", {unit: word}]} for unit, word in said["verdicts"].items()]
        tell(lab.root, lines=output)
        with pipeline.Run.open(
            twin.contract_path,
            data_root=twin.data_root,
            ledger_path=twin.ledger.path,
            actor=Actor("operator", "agent-operator", "session-1"),
            adapters=adapters(**twin.adapters),
            git_revision="synthetic-revision",
            workers=workers,
        ) as run:
            twin.advance(run, CANDIDATE)
            seen.append({name: run.state.digests[name] for name in ("second", "audit", "claim", "manifest")})
    assert seen[0] == seen[1]


# The kit


@pytest.fixture(scope="module")
def promoted(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
    """The arguments of build_replay_kit for a promoted edition."""
    root = tmp_path_factory.mktemp("kit") / "lab"
    with pytest.MonkeyPatch.context() as patch:
        folder = tmp_path_factory.mktemp("temp")
        patch.setattr(tempfile, "tempdir", str(folder))
        lab = make(root)
        lab.reach(PROMOTE)
    with lab.open() as run:
        return {
            "lab": lab,
            "contract": load_contract(lab.contract_path),
            "audit": asset(run, "audit"),
            "evidence": evidence_packs(run),
            "manifest": asset(run, "edition"),
            "attestation": asset(run, "attestation"),
        }


def test_the_kit_says_what_was_agreed_and_does_not_hold_the_program(
    tmp_path: Path, promoted: dict[str, Any]
) -> None:
    with promoted["lab"].open("session-kit") as run:
        pipeline.export_kit(run, tmp_path / "kit")
    result = verify_replay_kit(tmp_path / "kit")
    assert result.second_reader == promoted["audit"]["second_reader"]
    assert result.second_reader["rows"] == {"published": 3, "readings": 3}
    files = [path for path in (tmp_path / "kit").rglob("*") if path.is_file()]
    assert not [path for path in files if path.suffix == ".py" or b"plan_path" in path.read_bytes()]


@pytest.mark.parametrize(
    ("path", "value", "code"),
    [
        (("audit", "second_reader", "rows", "readings"), 4, "audit_mismatch"),
        (("audit", "second_reader", "verdicts", "mean", "agreed"), 3, "audit_mismatch"),
        (("audit", "second_reader", "program_sha256"), "0" * 64, "contract_mismatch"),
        (("audit", "second_reader", "pairs", "mean"), 4, "contract_mismatch"),
        (("audit", "second_reader", "verdicts"), {}, "contract_mismatch"),
        (("audit", "second_reader"), {"none_because": "nobody wrote one"}, "contract_mismatch"),
        (("manifest", "result"), "1 of 3 published means disagree", "audit_mismatch"),
    ],
    ids=["rows", "verdict counts", "program", "pairs", "lab claims", "none", "headline without it"],
)
def test_a_kit_whose_block_is_not_that_of_the_manifest_is_refused(
    tmp_path: Path, promoted: dict[str, Any], path: tuple[str, ...], value: Any, code: str
) -> None:
    with promoted["lab"].open("session-kit") as run:
        pipeline.export_kit(run, tmp_path / "kit")
    name, *keys = path
    file = tmp_path / "kit" / f"{name}.json"
    document = json.loads(file.read_bytes())
    held = document
    for key in keys[:-1]:
        held = held[key]
    held[keys[-1]] = value
    if name == "manifest":  # sealed again, so that only the audit can tell
        document["claim_digest"] = claim_digest_for(document)
    file.write_text(json.dumps(document, sort_keys=True, separators=(",", ":")), encoding="utf-8")
    sums = tmp_path / "kit" / "SHA256SUMS"
    entries = [line.split("  ", 1) for line in sums.read_text(encoding="utf-8").splitlines()]
    text = "".join(
        f"{sha256_hex((tmp_path / 'kit' / entry).read_bytes())}  {entry}\n" for _, entry in entries
    )
    sums.write_text(text, encoding="utf-8")

    with pytest.raises(pipeline.BettongError) as caught:
        verify_replay_kit(tmp_path / "kit")

    assert caught.value.code == code, caught.value


def test_a_kit_whose_attestation_lacks_the_statement_is_refused(
    tmp_path: Path, promoted: dict[str, Any]
) -> None:
    kept = [name for name in STATEMENTS if name != "second_reader_agrees"]
    attestation = {**promoted["attestation"], "statements": kept}
    manifest = {**promoted["manifest"], "attestation": digest_of(attestation)}
    parts = {**promoted, "manifest": manifest, "attestation": attestation}
    parts.pop("lab")
    refused(
        "attestation_incomplete", _build_replay_kit, tmp_path / "kit", **parts, guard=contextlib.nullcontext
    )


# The re-decider's program


def lean_on_path(root: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Lab, Path]:
    """A lab whose re-decider is a name on PATH, pinned by the hash of what it leads to. Returns its folder too."""
    tools = root / "tools"
    tools.mkdir(parents=True)
    command = write_redecider(tools)
    monkeypatch.setenv("PATH", f"{tools}{os.pathsep}{os.environ.get('PATH', os.defpath)}")
    command[0] = "redecider"
    lab = make(root / "lab", solver=independent(command, 10))
    lab.adapters["lean"] = LeanBridge(command, 10, UnitLean())
    return lab, tools


@pytest.mark.parametrize("phase", [CHECK, QUALIFY, ATTEST])
def test_a_re_decider_put_earlier_on_path_is_not_the_contracts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, phase: str
) -> None:
    lab, tools = lean_on_path(tmp_path / "root", monkeypatch)
    order = list(pipeline.PHASES)
    lab.reach(order[order.index(phase) - 1])
    other = tmp_path / "other"
    other.mkdir()
    (other / "redecider").write_text(
        (tools / "redecider").read_text(encoding="utf-8") + "# other\n", encoding="utf-8"
    )
    (other / "redecider").chmod(0o755)
    monkeypatch.setenv("PATH", f"{other}{os.pathsep}{os.environ['PATH']}")
    with lab.open(**(VERIFIER if phase == ATTEST else {})) as run:
        refused("command_changed", lab.phase, run, phase)


def test_the_re_decider_is_hashed_again_in_each_phase_of_one_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lab, tools = lean_on_path(tmp_path / "root", monkeypatch)
    with lab.open() as run:
        lab.advance(run, AUDIT)
        (tools / "redecider").write_text(
            (tools / "redecider").read_text(encoding="utf-8") + "# changed\n", encoding="utf-8"
        )
        refused("command_changed", lab.phase, run, QUALIFY)


@pytest.mark.parametrize("phase", [QUALIFY, ATTEST])
def test_a_changed_checker_of_declared_decisions_is_not_started(tmp_path: Path, phase: str) -> None:
    started = tmp_path / "started"
    binary = tmp_path / "checker"
    binary.write_text(
        f'#!/bin/sh\necho >> "{started}"\nwhile read -r line; do echo true; done\n', encoding="utf-8"
    )
    binary.chmod(0o755)
    lab = with_second(tmp_path / "lab", [str(binary)])
    order = list(pipeline.PHASES)
    lab.reach(order[order.index(phase) - 1])
    binary.write_text(binary.read_text(encoding="utf-8") + "# changed\n", encoding="utf-8")
    before = started.read_bytes() if started.exists() else b""
    with lab.open(**(VERIFIER if phase == ATTEST else {})) as run:
        refused("command_changed", lab.phase, run, phase)
    assert (started.read_bytes() if started.exists() else b"") == before


def test_the_hash_of_the_re_decider_is_recorded(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    lab, tools = lean_on_path(tmp_path / "root", monkeypatch)
    lab.reach(ATTEST)
    pinned = sha256_hex((tools / "redecider").read_bytes())
    with lab.open() as run:
        assert asset(run, "qualification")["command_sha256"] == pinned
        assert asset(run, "verification")["command_sha256"] == pinned


# Command line and scaffold


def test_the_command_line_stops_at_a_disagreement_before_any_claim(tmp_path: Path) -> None:
    lab = make_lab(tmp_path)
    skewed = patched(type(lab.adapters.reader), decode=type(reading(lambda rows: doubled(rows))).decode)
    changed = replace(lab.adapters, reader=skewed)
    for name, *flags in (("freeze",), ("fetch", *OPERATOR[4:])):
        assert verb(lab, name, *OPERATOR[:4], *flags).code == 0

    result = verb(lab, "audit", *OPERATOR, "--window", WINDOW, adapters=changed)

    assert result.code != 0 and [error["code"] for error in result.envelope["errors"]] == ["readers_disagree"]
    assert phases(result) == ["decode_population", "validate_population"]
    silent(json.dumps(result.envelope["errors"]))


def test_the_scaffolds_second_reader_stops_until_written_and_then_fits(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    init_investigation("widgets", repo)
    contract = load_json(repo / "contracts" / "widgets-contract-v1.json")
    settings = contract["second_reader"]
    script = repo / "contracts" / "widgets" / "second_reader.py"
    second.program_sha256(repo / "contracts", settings["files"])  # the contract pins the file written
    assert "bettong" not in {
        word
        for line in script.read_text(encoding="utf-8").splitlines()
        if "import" in line.split()[:1]
        for word in line.replace(".", " ").split()
    }
    with Store(tmp_path / "data") as store:
        raw, _ = store.ingest_stream([b"[]"])
        arguments: tuple[Any, ...] = ([{"id": "feed", "sha256": raw}], contract["tables"], contract["claims"])

        def read(files: Any, command: list[str]) -> second.Second:
            return second.run_second(repo / "contracts", files, command, 30, *arguments, store)

        refused("second_reader_failed", read, settings["files"], settings["command"])

        body = "def rows(path):\n    yield 'widget-1', 'published', {'value': '2'}\n\n\ndef main("
        start, rest = script.read_text(encoding="utf-8").split("def rows(", 1)
        written = start + body + rest.split("def main(", 1)[1]
        script.write_text(written, encoding="utf-8")
        files = [{**settings["files"][0], "sha256": sha256_hex(written.encode())}]
        found = read(files, settings["command"])
    assert (found.rows, found.pairs) == ({"published": 1, "records": 0}, {"main": 1})


# The parent is stopped

CHILD = """\
import signal, sys
from pathlib import Path

sys.path.insert(0, sys.argv[2])
signal.signal(signal.SIGINT, signal.default_int_handler)
from lab import Lab
from bettong import pipeline

lab = Lab.__new__(Lab)
lab._place(Path(sys.argv[1]))
lab.adapters = {}
with lab.open() as run:
    pipeline.compare_readers(run)
"""


@contextlib.contextmanager
def a_run_whose_program_sleeps(lab: Lab, temp: Path) -> Iterator[tuple[subprocess.Popen[bytes], int]]:
    """A second process that compares, and the program it started, once that runs. Both are killed afterwards."""
    lab.reach("validate_population")
    tell(lab.root, do="sleep", seconds=20)
    parent = subprocess.Popen(
        [sys.executable, "-c", CHILD, str(lab.root), str(TESTS)],
        env={**os.environ, "TMPDIR": str(temp)},
        stderr=subprocess.DEVNULL,
    )
    started: list[int] = []
    try:
        deadline = time.monotonic() + 10
        while not started and parent.poll() is None and time.monotonic() < deadline:
            time.sleep(0.01)
            with contextlib.suppress(json.JSONDecodeError):  # a line half written
                started = [seen["pid"] for seen in ran(lab)]
        assert started, "the second reader did not start"
        yield parent, started[0]
    finally:
        parent.kill()
        parent.wait()
        for pid in started:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(pid, signal.SIGKILL)
            assert gone(pid)


def test_ctrl_c_leaves_no_program_running(tmp_path: Path, temp: Path) -> None:
    lab = make(tmp_path / "lab")
    with a_run_whose_program_sleeps(lab, temp) as (parent, program):
        parent.send_signal(signal.SIGINT)
        assert parent.wait(10) != 0
        assert gone(program, 1)
        assert not list((lab.data_root / "scratch").iterdir())


@pytest.mark.parametrize("how", [signal.SIGTERM, signal.SIGKILL], ids=["SIGTERM", "SIGKILL"])
def test_the_next_run_removes_the_folder_that_a_killed_run_left(tmp_path: Path, temp: Path, how: int) -> None:
    """The program itself goes on: a documented limit."""
    lab = make(tmp_path / "lab")
    scratch = lab.data_root / "scratch"
    with a_run_whose_program_sleeps(lab, temp) as (parent, _):
        parent.send_signal(how)
        assert parent.wait(10) != 0
        assert any(entry.is_dir() for entry in scratch.iterdir())
    with lab.open():
        assert not list(scratch.iterdir())
