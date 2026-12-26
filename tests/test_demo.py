"""End-to-end checks of the synthetic widgets example (and the git ignore rules).

One demo run, offline, into a temp folder, is shared by the module through a module-scoped fixture. Every run is a
real subprocess. A wrapper makes socket connects and name lookups raise, so a run cannot reach the network. The data
is synthetic: nothing here names a real source, population or result.
"""

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from collections.abc import Sequence
from fractions import Fraction
from pathlib import Path
from typing import Any, NamedTuple

import pytest

from bettong.canonical import file_sha256
from bettong.contracts import contract_content_sha256, validate_contract
from bettong.evidence import check_evidence
from bettong.ledger import Ledger
from bettong.publication import claim_digest_for, validate_manifest

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = ROOT / "examples" / "synthetic-widgets"
DEMO = EXAMPLE / "run_demo.py"
CONSOLE = Path(sys.executable).with_name("bettong")
PHASES = [
    "freeze_contract",
    "register_sources",
    "acquire_sources",
    "decode_population",
    "validate_population",
    "compare_readers",
    "check_population",
    "build_audit_report",
    "qualify_investigation",
    "review_contradictions",
    "build_publication_candidate",
    "attest_publication",
    "promote_publication",
]
VERIFIER_SESSION = "verifier-session"
# widget-b is SAT for one claim and UNSAT for the other.
VERDICTS = {
    "extremes": {"widget-a": "SAT", "widget-b": "SAT", "widget-c": "UNAVAILABLE"},
    "mean": {"widget-a": "SAT", "widget-b": "UNSAT", "widget-c": "UNAVAILABLE"},
}
ENVELOPE_KEYS = {"status", "command", "bettong_version", "artifacts", "errors", "data"}
LOG_KEYS = {"at", "level", "event", "command", "exit_code", "codes"}
# Kit files that attestation and promotion write. They differ between runs (the example's README, Determinism).
TIMED_KIT_FILES = {"attestation.json", "manifest.json", "SHA256SUMS"}
# Paths that must never be tracked: build output, caches, virtualenvs and demo output under examples.
GENERATED = re.compile(
    r"(^|/)(__pycache__|\.pytest_cache|\.mypy_cache|\.ruff_cache|\.venv|dist|build)/|\.egg-info/|\.pyc$"
    r"|(^|/)examples/.*/out/"
)
# Makes socket connects and name lookups raise, then runs the script named by the first argument as __main__.
WRAPPER = '''"""Run a script with the network blocked: socket connects and name lookups raise OSError."""

import runpy
import socket
import sys
from pathlib import Path


def refuse(*_args: object, **_kwargs: object) -> None:
    raise OSError("blocked by the test: no network")


socket.socket.connect = refuse
socket.socket.connect_ex = refuse
socket.getaddrinfo = refuse
script = Path(sys.argv[1]).resolve()
sys.argv = sys.argv[1:]
sys.path.insert(0, str(script.parent))
runpy.run_path(str(script), run_name="__main__")
'''
# Tries one connect and one lookup, printing each error, or "reached" when the attempt got through.
PROBE = """import socket

server = socket.socket()
server.bind(("127.0.0.1", 0))
server.listen()
for attempt in (
    lambda: socket.socket().connect(server.getsockname()),
    lambda: socket.getaddrinfo("localhost", 80),
):
    try:
        attempt()
    except OSError as error:
        print(error)
    else:
        print("reached")
"""


class Demo(NamedTuple):
    out: Path
    done: subprocess.CompletedProcess[str]
    example_before: dict[str, str]
    example_after: dict[str, str]


@pytest.fixture(scope="module")
def offline(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """A folder with the network-blocking wrapper and the probe. It lies outside the repository."""
    folder = tmp_path_factory.mktemp("offline")
    (folder / "wrapper.py").write_text(WRAPPER, encoding="utf-8")
    (folder / "probe.py").write_text(PROBE, encoding="utf-8")
    return folder


def _run(offline: Path, script: Path, *args: str, blocked: bool = True) -> subprocess.CompletedProcess[str]:
    """Run script with args in a fresh interpreter. The network is blocked unless blocked is False."""
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "PYTHONPATH": str(ROOT / "src"),
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    prefix = [str(offline / "wrapper.py")] if blocked else []
    command = [sys.executable, *prefix, str(script), *args]
    return subprocess.run(command, capture_output=True, text=True, env=env, timeout=60, check=False)


def _one_document(done: subprocess.CompletedProcess[str]) -> dict[str, Any]:
    """Return the single JSON document on stdout. Fails when stdout holds anything else."""
    assert done.stdout.endswith("\n") and done.stdout.count("\n") == 1, done.stdout
    document: dict[str, Any] = json.loads(done.stdout)
    assert set(document) == ENVELOPE_KEYS
    return document


def _log_lines(done: subprocess.CompletedProcess[str]) -> list[dict[str, Any]]:
    """Return the JSONL lines on stderr, checking the documented fields of each."""
    logs: list[dict[str, Any]] = [json.loads(line) for line in done.stderr.splitlines()]
    assert all(set(log) == LOG_KEYS for log in logs), done.stderr
    return logs


def _snapshot(folder: Path) -> dict[str, str]:
    """Map every path under folder to its SHA-256, or to "dir" for a folder."""
    snapshot = {}
    for path in sorted(folder.rglob("*")):
        content = "dir" if path.is_dir() else hashlib.sha256(path.read_bytes()).hexdigest()
        snapshot[path.relative_to(folder).as_posix()] = content
    return snapshot


def _demo(offline: Path, out: Path) -> subprocess.CompletedProcess[str]:
    return _run(offline, DEMO, "--out", str(out), "--json")


@pytest.fixture(scope="module")
def demo(offline: Path, tmp_path_factory: pytest.TempPathFactory) -> Demo:
    """The shared run: offline, into a new folder. It also snapshots the example folder around the run."""
    out = tmp_path_factory.mktemp("demo") / "run"
    example_before = _snapshot(EXAMPLE)
    done = _demo(offline, out)
    return Demo(out, done, example_before, _snapshot(EXAMPLE))


@pytest.fixture(scope="module")
def second(offline: Path, tmp_path_factory: pytest.TempPathFactory) -> Demo:
    """A second run into another folder, for the determinism check."""
    out = tmp_path_factory.mktemp("second") / "run"
    return Demo(out, _demo(offline, out), {}, {})


def _data(run: Demo) -> dict[str, Any]:
    data: dict[str, Any] = _one_document(run.done)["data"]
    return data


def _publication(out: Path, pattern: str) -> Path:
    """Return the one file of the publication folder whose name matches pattern."""
    (found,) = (out / "publication").glob(pattern)
    return found


def _evidence_paths(kit: Path) -> list[Path]:
    """Return the files of the kit's evidence folder, sorted by name."""
    return sorted((kit / "evidence").iterdir())


def _lines(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def _packs(kit: Path) -> list[list[dict[str, Any]]]:
    """Return the packs of a kit, in the order its audit lists them."""
    audit = json.loads((kit / "audit.json").read_text(encoding="utf-8"))
    return [_lines(kit / "evidence" / f"{pack['sha256']}.jsonl") for pack in audit["packs"]]


def _records(kit: Path) -> list[dict[str, Any]]:
    """Return the evidence records of a kit."""
    return [record for pack in _packs(kit) for record in pack]


def _pack_of(kit: Path, claim_id: str) -> Path:
    """Return the path of the pack of records of one claim."""
    (found,) = [
        path for path in _evidence_paths(kit) if _lines(path)[0]["subject"]["grain"]["claim_id"] == claim_id
    ]
    return found


def _resum(kit: Path) -> None:
    """Write SHA256SUMS again from the folder, so that only the files' own checks can fail."""
    names = sorted(
        path.relative_to(kit).as_posix()
        for path in kit.rglob("*")
        if path.is_file() and path.name != "SHA256SUMS"
    )
    lines = [f"{hashlib.sha256((kit / name).read_bytes()).hexdigest()}  {name}\n" for name in names]
    (kit / "SHA256SUMS").write_text("".join(lines), encoding="utf-8")


def _stable_kit(kit: Path) -> dict[str, bytes]:
    """Return the kit files that do not record the attestation, by their path in the kit."""
    return {
        path.relative_to(kit).as_posix(): path.read_bytes()
        for path in kit.rglob("*")
        if path.is_file() and path.name not in TIMED_KIT_FILES
    }


def _codes(done: subprocess.CompletedProcess[str]) -> list[str]:
    return [error["code"] for error in _one_document(done)["errors"]]


def test_a_run_offline_exits_zero_with_one_envelope_on_stdout_and_jsonl_on_stderr(demo: Demo) -> None:
    assert demo.done.returncode == 0, demo.done.stderr
    envelope = _one_document(demo.done)
    assert (envelope["status"], envelope["command"], envelope["errors"]) == ("ok", "run_demo", [])
    (log,) = _log_lines(demo.done)
    assert (log["event"], log["exit_code"], log["codes"]) == ("command_finished", 0, [])


def test_the_network_block_is_in_force_and_the_control_is_not_blocked(offline: Path) -> None:
    blocked = _run(offline, offline / "probe.py")
    assert blocked.returncode == 0
    assert blocked.stdout.splitlines() == ["blocked by the test: no network"] * 2
    control = _run(offline, offline / "probe.py", blocked=False)
    assert control.stdout.splitlines() == ["reached", "reached"]


def test_the_run_gives_the_verdicts_audit_counts_coverage_edition_and_kit(demo: Demo) -> None:
    data = _data(demo)
    assert data["verdicts"] == VERDICTS
    none = {"inconclusive": 0, "missing": 0, "blocked": 0}
    each = {"expected": 3, "processed": 3, "unavailable": 1, **none}
    assert data["claims"] == {
        "extremes": {**each, "check": "lab", "compatible": 2, "contradictory": 0},
        "mean": {**each, "check": "linear", "compatible": 1, "contradictory": 1},
    }
    assert data["audit"] == {
        "expected": 6,
        "processed": 6,
        "compatible": 3,
        "contradictory": 1,
        "unavailable": 2,
        **none,
    }
    contract = json.loads((demo.out / "kit" / "contract.json").read_text(encoding="utf-8"))
    for counts in data["claims"].values():
        decided = Fraction(counts["compatible"] + counts["contradictory"], counts["expected"])
        assert decided == Fraction(contract["promotion"]["min_coverage"]) == Fraction(2, 3)
    assert data["edition"] == {
        "file": f"synthetic-widgets-{data['claim_digest'][:16]}.json",
        "status": "promoted",
    }
    assert (demo.out / "publication" / data["edition"]["file"]).is_file()
    assert data["kit"] == {"verified": 4, "inconclusive": 2, "fully_replayed": True}


def test_the_ledger_verifies_and_holds_the_twelve_phases_in_order(demo: Demo) -> None:
    ledger = Ledger(demo.out / "ledger.jsonl")
    ledger.verify()
    events = ledger.events()
    expected = ["record_example", *PHASES]
    expected.insert(expected.index("check_population"), "results_started")
    assert [event["phase"] for event in events] == expected
    assert [event["seq"] for event in events] == list(range(1, len(expected) + 1))
    assert {event["status"] for event in events} == {"ok"}


def test_only_the_attest_event_is_in_the_verifiers_session(demo: Demo) -> None:
    events = Ledger(demo.out / "ledger.jsonl").events()
    in_session = [event["phase"] for event in events if event["actor"]["session_id"] == VERIFIER_SESSION]
    in_role = [event["phase"] for event in events if event["actor"]["role"] == "verifier"]
    assert in_session == ["attest_publication"]
    assert in_role == ["attest_publication"]


def test_the_evidence_records_of_every_verdict_pass_their_schemas_and_digests(demo: Demo) -> None:
    records = _records(demo.out / "kit")
    for record in records:
        check_evidence(record)
    for path in _evidence_paths(demo.out / "kit"):
        assert path.name == f"{hashlib.sha256(path.read_bytes()).hexdigest()}.jsonl"
    assert len(records) == 6
    found: dict[str, dict[str, str]] = {}
    for record in records:
        claim_id, unit = record["subject"]["grain"]["claim_id"], record["subject"]["ref"]
        found.setdefault(claim_id, {})[unit] = record["verdict"]
    assert found == VERDICTS


def test_the_evidence_csv_has_the_contract_columns_sorted_by_unit_and_no_timestamp(demo: Demo) -> None:
    # Two runs in one second can agree on a timestamp, so the determinism test cannot see one: check the text.
    text = _publication(demo.out, "*-evidence.csv").read_text(encoding="utf-8")
    contract = json.loads((demo.out / "kit" / "contract.json").read_text(encoding="utf-8"))
    header, *rows = text.splitlines()
    assert header == ",".join(contract["publication"]["csv_columns"])
    cells = [row.split(",") for row in rows]
    assert [(cell[0], cell[1], cell[2]) for cell in cells] == [
        (claim_id, unit, verdict)
        for claim_id, units in sorted(VERDICTS.items())
        for unit, verdict in sorted(units.items())
    ]
    assert not re.search(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:", text)


def test_the_manifest_and_contract_pass_their_schemas_and_digests(demo: Demo) -> None:
    kit = demo.out / "kit"
    contract = json.loads((kit / "contract.json").read_text(encoding="utf-8"))
    validate_contract(contract)
    frozen = Ledger(demo.out / "ledger.jsonl").events()[1]["outputs"]["contract"]
    assert contract["content_sha256"] == contract_content_sha256(contract) == frozen
    assert contract["regression"]["golden_sha256"] == file_sha256(EXAMPLE / "golden.csv")

    manifest = json.loads((kit / "manifest.json").read_text(encoding="utf-8"))
    audit = json.loads((kit / "audit.json").read_text(encoding="utf-8"))
    validate_manifest(manifest, contract=contract, evidence=_packs(kit), audit=audit)
    assert manifest["status"] == "promoted"
    assert manifest["contract_content_sha256"] == frozen
    assert manifest["claim_digest"] == claim_digest_for(manifest) == _data(demo)["claim_digest"]


def test_every_artifact_in_the_envelope_has_the_sha256_it_states(demo: Demo) -> None:
    artifacts = _one_document(demo.done)["artifacts"]
    assert sorted(Path(artifact["name"]).suffix for artifact in artifacts) == [
        ".csv",
        ".json",
        ".json",
        ".svg",
    ]
    out = demo.out.resolve()
    for artifact in artifacts:
        path = Path(artifact["path"])
        assert path.name == artifact["name"] and path.is_relative_to(out)
        assert hashlib.sha256(path.read_bytes()).hexdigest() == artifact["sha256"]
    kit = out / "kit"
    for line in (kit / "SHA256SUMS").read_text(encoding="utf-8").splitlines():
        digest, name = line.split("  ", 1)
        assert hashlib.sha256((kit / name).read_bytes()).hexdigest() == digest, name


def test_the_kit_is_replayed_fully_by_the_bettong_command_offline(demo: Demo, offline: Path) -> None:
    done = _run(offline, CONSOLE, "replay", str(demo.out / "kit"))
    assert done.returncode == 0, done.stderr
    data = _one_document(done)["data"]
    assert (data["kind"], data["verified"], data["inconclusive"], data["fully_replayed"]) == (
        "kit",
        4,
        2,
        True,
    )


def test_one_changed_byte_in_an_evidence_record_makes_replay_fail_with_its_code(
    demo: Demo, offline: Path, tmp_path: Path
) -> None:
    kit = tmp_path / "kit"
    shutil.copytree(demo.out / "kit", kit)
    pack = _pack_of(kit, "mean")
    before = pack.stem
    data = bytearray(pack.read_bytes())
    at = data.index(b"widget-a") + len("widget-")
    assert data[at] == ord("a")
    data[at] = ord("A")
    pack.write_bytes(bytes(data))

    done = _run(offline, CONSOLE, "replay", str(kit))
    assert (done.returncode, _codes(done)) == (2, ["kit_digest_mismatch"])

    _resum(kit)
    done = _run(offline, CONSOLE, "replay", str(kit))
    assert (done.returncode, _codes(done)) == (2, ["kit_audit_mismatch"])  # not the pack it is named after

    # A careful forger renames the pack and lists it in the audit: the record's own seal still refuses it.
    after = hashlib.sha256(bytes(data)).hexdigest()
    pack.rename(pack.with_name(f"{after}.jsonl"))
    audit = kit / "audit.json"
    audit.write_bytes(audit.read_bytes().replace(before.encode(), after.encode()))
    _resum(kit)
    done = _run(offline, CONSOLE, "replay", str(kit))
    assert (done.returncode, _codes(done)) == (2, ["seal_mismatch"])


def test_two_runs_give_the_same_claim_digest_evidence_csv_figure_and_kit_records(
    demo: Demo, second: Demo
) -> None:
    assert _data(demo)["claim_digest"] == _data(second)["claim_digest"]
    for pattern in ("*-evidence.csv", "*-figure.svg"):
        assert _publication(demo.out, pattern).read_bytes() == _publication(second.out, pattern).read_bytes()
    stable = _stable_kit(demo.out / "kit")
    assert stable == _stable_kit(second.out / "kit")
    assert {name for name in stable if name.startswith("evidence/")} == {
        f"evidence/{path.name}" for path in _evidence_paths(demo.out / "kit")
    }


def test_a_run_leaves_the_example_folder_unchanged(demo: Demo) -> None:
    assert demo.example_after == demo.example_before
    assert not any("__pycache__" in path for path in demo.example_after)


def test_the_readme_says_the_data_is_synthetic_and_claims_nothing_about_the_world() -> None:
    text = " ".join((EXAMPLE / "README.md").read_text(encoding="utf-8").split())
    assert "The data is synthetic." in text
    assert "It claims nothing about the world" in text


def test_out_on_a_non_empty_folder_exits_5_and_changes_nothing(offline: Path, tmp_path: Path) -> None:
    out = tmp_path / "busy"
    (out / "sub").mkdir(parents=True)
    (out / "keep.txt").write_bytes(b"keep")
    (out / "sub" / "data.bin").write_bytes(b"\x00\x01")
    before = _snapshot(out)
    done = _demo(offline, out)
    assert done.returncode == 5
    assert _codes(done) == ["out_not_empty"]
    assert _one_document(done)["artifacts"] == []
    (log,) = _log_lines(done)
    assert (log["exit_code"], log["codes"]) == (5, ["out_not_empty"])
    assert _snapshot(out) == before


@pytest.mark.parametrize("args", [[], ["--bogus"]])
def test_a_usage_error_exits_2_with_one_envelope(offline: Path, args: Sequence[str]) -> None:
    done = _run(offline, DEMO, *args)
    assert (done.returncode, _codes(done)) == (2, ["usage_invalid"])
    (log,) = _log_lines(done)
    assert log["exit_code"] == 2


@pytest.mark.parametrize(
    "path",
    [
        "dist/synthetic_widgets-1.0.0-py3-none-any.whl",
        "build/lib/bettong/cli.py",
        "src/bettong.egg-info/PKG-INFO",
        "src/bettong/__pycache__/cli.cpython-312.pyc",
        "tests/.pytest_cache/v/cache/lastfailed",
        ".mypy_cache/3.12/bettong/cli.data.json",
        ".ruff_cache/0.8/cache",
        "examples/synthetic-widgets/out/publication/edition.json",
    ],
)
def test_git_ignores_build_output_and_caches(path: str) -> None:
    done = subprocess.run(["git", "-C", str(ROOT), "check-ignore", "-q", path], check=False)
    assert done.returncode == 0, f"{path} is not ignored"


def test_an_out_folder_at_the_repository_root_is_gitignored() -> None:
    done = subprocess.run(
        ["git", "-C", str(ROOT), "check-ignore", "-q", "demo-out/run/ledger.jsonl"], check=False
    )
    assert done.returncode == 0


def test_git_ls_files_lists_no_generated_file() -> None:
    listed = subprocess.run(
        ["git", "-C", str(ROOT), "ls-files", "-z"], capture_output=True, text=True, check=True
    ).stdout
    assert [path for path in listed.split("\0") if GENERATED.search(path)] == []
