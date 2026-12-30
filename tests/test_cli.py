"""The bettong command line through main() and run_command.

Covers the one-envelope contract, the exit codes, and each command: capabilities, doctor, init, validate, check and
replay. Everything runs in process with capsys, on a tmp_path, except four subprocess cases at the end: the installed
console script (help and capabilities), the generated lab CLI, and a fresh interpreter that imports bettong.
"""

import contextlib
import fcntl
import io
import itertools
import json
import math
import os
import re
import shutil
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence
from importlib.resources import files
from pathlib import Path
from typing import Any, NamedTuple

import lab
import pytest
from instances import data_sources, evidence, example_facts, second_reader, with_value, without
from lab import Formatter
from test_lab_cli import FREEZE, OPERATOR, SLUG, Lab, make_lab, publish, snapshot, verb
from test_lab_cli import run as run_lab

import bettong
from bettong import cli
from bettong.audit import build_audit
from bettong.canonical import canonical_json_bytes, digest_of, seal_record, sha256_hex
from bettong.cli import COMMANDS, CommandResult, capability_manifest, main, run_command
from bettong.contracts import contract_content_sha256
from bettong.errors import BettongError, BlockedError, PolicyDeniedError, PreconditionError, ValidationError
from bettong.evidence import build_evidence
from bettong.ledger import Ledger
from bettong.publication import build_manifest, derive_publication, evidence_rows
from bettong.replaykit import build_replay_kit
from bettong.scaffold import init_investigation
from bettong.schemas import validate_instance
from bettong.solver import FakeSolver, Verdict
from bettong.testing import (
    EMPTY,
    FEASIBLE,
    INFEASIBLE,
    claim_result,
    exploratory_contract,
    frozen_contract,
    observations,
    unit_rows,
)

ROOT = Path(__file__).resolve().parents[1]
PLAIN = "widgets"
HYPHEN = "widget-audit"
REVISION = "synthetic-revision"
TIMESTAMP = "2026-01-01T00:00:00Z"
UNITS = {"widget-1": FEASIBLE, "widget-2": INFEASIBLE, "widget-3": EMPTY}
ENVELOPE_KEYS = {"status", "command", "bettong_version", "artifacts", "errors", "data"}
ERROR_KEYS = {"code", "message", "next_action", "retryable"}
LOG_KEYS = {"at", "level", "event", "command", "exit_code", "codes"}
V2_NAMES = (
    "BettongError",
    "ValidationError",
    "BlockedError",
    "PolicyDeniedError",
    "PreconditionError",
    "canonical_json_bytes",
    "sha256_hex",
    "seal_record",
    "verify_seal",
    "parse_rational",
    "scale_to_integers",
    "load_contract",
    "contract_content_sha256",
    "rules_digest",
    "load_registry",
    "validate_registry",
    "Policy",
    "GateResult",
    "can_promote",
    "Store",
    "fetch_url",
    "ingest_bytes",
    "Verdict",
    "SolverResult",
    "run_solver",
    "FakeSolver",
    "build_evidence",
    "replay_evidence",
    "build_audit",
    "check_coverage",
    "build_manifest",
    "validate_manifest",
    "claim_digest_for",
    "build_replay_kit",
    "verify_replay_kit",
    "RegressionCase",
    "check_golden",
    "run_negative_controls",
    "qualify",
    "LeanBridge",
    "check_agreement",
    "Ledger",
    "RunState",
    "Actor",
    "build_attestation",
    "verify_attestation",
    "freeze_contract",
    "register_sources",
    "acquire_sources",
    "decode_population",
    "validate_population",
    "compare_readers",
    "check_population",
    "build_audit_report",
    "qualify_investigation",
    "build_publication_candidate",
    "attest_publication",
    "promote_publication",
    "record_example",
    "replay_evidence_record",
    "replay_evidence_records",
    "open_correction",
    "init_investigation",
    "capability_manifest",
    "__version__",
)


class Run(NamedTuple):
    """One call of main: its exit code, its stdout and its stderr."""

    code: int
    out: str
    err: str

    @property
    def envelope(self) -> dict[str, Any]:
        """The envelope on stdout, which must be one JSON document."""
        return json.loads(self.out)


class _NoRead(io.StringIO):
    """Stands in for stdin: a read of any kind fails, because no command may read stdin."""

    def _refuse(self, *_args: Any) -> Any:
        raise AssertionError("a command read stdin")

    read = readline = readlines = _refuse
    __iter__ = __next__ = _refuse


class _Terminal(io.StringIO):
    """Stands in for stdout on a terminal."""

    def isatty(self) -> bool:
        return True


@pytest.fixture(autouse=True)
def no_stdin(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "stdin", _NoRead())


def invoke(capsys: pytest.CaptureFixture[str], argv: list[str]) -> Run:
    code = main(argv)
    captured = capsys.readouterr()
    return Run(code, captured.out, captured.err)


def strict_json(text: str) -> Any:
    """Parse text as one JSON document, refusing NaN and Infinity, which JSON does not have."""

    def refuse(constant: str) -> None:
        raise ValueError(f"not JSON: {constant}")

    return json.loads(text, parse_constant=refuse)


# Building blocks: evidence records, replay kits and a scaffolded repository.


def _rows(unit: str) -> dict[str, list[dict[str, Any]]]:
    """What a record holds of the rows of a unit."""
    tables = unit_rows(observations(*UNITS[unit], unit_ref=unit))
    return {
        table: [{**row, "source_sha256": "a" * 64} for row in tables.get(table, ())]
        for table in ("published", "readings")
    }


def _evidence(unit: str, contract: dict[str, Any] | None = None) -> dict[str, Any]:
    return build_evidence(
        contract=contract or frozen_contract(),
        claim=claim_result(*UNITS[unit], unit_ref=unit),
        reported={"published.mean": UNITS[unit][0]},
        source={"id": unit, "url": f"https://widgets.example/{unit}", "sha256": "a" * 64, "ref": "row 1"},
        subject={"ref": unit, "grain": {}},
        rows=_rows(unit),
    )


MADE_BY = {
    "package": "bettong",
    "version": "2.0.0",
    "git_revision": REVISION,
    "actor": {"role": "operator", "agent_id": "agent-operator", "session_id": "session-audit"},
}


def _audit(contract: dict[str, Any], records: list[dict[str, Any]]) -> dict[str, Any]:
    audit = build_audit(
        contract=contract,
        example=example_facts(contract),
        frame={"kind": "confirmation", "window": "synthetic window"},
        evidence=[records],
        expected_refs=[("mean", record["subject"]["ref"]) for record in records],
        inputs={},
        made_by=MADE_BY,
        second_reader=second_reader(contract, [("mean", r["subject"]["ref"]) for r in records], records),
    )
    index = {"made_by": MADE_BY, "observations": "0" * 64, "packs": audit["packs"]}
    return {**audit, "inputs": {"observations": "0" * 64, "evidence": digest_of(index)}}


def _kit(base: Path, units: tuple[str, ...] = tuple(UNITS)) -> Path:
    """A replay kit of the given units, built by build_replay_kit. It has no manifest or attestation."""
    contract = frozen_contract()
    records = [_evidence(unit, contract) for unit in units]
    kit = base / "kit"
    build_replay_kit(kit, contract=contract, audit=_audit(contract, records), evidence=[records])
    return kit


def _write_kit(folder: Path, documents: dict[str, Any], records: list[dict[str, Any]]) -> Path:
    """Lay out a kit by hand, with SHA256SUMS, so that no build check stands in the way."""
    (folder / "evidence").mkdir(parents=True)
    sums = []
    pack = b"".join(canonical_json_bytes(record) + b"\n" for record in records)
    files = {name: canonical_json_bytes(document) for name, document in documents.items()}
    files[f"evidence/{sha256_hex(pack)}.jsonl"] = pack
    for name in sorted(files):
        (folder / name).write_bytes(files[name])
        sums.append(f"{sha256_hex(files[name])}  {name}\n")
    (folder / "SHA256SUMS").write_text("".join(sums), encoding="utf-8")
    return folder


def _attested_kit(base: Path) -> Path:
    """A promoted kit whose attestation came from the session that made its evidence: a refused kit."""
    contract = frozen_contract()
    records = [_evidence(unit, contract) for unit in UNITS]
    _, files = derive_publication(evidence_rows([records]), contract["publication"]["csv_columns"])
    sources = [{key: record["source"][key] for key in ("id", "url", "sha256")} for record in records]
    candidate = build_manifest(
        contract=contract,
        status="candidate",
        fields={"result": "1 of 3 published means disagree"},
        sources=sources,
        files={"evidence.csv": sha256_hex(files["evidence.csv"])},
        audit=_audit(contract, records),
    )
    attestation = {
        "schema": "bettong.attestation/3",
        "finding_counts": {},
        "subject_digest": candidate["claim_digest"],
        "actor": {"role": "verifier", "agent_id": "agent-verifier", "session_id": "session-audit"},
        "statements": ["evidence_replayed", "second_reader_agrees", "regression_passed", "coverage_met"],
        "ledger_ref": "seq:1",
        "at": TIMESTAMP,
    }
    signed = {**candidate, "status": "promoted", "attestation": digest_of(attestation)}
    documents = {
        "contract.json": contract,
        "audit.json": _audit(contract, records),
        "manifest.json": signed,
        "attestation.json": attestation,
    }
    return _write_kit(base / "kit", documents, records)


def _scaffold(base: Path) -> Path:
    repo = base / "repo"
    repo.mkdir(exist_ok=True)
    init_investigation(PLAIN, repo)
    return repo


def _data(base: Path) -> Path:
    data = base / "data"
    data.mkdir(exist_ok=True)
    return data


def _contract_file(base: Path, contract: dict[str, Any]) -> Path:
    path = base / "contract.json"
    path.write_text(json.dumps(contract), encoding="utf-8")
    return path


def _hold_store_lock(data: Path, stack: contextlib.ExitStack) -> None:
    """Hold the store lock, as a writer does, until the stack closes."""
    (data / ".lock").write_text("", encoding="utf-8")
    descriptor = os.open(data / ".lock", os.O_RDONLY)
    fcntl.flock(descriptor, fcntl.LOCK_EX)
    stack.callback(os.close, descriptor)


# Setups for the envelope scenarios. Each one builds its files, may patch, and returns argv.

Setup = Callable[[Path, pytest.MonkeyPatch, contextlib.ExitStack], list[str]]


def _capabilities(base: Path, mp: pytest.MonkeyPatch, stack: contextlib.ExitStack) -> list[str]:
    return ["capabilities"]


def _doctor_ok(base: Path, mp: pytest.MonkeyPatch, stack: contextlib.ExitStack) -> list[str]:
    return ["doctor", "--data-dir", str(_data(base))]


def _doctor_locked(base: Path, mp: pytest.MonkeyPatch, stack: contextlib.ExitStack) -> list[str]:
    data = _data(base)
    _hold_store_lock(data, stack)
    return ["doctor", "--data-dir", str(data)]


def _doctor_missing(base: Path, mp: pytest.MonkeyPatch, stack: contextlib.ExitStack) -> list[str]:
    return ["doctor", "--data-dir", str(base / "absent")]


def _init(base: Path, mp: pytest.MonkeyPatch, stack: contextlib.ExitStack) -> list[str]:
    repo = base / "repo"
    repo.mkdir()
    return ["init", PLAIN, "--into", str(repo)]


def _init_again(base: Path, mp: pytest.MonkeyPatch, stack: contextlib.ExitStack) -> list[str]:
    return ["init", PLAIN, "--into", str(_scaffold(base))]


def _validate_contract(base: Path, mp: pytest.MonkeyPatch, stack: contextlib.ExitStack) -> list[str]:
    return ["validate", "contract", str(_contract_file(base, frozen_contract()))]


def _validate_contract_invalid(base: Path, mp: pytest.MonkeyPatch, stack: contextlib.ExitStack) -> list[str]:
    return ["validate", "contract", str(_contract_file(base, without(frozen_contract(), ["question"])))]


def _check_fresh(base: Path, mp: pytest.MonkeyPatch, stack: contextlib.ExitStack) -> list[str]:
    return ["check", "--repo", str(_scaffold(base)), "--data-dir", str(_data(base))]


def _check_damaged(base: Path, mp: pytest.MonkeyPatch, stack: contextlib.ExitStack) -> list[str]:
    repo = _scaffold(base)
    (repo / f"contracts/{PLAIN}-contract-v1.json").write_text("{", encoding="utf-8")
    return ["check", "--repo", str(repo), "--data-dir", str(_data(base))]


def _replay_record(base: Path, mp: pytest.MonkeyPatch, stack: contextlib.ExitStack) -> list[str]:
    path = base / "record.json"
    path.write_text(json.dumps(_evidence("widget-1")), encoding="utf-8")
    return ["replay", str(path)]


def _replay_undecided(base: Path, mp: pytest.MonkeyPatch, stack: contextlib.ExitStack) -> list[str]:
    path = base / "record.json"
    path.write_text(json.dumps(_evidence("widget-3")), encoding="utf-8")
    return ["replay", str(path)]


def _replay_attested_kit(base: Path, mp: pytest.MonkeyPatch, stack: contextlib.ExitStack) -> list[str]:
    return ["replay", str(_attested_kit(base))]


def _unknown_command(base: Path, mp: pytest.MonkeyPatch, stack: contextlib.ExitStack) -> list[str]:
    return ["nope"]


def _no_command(base: Path, mp: pytest.MonkeyPatch, stack: contextlib.ExitStack) -> list[str]:
    return []


def _missing_flag(base: Path, mp: pytest.MonkeyPatch, stack: contextlib.ExitStack) -> list[str]:
    return ["doctor"]


def _raise_unexpected(*_args: Any, **_kwargs: Any) -> Any:
    raise RuntimeError("the secret detail 42 must not leave the process")


def _raise_interrupt(*_args: Any, **_kwargs: Any) -> Any:
    raise KeyboardInterrupt


def _unexpected(base: Path, mp: pytest.MonkeyPatch, stack: contextlib.ExitStack) -> list[str]:
    mp.setattr(cli, "capability_manifest", _raise_unexpected)
    return ["capabilities"]


def _interrupted(base: Path, mp: pytest.MonkeyPatch, stack: contextlib.ExitStack) -> list[str]:
    mp.setattr(cli, "capability_manifest", _raise_interrupt)
    return ["capabilities"]


# (setup, exit code, error codes, command) for each scenario: every outcome a main() call can give.
SCENARIOS = [
    pytest.param(_capabilities, 0, [], "capabilities", id="capabilities"),
    pytest.param(_doctor_ok, 0, [], "doctor", id="doctor-ok"),
    pytest.param(_doctor_locked, 3, ["store_locked"], "doctor", id="doctor-locked"),
    pytest.param(_doctor_missing, 5, ["data_root_missing"], "doctor", id="doctor-missing-data"),
    pytest.param(_init, 0, [], "init", id="init"),
    pytest.param(_init_again, 5, ["scaffold_collision"], "init", id="init-again"),
    pytest.param(_validate_contract, 0, [], "validate", id="validate-contract"),
    pytest.param(_validate_contract_invalid, 2, ["schema_invalid"], "validate", id="validate-invalid"),
    pytest.param(_check_fresh, 0, [], "check", id="check-fresh-scaffold"),
    pytest.param(_check_damaged, 2, ["invalid_json"], "check", id="check-damaged"),
    pytest.param(_replay_record, 0, [], "replay", id="replay-verified"),
    pytest.param(_replay_undecided, 3, ["replay_inconclusive"], "replay", id="replay-inconclusive"),
    pytest.param(_replay_attested_kit, 4, ["same_session"], "replay", id="replay-policy-denied"),
    pytest.param(_unknown_command, 2, ["usage_invalid"], "usage", id="usage-unknown-command"),
    pytest.param(_no_command, 2, ["usage_invalid"], "usage", id="usage-no-command"),
    pytest.param(_missing_flag, 2, ["usage_invalid"], "usage", id="usage-missing-flag"),
    pytest.param(_unexpected, 1, ["internal"], "capabilities", id="unexpected-error"),
    pytest.param(_interrupted, 1, ["interrupted"], "capabilities", id="interrupted"),
]


def _run_scenario(
    setup: Setup, base: Path, capsys: pytest.CaptureFixture[str], mp: pytest.MonkeyPatch
) -> Run:
    with contextlib.ExitStack() as stack:
        argv = setup(base, mp, stack)
        return invoke(capsys, argv)


@pytest.mark.parametrize(("setup", "code", "codes", "command"), SCENARIOS)
def test_each_outcome_prints_exactly_one_envelope_with_the_spec_keys(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    setup: Setup,
    code: int,
    codes: list[str],
    command: str,
) -> None:
    run = _run_scenario(setup, tmp_path, capsys, monkeypatch)
    assert run.code == code
    assert len(run.out.splitlines()) == 1  # no terminal here, so one line
    env = run.envelope
    assert set(env) == ENVELOPE_KEYS
    assert (env["command"], env["status"], env["bettong_version"]) == (
        command,
        "error" if codes else "ok",
        bettong.__version__,
    )
    assert [error["code"] for error in env["errors"]] == codes
    assert all(set(error) == ERROR_KEYS for error in env["errors"])
    assert all(isinstance(error["retryable"], bool) for error in env["errors"])


@pytest.mark.parametrize(("setup", "code", "codes", "command"), SCENARIOS)
def test_stderr_is_one_log_line_with_the_documented_fields(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    setup: Setup,
    code: int,
    codes: list[str],
    command: str,
) -> None:
    run = _run_scenario(setup, tmp_path, capsys, monkeypatch)
    (line,) = run.err.splitlines()
    log = json.loads(line)
    assert set(log) == LOG_KEYS
    assert (log["event"], log["command"], log["exit_code"], log["codes"]) == (
        "command_finished",
        command,
        code,
        codes,
    )
    assert log["level"] == ("error" if codes else "info")
    assert "traceback" not in log


def test_an_unexpected_error_leaves_its_text_out_of_stdout_and_stderr(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    run = _run_scenario(_unexpected, tmp_path, capsys, monkeypatch)
    assert run.code == 1
    assert "secret" not in run.out and "secret" not in run.err
    assert "Traceback" not in run.out + run.err
    assert run.envelope["errors"][0]["message"] == "unexpected RuntimeError"
    assert "traceback" not in json.loads(run.err)


def test_debug_puts_the_traceback_only_in_the_log_line(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cli, "capability_manifest", _raise_unexpected)
    run = invoke(capsys, ["capabilities", "--debug"])
    assert run.code == 1
    log = json.loads(run.err)
    assert "RuntimeError" in log["traceback"] and "secret detail 42" in log["traceback"]
    assert "secret" not in run.out and "Traceback" not in run.out
    assert run.envelope["errors"][0]["message"] == "unexpected RuntimeError"


@pytest.mark.parametrize(
    ("argv", "message"),
    [
        pytest.param([], "required: command", id="no-command"),
        pytest.param(["nope"], "invalid choice", id="unknown-command"),
        pytest.param(["doctor"], "--data-dir", id="missing-flag"),
        pytest.param(["replay", "x", "--solver", "cvc"], "invalid choice", id="bad-choice"),
    ],
)
def test_usage_errors_carry_argparse_message_and_exit_2(
    capsys: pytest.CaptureFixture[str], argv: list[str], message: str
) -> None:
    run = invoke(capsys, argv)
    assert run.code == 2
    assert run.envelope["command"] == "usage"
    assert run.envelope["errors"][0]["code"] == "usage_invalid"
    assert message in run.envelope["errors"][0]["message"]
    assert run.envelope["data"] == {}


def _tables() -> dict[str, tuple[Mapping[str, Any], tuple[Any, ...]]]:
    """The command tables with their shared flags: bettong's, and a lab's (its verbs only bind the lab)."""
    return {
        "bettong": (COMMANDS, cli._SHARED),
        "lab": (cli._lab_commands(None), (*cli._LAB_FLAGS, *cli._SHARED)),
    }


def _argv(verb: str, arguments: Sequence[Any], target: str, value: str) -> list[str]:
    """The argv of verb with every required argument filled in, and the argument named target given value."""
    argv = [verb]
    for names, options in arguments:
        flag = names[0]
        if flag == target:
            given = [value]
        elif not flag.startswith("-"):
            given = [(options.get("choices") or ("placeholder",))[0]]
        elif options.get("required"):
            given = ["placeholder"]
        else:
            continue
        argv += given if not flag.startswith("-") else [flag, *given]
    return argv


# Found by walking the tables, so a new PATH argument is covered without an edit here.
EMPTY_PATH_CASES = [
    (table, verb, names[0])
    for table, (commands, shared) in _tables().items()
    for verb, command in commands.items()
    for names, options in (*shared, *command.arguments)
    if options.get("metavar") == "PATH" or options.get("type") is cli._path
]


@pytest.mark.parametrize(
    ("table", "verb", "name"), EMPTY_PATH_CASES, ids=["-".join(c) for c in EMPTY_PATH_CASES]
)
def test_an_empty_path_argument_is_a_usage_error_and_creates_nothing(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    table: str,
    verb: str,
    name: str,
) -> None:
    lab = make_lab(tmp_path / "lab")
    monkeypatch.chdir(tmp_path)  # an empty path would otherwise mean the current folder
    commands, shared = _tables()[table]
    arguments = (*shared, *commands[verb].arguments)
    # The same argv with a value in place of the empty one must parse, so the empty string is the only problem.
    parser = cli._parser(commands, prog=table, shared=shared)
    parser.parse_args(_argv(verb, arguments, name, "widgets"))
    before = snapshot(tmp_path)
    argv = _argv(verb, arguments, name, "")
    run = invoke(capsys, argv) if table == "bettong" else run_lab(lab, argv)
    assert run.code == 2
    assert [error["code"] for error in run.envelope["errors"]] == ["usage_invalid"]
    assert snapshot(tmp_path) == before


def test_help_prints_argparse_text_on_stdout_and_exits_zero(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as caught:
        main(["--help"])
    assert caught.value.code == 0
    out = capsys.readouterr().out
    assert out.startswith("usage: bettong")
    with pytest.raises(json.JSONDecodeError):
        json.loads(out)  # help is the one output that is not an envelope


# The envelope, built by run_command with work of its own. The data and the exit codes are what matter here.


def _work(data: dict[str, Any] | None = None, **kwargs: Any) -> Callable[[], CommandResult]:
    return lambda: CommandResult(data or {}, **kwargs)


def _raising(error: BaseException) -> Callable[[], CommandResult]:
    def work() -> CommandResult:
        raise error

    return work


CLASSES = {
    2: lambda: ValidationError("the input is wrong", code="schema_invalid"),
    5: lambda: PreconditionError("the precondition fails", code="file_missing"),
    3: lambda: BlockedError("the run is blocked", code="domain_adapter_missing"),
    4: lambda: PolicyDeniedError("the policy denies it", code="role_not_allowed"),
    1: lambda: BettongError("an unclassified failure", code="internal"),
}
ORDER = (2, 5, 3, 4, 1)


@pytest.mark.parametrize(("first", "second"), list(itertools.permutations(ORDER, 2)))
def test_two_errors_give_the_first_code_in_the_order_2_5_3_4_then_1(
    capsys: pytest.CaptureFixture[str], first: int, second: int
) -> None:
    errors = [CLASSES[first](), CLASSES[second]()]
    code = run_command("probe", _work(errors=errors), debug=False, pretty=False)
    assert code == min(first, second, key=ORDER.index)
    assert capsys.readouterr().out.count("\n") == 1


@pytest.mark.parametrize("code", ORDER)
def test_a_single_error_gives_its_own_exit_code(capsys: pytest.CaptureFixture[str], code: int) -> None:
    assert run_command("probe", _work(errors=[CLASSES[code]()]), debug=False, pretty=False) == code


def test_all_five_errors_give_2(capsys: pytest.CaptureFixture[str]) -> None:
    errors = [CLASSES[code]() for code in reversed(ORDER)]
    assert run_command("probe", _work(errors=errors), debug=False, pretty=False) == 2


@pytest.mark.parametrize(
    ("work", "code", "failure"),
    [
        pytest.param(_raising(KeyboardInterrupt()), 1, "interrupted", id="keyboard-interrupt"),
        pytest.param(_raising(SystemExit(3)), 1, "internal", id="adapter-exits"),
        pytest.param(_work({"value": object()}), 1, "internal", id="unserialisable-data"),
    ],
)
def test_interrupts_exits_and_unserialisable_data_give_one_envelope(
    capsys: pytest.CaptureFixture[str], work: Callable[[], CommandResult], code: int, failure: str
) -> None:
    assert run_command("probe", work, debug=False, pretty=False) == code
    env = json.loads(capsys.readouterr().out)
    assert [error["code"] for error in env["errors"]] == [failure]
    assert env["data"] == {}


def test_an_adapter_print_leaves_one_envelope_on_stdout(capsys: pytest.CaptureFixture[str]) -> None:
    def chatty() -> CommandResult:
        print("adapter chatter")
        return CommandResult({"done": True})

    assert run_command("probe", chatty, debug=False, pretty=False) == 0
    out = capsys.readouterr().out
    assert len(out.splitlines()) == 1
    assert json.loads(out)["data"] == {"done": True}


def test_stderr_holds_only_jsonl_when_an_adapter_prints(capsys: pytest.CaptureFixture[str]) -> None:
    def chatty() -> CommandResult:
        print("adapter chatter")
        return CommandResult({})

    run_command("probe", chatty, debug=False, pretty=False)
    for line in capsys.readouterr().err.splitlines():
        json.loads(line)


def test_data_with_nan_still_gives_strict_json_and_internal_error(capsys: pytest.CaptureFixture[str]) -> None:
    code = run_command("probe", _work({"value": math.nan}), debug=False, pretty=False)
    env = strict_json(capsys.readouterr().out)
    assert (code, [error["code"] for error in env["errors"]], env["data"]) == (1, ["internal"], {})


def test_a_terminal_gets_an_indented_envelope(monkeypatch: pytest.MonkeyPatch) -> None:
    terminal = _Terminal()
    monkeypatch.setattr(sys, "stdout", terminal)
    assert main(["capabilities"]) == 0
    text = terminal.getvalue()
    assert text.count("\n") > 10
    assert json.loads(text)["status"] == "ok"


def test_json_keeps_a_terminal_on_one_line(monkeypatch: pytest.MonkeyPatch) -> None:
    terminal = _Terminal()
    monkeypatch.setattr(sys, "stdout", terminal)
    assert main(["capabilities", "--json"]) == 0
    assert terminal.getvalue().count("\n") == 1


# capabilities: the manifest, its schema, and the parser's commands and flags.


def _help(capsys: pytest.CaptureFixture[str], *argv: str) -> str:
    with pytest.raises(SystemExit) as caught:
        main([*argv, "--help"])
    assert caught.value.code == 0
    return capsys.readouterr().out


def test_the_capability_manifest_validates_against_its_schema(capsys: pytest.CaptureFixture[str]) -> None:
    run = invoke(capsys, ["capabilities"])
    data = run.envelope["data"]
    validate_instance("capability-manifest", data)
    assert data["schema"] == "bettong.capability-manifest/1"
    assert data["limits"] == dict.fromkeys(
        ("max_total_bytes", "max_objects", "max_runtime_seconds", "max_solver_calls"), 0
    )


def test_the_manifest_lists_the_parser_commands_in_order(capsys: pytest.CaptureFixture[str]) -> None:
    names = [command["name"] for command in capability_manifest()["commands"]]
    assert names == [
        "prepare",
        "run",
        "lookup",
        "inspect",
        "plan",
        "investigate",
        "verify",
        "compare",
        "explain",
        "population",
        "projection",
        "review",
        "kit",
        "capabilities",
        "doctor",
        "init",
        "compile",
        "validate",
        "check",
        "example",
        "replay",
    ]
    assert re.findall(r"^    ([a-z]+)  ", _help(capsys), re.MULTILINE) == names


@pytest.mark.parametrize("name", list(COMMANDS))
def test_each_command_help_shows_exactly_the_flags_in_its_manifest_entry(
    capsys: pytest.CaptureFixture[str], name: str
) -> None:
    (entry,) = [command for command in capability_manifest()["commands"] if command["name"] == name]
    text = _help(capsys, name)
    # Positionals are left out: argparse shows a positional's choices in place of its name.
    flags = set(re.findall(r"--[a-z][a-z-]*", text)) - {"--help"}
    assert flags == {item for item in entry["inputs"] if item.startswith("--")}


@pytest.mark.parametrize(("setup", "code", "codes", "command"), SCENARIOS)
def test_every_exit_code_seen_for_a_command_is_one_it_declares(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    setup: Setup,
    code: int,
    codes: list[str],
    command: str,
) -> None:
    run = _run_scenario(setup, tmp_path, capsys, monkeypatch)
    assert run.code == code
    if command in {entry["name"] for entry in capability_manifest()["commands"]}:
        (entry,) = [item for item in capability_manifest()["commands"] if item["name"] == command]
        assert run.code in entry["exit_codes"]


# doctor: every check and its code, and the snapshot proving that nothing is created or changed.


def _doctor_args(base: Path, contract: dict[str, Any] | None = None) -> list[str]:
    data = _data(base)
    argv = ["doctor", "--data-dir", str(data)]
    if contract is not None:
        argv += ["--contract", str(_contract_file(base, contract))]
    return argv


def _doctor_python_old(base: Path, mp: pytest.MonkeyPatch, stack: contextlib.ExitStack) -> list[str]:
    mp.setattr(sys, "version_info", (3, 11, 9, "final", 0))
    return _doctor_args(base)


def _doctor_relative(base: Path, mp: pytest.MonkeyPatch, stack: contextlib.ExitStack) -> list[str]:
    return ["doctor", "--data-dir", "relative/data"]


def _doctor_symlink(base: Path, mp: pytest.MonkeyPatch, stack: contextlib.ExitStack) -> list[str]:
    os.symlink(_data(base), base / "link")
    return ["doctor", "--data-dir", str(base / "link")]


def _doctor_not_writable(base: Path, mp: pytest.MonkeyPatch, stack: contextlib.ExitStack) -> list[str]:
    mp.setattr(os, "access", lambda *_args, **_kwargs: False)
    return _doctor_args(base)


def _doctor_inspection_fails(base: Path, mp: pytest.MonkeyPatch, stack: contextlib.ExitStack) -> list[str]:
    def denied(*_args: Any, **_kwargs: Any) -> bool:
        raise PermissionError(13, "Permission denied")

    mp.setattr(os, "access", denied)
    return _doctor_args(base)


def _doctor_git_tree(base: Path, mp: pytest.MonkeyPatch, stack: contextlib.ExitStack) -> list[str]:
    (base / ".git").mkdir()
    return _doctor_args(base)


def _doctor_holds_lock(base: Path, mp: pytest.MonkeyPatch, stack: contextlib.ExitStack) -> list[str]:
    data = _data(base)
    _hold_store_lock(data, stack)
    return ["doctor", "--data-dir", str(data)]


def _doctor_lock_is_a_link(base: Path, mp: pytest.MonkeyPatch, stack: contextlib.ExitStack) -> list[str]:
    data = _data(base)
    os.symlink(base / "contract.json", data / ".lock")
    return ["doctor", "--data-dir", str(data)]


def _doctor_contract_not_json(base: Path, mp: pytest.MonkeyPatch, stack: contextlib.ExitStack) -> list[str]:
    path = base / "contract.json"
    path.write_text("{", encoding="utf-8")
    return ["doctor", "--data-dir", str(_data(base)), "--contract", str(path)]


def _doctor_contract_missing(base: Path, mp: pytest.MonkeyPatch, stack: contextlib.ExitStack) -> list[str]:
    return ["doctor", "--data-dir", str(_data(base)), "--contract", str(base / "absent.json")]


def _doctor_no_z3(base: Path, mp: pytest.MonkeyPatch, stack: contextlib.ExitStack) -> list[str]:
    mp.setitem(sys.modules, "z3", None)  # an import of z3 now fails
    return _doctor_args(base, exploratory_contract())


def _doctor_redecider_missing(base: Path, mp: pytest.MonkeyPatch, stack: contextlib.ExitStack) -> list[str]:
    solver = {
        "engine": "z3",
        "timeout_seconds": 10,
        "independent": {
            "required": False,
            "engine": "lean",
            "command": ["bettong-no-such-binary"],
            "command_sha256": "0" * 64,
            "timeout_seconds": 10,
        },
    }
    return _doctor_args(base, exploratory_contract(solver=solver))


def _doctor_redecider_found(base: Path, mp: pytest.MonkeyPatch, stack: contextlib.ExitStack) -> list[str]:
    solver = {
        "engine": "z3",
        "timeout_seconds": 10,
        "independent": {
            "required": False,
            "engine": "lean",
            "command": [sys.executable],
            "command_sha256": "0" * 64,
            "timeout_seconds": 10,
        },
    }
    return _doctor_args(base, exploratory_contract(solver=solver))


OK_PREFIX = [
    ("python", "ok"),
    ("data_dir", "ok"),
    ("writable", "ok"),
    ("git_tree", "ok"),
    ("store_lock", "ok"),
]
DATA_FAIL = [("python", "ok"), ("data_dir", "fail")]


@pytest.mark.parametrize(
    ("setup", "code", "codes", "checks"),
    [
        pytest.param(_doctor_ok, 0, [], OK_PREFIX, id="all-ok"),
        pytest.param(
            _doctor_git_tree,
            0,
            [],
            [*OK_PREFIX[:3], ("git_tree", "warn"), ("store_lock", "ok")],
            id="git-tree-warns",
        ),
        pytest.param(
            _doctor_python_old,
            5,
            ["python_unsupported"],
            [("python", "fail"), *OK_PREFIX[1:]],
            id="python-too-old",
        ),
        pytest.param(_doctor_relative, 5, ["data_root_not_absolute"], DATA_FAIL, id="data-dir-relative"),
        pytest.param(
            lambda b, m, s: ["doctor", "--data-dir", str(b / "absent")],
            5,
            ["data_root_missing"],
            DATA_FAIL,
            id="data-dir-missing",
        ),
        pytest.param(_doctor_symlink, 5, ["data_root_unsafe"], DATA_FAIL, id="data-dir-symlink"),
        pytest.param(
            _doctor_not_writable,
            5,
            ["data_root_not_writable"],
            [*OK_PREFIX[:2], ("writable", "fail"), *OK_PREFIX[3:]],
            id="not-writable",
        ),
        pytest.param(
            _doctor_inspection_fails,
            5,
            ["file_unreadable"],
            [*OK_PREFIX[:1], ("data_dir", "ok"), ("data_dir", "fail")],
            id="cannot-inspect",
        ),
        pytest.param(
            _doctor_holds_lock,
            3,
            ["store_locked"],
            [*OK_PREFIX[:4], ("store_lock", "fail")],
            id="store-locked",
        ),
        pytest.param(
            _doctor_lock_is_a_link,
            5,
            ["file_unreadable"],
            [*OK_PREFIX[:4], ("store_lock", "fail")],
            id="lock-is-a-link",
        ),
        pytest.param(
            _doctor_contract_not_json,
            2,
            ["invalid_json"],
            [*OK_PREFIX, ("contract", "fail")],
            id="contract-invalid",
        ),
        pytest.param(
            _doctor_contract_missing,
            5,
            ["file_missing"],
            [*OK_PREFIX, ("contract", "fail")],
            id="contract-missing",
        ),
        pytest.param(
            _doctor_no_z3,
            5,
            ["solver_missing"],
            [*OK_PREFIX, ("contract", "ok"), ("z3", "fail")],
            id="z3-missing",
        ),
        pytest.param(
            _doctor_redecider_missing,
            5,
            ["redecider_missing"],
            [*OK_PREFIX, ("contract", "ok"), ("z3", "ok"), ("redecider", "fail")],
            id="redecider-missing",
        ),
        pytest.param(
            _doctor_redecider_found,
            0,
            [],
            [*OK_PREFIX, ("contract", "ok"), ("z3", "ok"), ("redecider", "ok")],
            id="redecider-found",
        ),
    ],
)
def test_doctor_reports_each_check_and_changes_nothing(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    setup: Setup,
    code: int,
    codes: list[str],
    checks: list[tuple[str, str]],
) -> None:
    with contextlib.ExitStack() as stack:
        argv = setup(tmp_path, monkeypatch, stack)
        before = snapshot(tmp_path)
        run = invoke(capsys, argv)
        assert snapshot(tmp_path) == before
    assert (run.code, [error["code"] for error in run.envelope["errors"]]) == (code, codes)
    assert [(check["name"], check["status"]) for check in run.envelope["data"]["checks"]] == checks


# init: the artifacts, their digests, and the refusal of a second run.


def test_init_reports_each_artifact_with_its_digest(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    run = invoke(capsys, ["init", PLAIN, "--into", str(repo)])
    assert run.code == 0
    env = run.envelope
    written = sorted(path.relative_to(repo).as_posix() for path in repo.rglob("*") if path.is_file())
    assert len(written) == 18
    assert sorted(Path(item["path"]).relative_to(repo).as_posix() for item in env["artifacts"]) == written
    for item in env["artifacts"]:
        assert item["name"] == Path(item["path"]).name
        assert item["sha256"] == sha256_hex(Path(item["path"]).read_bytes())
    assert set(env["data"]["created"]) == {item["path"] for item in env["artifacts"]}
    assert (env["data"]["reused"], env["data"]["data_env"]) == ([], "WIDGETS_DATA_DIR")
    assert f"bettong[solver]=={bettong.__version__}" in env["data"]["next_action"]


SLUG_FILES = (
    f"contracts/{PLAIN}-contract-v1.json",
    f"investigations/{PLAIN}/REPORT.md",
    f"investigations/{PLAIN}/replay.md",
    f"investigations/{PLAIN}/ledger.jsonl",
    f"src/{PLAIN}/__init__.py",
    f"src/{PLAIN}/reader.py",
    f"src/{PLAIN}/cli.py",
    f"tests/test_{PLAIN}_synthetic.py",
    f"docs/{PLAIN.upper()}_VERIFICATION.md",
)


def test_a_second_init_refuses_and_lists_every_collision(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _scaffold(tmp_path)
    before = snapshot(tmp_path)
    run = invoke(capsys, ["init", PLAIN, "--into", str(repo)])
    assert (run.code, run.envelope["artifacts"]) == (5, [])
    assert [error["code"] for error in run.envelope["errors"]] == ["scaffold_collision"]
    message = run.envelope["errors"][0]["message"]
    assert all(name in message for name in SLUG_FILES)
    assert snapshot(tmp_path) == before


# validate: each kind, valid and invalid; the formatter on a kit; sys.path stays as it is.


def _draft_manifest() -> dict[str, Any]:
    """A draft manifest, which carries no claims, as build_manifest makes it."""
    return build_manifest(contract=frozen_contract(), status="draft", fields={}, sources=[], files={})


@pytest.mark.parametrize(
    ("kind", "document"),
    [
        pytest.param("contract", frozen_contract(), id="contract"),
        pytest.param("registry", data_sources(), id="registry"),
        pytest.param("manifest", _draft_manifest(), id="manifest"),
        pytest.param("evidence", evidence(), id="evidence"),
    ],
)
def test_validate_accepts_a_valid_document_of_each_kind(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], kind: str, document: dict[str, Any]
) -> None:
    path = tmp_path / f"{kind}.json"
    path.write_text(json.dumps(document), encoding="utf-8")
    run = invoke(capsys, ["validate", kind, str(path)])
    assert (run.code, run.envelope["data"]) == (0, {"kind": kind, "valid": True})


@pytest.mark.parametrize(
    ("kind", "document", "code"),
    [
        pytest.param("contract", without(frozen_contract(), ["question"]), "schema_invalid", id="contract"),
        pytest.param("registry", without(data_sources(), ["schema"]), "schema_invalid", id="registry"),
        pytest.param(
            "manifest",
            with_value(_draft_manifest(), ["result"], "claims a result"),
            "schema_invalid",
            id="manifest",
        ),
        pytest.param("evidence", without(evidence(), ["digest"]), "schema_invalid", id="evidence"),
    ],
)
def test_validate_refuses_an_invalid_document_of_each_kind(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], kind: str, document: dict[str, Any], code: str
) -> None:
    path = tmp_path / f"{kind}.json"
    path.write_text(json.dumps(document), encoding="utf-8")
    run = invoke(capsys, ["validate", kind, str(path)])
    assert (run.code, [error["code"] for error in run.envelope["errors"]]) == (2, [code])


def _formatted_kit(base: Path, result: str | None = None) -> Path:
    """A kit whose manifest text and figure are what lab.Formatter derives from its evidence. result, when given,
    replaces the text, and the claim digest is made again for it, so only the formatter can refuse the kit."""
    contract = frozen_contract()
    records = [_evidence(unit, contract) for unit in UNITS]
    rows = list(evidence_rows([records]))
    formatter = Formatter()
    figure = base / "figure.svg"
    formatter.regenerate_figure(figure, iter(rows))
    _, files = derive_publication(rows, contract["publication"]["csv_columns"])
    sources = [{key: record["source"][key] for key in ("id", "url", "sha256")} for record in records]
    fields = formatter.derive_fields(iter(rows))
    if result is not None:
        fields["result"] = result
    document = build_manifest(
        contract=contract,
        status="candidate",
        fields=fields,
        sources=sources,
        files={
            "evidence.csv": sha256_hex(files["evidence.csv"]),
            "figure.svg": sha256_hex(figure.read_bytes()),
        },
        audit=_audit(contract, records),
    )
    documents = {
        "contract.json": contract,
        "audit.json": _audit(contract, records),
        "manifest.json": document,
    }
    return _write_kit(base / "kit", documents, records)


def test_a_formatter_that_matches_the_kit_is_accepted(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    kit = _formatted_kit(tmp_path)
    run = invoke(capsys, ["validate", "manifest", str(kit / "manifest.json"), "--formatter", "lab:Formatter"])
    assert (run.code, run.envelope["data"]) == (0, {"kind": "manifest", "valid": True})


def test_a_manifest_text_that_differs_from_the_formatter_is_a_mismatch(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    kit = _formatted_kit(tmp_path, result="0 of 3 published means disagree")
    run = invoke(capsys, ["validate", "manifest", str(kit / "manifest.json"), "--formatter", "lab:Formatter"])
    assert (run.code, [error["code"] for error in run.envelope["errors"]]) == (2, ["derivation_mismatch"])


def test_a_formatter_given_an_instance_is_used_as_it_is(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(lab, "FORMATTER", Formatter(), raising=False)
    kit = _formatted_kit(tmp_path)
    run = invoke(capsys, ["validate", "manifest", str(kit / "manifest.json"), "--formatter", "lab:FORMATTER"])
    assert run.code == 0


@pytest.mark.parametrize("name", ["contract.json", "audit.json"])
def test_a_kit_folder_without_its_contract_or_audit_is_missing_input(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], name: str
) -> None:
    kit = _formatted_kit(tmp_path)
    (kit / name).unlink()
    run = invoke(capsys, ["validate", "manifest", str(kit / "manifest.json"), "--formatter", "lab:Formatter"])
    assert (run.code, [error["code"] for error in run.envelope["errors"]]) == (
        5,
        ["validation_input_missing"],
    )


def test_a_formatter_needs_the_manifest_of_a_kit(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    kit = _formatted_kit(tmp_path)
    copy = tmp_path / "loose.json"
    shutil.copy(kit / "manifest.json", copy)
    run = invoke(capsys, ["validate", "manifest", str(copy), "--formatter", "lab:Formatter"])
    assert (run.code, [error["code"] for error in run.envelope["errors"]]) == (
        5,
        ["validation_input_missing"],
    )


@pytest.mark.parametrize(
    ("spec", "code", "exit_code", "detail"),
    [
        pytest.param("lab", "formatter_invalid", 2, None, id="no-attribute"),
        pytest.param("lab:", "formatter_invalid", 2, None, id="empty-attribute"),
        pytest.param(
            "no_such_formatter_module:Formatter",
            "formatter_unavailable",
            5,
            "ModuleNotFoundError",
            id="no-module",
        ),
        pytest.param(
            "lab:NoSuchAttribute", "formatter_unavailable", 5, "AttributeError", id="no-attribute-in-module"
        ),
    ],
)
def test_a_bad_formatter_spec_is_refused_with_its_type_and_nothing_more(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    spec: str,
    code: str,
    exit_code: int,
    detail: str | None,
) -> None:
    kit = _formatted_kit(tmp_path)
    run = invoke(capsys, ["validate", "manifest", str(kit / "manifest.json"), "--formatter", spec])
    (error,) = run.envelope["errors"]
    assert (run.code, error["code"]) == (exit_code, code)
    if detail is not None:
        assert error["message"] == f"the formatter could not be loaded ({detail})"


def test_a_formatter_module_outside_sys_path_is_not_imported_by_a_path_change(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "outside_formatter.py").write_text("class Formatter:\n    pass\n", encoding="utf-8")
    kit = _formatted_kit(tmp_path)
    before = list(sys.path)
    run = invoke(
        capsys,
        ["validate", "manifest", str(kit / "manifest.json"), "--formatter", "outside_formatter:Formatter"],
    )
    assert run.envelope["errors"][0]["code"] == "formatter_unavailable"
    assert sys.path == before


def test_the_formatter_on_another_kind_is_a_usage_error(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "contract.json"
    path.write_text(json.dumps(frozen_contract()), encoding="utf-8")
    run = invoke(capsys, ["validate", "contract", str(path), "--formatter", "lab:Formatter"])
    assert (run.code, [error["code"] for error in run.envelope["errors"]]) == (2, ["usage_invalid"])


# check: a fresh scaffold, a promoted lab, the damage each code names, and what is left alone.


@pytest.fixture(scope="module")
def promoted(tmp_path_factory: pytest.TempPathFactory) -> Lab:
    """A toy lab with one promoted edition, built once. Tests copy it before they damage anything."""
    lab = make_lab(tmp_path_factory.mktemp("promoted"))
    assert verb(lab, "freeze", *FREEZE).code == 0
    publish(lab)
    return lab


def _copy(lab: Lab, base: Path) -> Lab:
    shutil.copytree(lab.repo, base / "repo")
    shutil.copytree(lab.data, base / "data")
    return lab._replace(repo=base / "repo", data=base / "data")


def _check(capsys: pytest.CaptureFixture[str], lab: Lab) -> Run:
    return invoke(capsys, ["check", "--repo", str(lab.repo), "--data-dir", str(lab.data)])


def _checks(run: Run) -> dict[str, str]:
    return {check["name"]: check["status"] for check in run.envelope["data"]["checks"]}


def test_a_fresh_scaffold_passes_and_its_ledger_is_chain_only(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _scaffold(tmp_path)
    run = invoke(capsys, ["check", "--repo", str(repo), "--data-dir", str(_data(tmp_path))])
    assert (run.code, run.envelope["status"], run.envelope["errors"]) == (0, "ok", [])
    assert set(_checks(run).values()) == {"ok"}
    details = {check["name"]: check["detail"] for check in run.envelope["data"]["checks"]}
    assert details[f"investigations/{PLAIN}/ledger.jsonl"] == (
        "chain verifies; chain only, this data dir holds no state for it"
    )


def test_two_investigations_in_one_repo_both_pass(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    repo = _scaffold(tmp_path)
    init_investigation("widget-audit", repo)
    run = invoke(capsys, ["check", "--repo", str(repo), "--data-dir", str(_data(tmp_path))])
    assert run.code == 0
    ledgers = [name for name in _checks(run) if name.endswith("ledger.jsonl")]
    assert ledgers == ["investigations/widget-audit/ledger.jsonl", "investigations/widgets/ledger.jsonl"]


@pytest.mark.parametrize(
    "line",
    ["import reader", "from widgets.reader import rows", "from widgets import reader", "  import widgets"],
)
def test_a_second_reader_that_imports_the_lab_is_a_warning_only(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], line: str
) -> None:
    repo = _scaffold(tmp_path)
    program = repo / "contracts" / PLAIN / "second_reader.py"
    program.write_text(program.read_text(encoding="utf-8") + line + "\n", encoding="utf-8")
    run = invoke(capsys, ["check", "--repo", str(repo), "--data-dir", str(_data(tmp_path))])
    assert (run.code, run.envelope["errors"]) == (0, [])
    warned = [check for check in run.envelope["data"]["checks"] if check["status"] == "warn"]
    assert [check["name"].rsplit(": ", 1)[1] for check in warned] == [f"{PLAIN}/second_reader.py"]
    assert warned[0]["detail"].startswith("second_reader_imports_lab:")


def test_a_promoted_lab_passes_with_its_saved_heads_compared(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], promoted: Lab
) -> None:
    lab = _copy(promoted, tmp_path)
    before = snapshot(tmp_path)
    run = _check(capsys, lab)
    assert (run.code, run.envelope["errors"]) == (0, [])
    assert snapshot(tmp_path) == before
    details = {check["name"]: check["detail"] for check in run.envelope["data"]["checks"]}
    assert details[f"investigations/{SLUG}/ledger.jsonl"] == "chain verifies; saved heads compared"
    assert any(name.startswith("publication/") for name in _checks(run))


def _tamper_ledger(repo: Path, data: Path) -> None:
    path = repo / f"investigations/{SLUG}/ledger.jsonl"
    path.write_text(
        path.read_text(encoding="utf-8").replace('"status":"ok"', '"status":"xx"', 1), encoding="utf-8"
    )


def _drop_last_event(repo: Path, data: Path) -> None:
    path = repo / f"investigations/{SLUG}/ledger.jsonl"
    path.write_text("\n".join(path.read_text(encoding="utf-8").splitlines()[:-1]) + "\n", encoding="utf-8")


def _tear_ledger(repo: Path, data: Path) -> None:
    path = repo / f"investigations/{SLUG}/ledger.jsonl"
    path.write_bytes(path.read_bytes()[:-5])


def _edit_contract(repo: Path, change: Callable[[dict[str, Any]], None], *, restamp: bool) -> None:
    path = repo / f"contracts/{SLUG}-contract-v1.json"
    contract = json.loads(path.read_text(encoding="utf-8"))
    change(contract)
    if restamp:
        contract.pop("content_sha256")
        contract["content_sha256"] = contract_content_sha256(contract)
    path.write_text(json.dumps(contract), encoding="utf-8")


def _state_file(data: Path) -> Path:
    return sorted((data / "state").glob("*.json"))[0]


def _manifest_file(repo: Path) -> Path:
    return sorted(path for path in (repo / "publication").glob("*.json") if "retired" not in path.name)[0]


def _other_investigation_state(repo: Path, data: Path) -> None:
    state = json.loads(_state_file(data).read_text(encoding="utf-8"))
    (data / "state" / "other.json").write_text(
        json.dumps({**state, "investigation": "other-investigation"}), encoding="utf-8"
    )


def _contract_not_json(repo: Path, data: Path) -> None:
    (repo / f"contracts/{SLUG}-contract-v1.json").write_text("{", encoding="utf-8")


def _contract_schema(repo: Path, data: Path) -> None:
    (repo / f"contracts/{SLUG}-contract-v1.json").write_text(
        json.dumps({"schema": "bettong.contract/1"}), encoding="utf-8"
    )


def _contract_edited_after_freeze(repo: Path, data: Path) -> None:
    _edit_contract(repo, lambda contract: contract.update(question="changed after the freeze"), restamp=False)


def _registry_not_json(repo: Path, data: Path) -> None:
    (repo / "contracts/data-sources.json").write_text("{", encoding="utf-8")


def _host_not_registered(repo: Path, data: Path) -> None:
    _edit_contract(
        repo, lambda contract: contract["policy"].update(allowed_hosts=["unregistered.example"]), restamp=True
    )


def _parent_step_in_source(repo: Path, data: Path) -> None:
    (repo / "src").mkdir()
    (repo / "src/paths.py").write_text("PATH = '../data'\n", encoding="utf-8")


def _manifest_tampered(repo: Path, data: Path) -> None:
    path = _manifest_file(repo)
    path.write_text(
        json.dumps({**json.loads(path.read_text(encoding="utf-8")), "result": "tampered"}), encoding="utf-8"
    )


def _state_not_json(repo: Path, data: Path) -> None:
    _state_file(data).write_text("{", encoding="utf-8")


def _no_investigations(repo: Path, data: Path) -> None:
    shutil.rmtree(repo / "investigations")


def _no_manifest(repo: Path, data: Path) -> None:
    _manifest_file(repo).unlink()


def _no_evidence_csv(repo: Path, data: Path) -> None:
    next((repo / "publication").glob("*evidence.csv")).unlink()


def _no_data_dir(repo: Path, data: Path) -> None:
    shutil.rmtree(data)


# Each damage with the exit code and the exact set of codes it must give. A contract that cannot be read, or that
# no longer matches its pin, also leaves its frozen hash and its edition with no contract file, so those codes come too.
DAMAGE = [
    pytest.param(
        _contract_not_json,
        2,
        {"invalid_json", "frozen_contract_missing", "edition_contract_missing"},
        id="contract-not-json",
    ),
    pytest.param(
        _contract_schema,
        2,
        {"schema_invalid", "frozen_contract_missing", "edition_contract_missing"},
        id="contract-schema",
    ),
    pytest.param(
        _contract_edited_after_freeze,
        2,
        {"contract_drift", "frozen_contract_missing", "edition_contract_missing"},
        id="contract-edited-after-freeze",
    ),
    pytest.param(_registry_not_json, 2, {"invalid_json"}, id="registry-not-json"),
    # The restamped contract has a new hash, so the pin of version 1 no longer matches its ledger.
    pytest.param(
        _host_not_registered,
        2,
        {
            "contract_pin_mismatch",
            "frozen_contract_missing",
            "host_not_registered",
            "edition_contract_missing",
        },
        id="host-not-registered",
    ),
    pytest.param(_parent_step_in_source, 2, {"relative_data_path"}, id="relative-data-path"),
    # A publication file whose ledger cannot be read is not in any readable ledger (edition_not_in_ledger).
    pytest.param(_tamper_ledger, 2, {"ledger_tampered", "edition_not_in_ledger"}, id="ledger-tampered"),
    # The dropped event is the promotion: the saved head no longer verifies, and the edition is not promoted any more.
    pytest.param(
        _drop_last_event, 2, {"ledger_tampered", "edition_not_in_ledger"}, id="saved-head-not-in-ledger"
    ),
    # Validation (2) comes before precondition (5), so the torn ledger's exit code is 2.
    pytest.param(_tear_ledger, 2, {"ledger_torn", "edition_not_in_ledger"}, id="ledger-torn"),
    pytest.param(_state_not_json, 2, {"invalid_json"}, id="state-not-json"),
    # Without its ledger, version 1 is not frozen in any ledger the repo holds.
    pytest.param(
        _no_investigations,
        2,
        {"ledger_missing", "contract_not_frozen", "edition_not_in_ledger"},
        id="ledger-missing-for-state",
    ),
    pytest.param(_no_manifest, 5, {"edition_unpublished"}, id="edition-not-in-publication"),
    pytest.param(
        _manifest_tampered,
        2,
        {"claim_digest_mismatch", "edition_not_in_ledger", "edition_unpublished"},
        id="manifest-tampered",
    ),
    pytest.param(_no_evidence_csv, 5, {"file_missing"}, id="publication-file-missing"),
    pytest.param(_no_data_dir, 5, {"data_root_missing"}, id="data-dir-missing"),
    pytest.param(
        _other_investigation_state, 2, {"data_root_shared", "ledger_missing"}, id="data-root-shared"
    ),
]


@pytest.mark.parametrize(("damage", "code", "codes"), DAMAGE)
def test_each_kind_of_damage_gives_its_code_and_writes_nothing(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    promoted: Lab,
    damage: Callable[[Path, Path], Any],
    code: int,
    codes: set[str],
) -> None:
    lab = _copy(promoted, tmp_path)
    damage(lab.repo, lab.data)
    before = snapshot(tmp_path)
    run = _check(capsys, lab)
    assert run.code == code
    assert {error["code"] for error in run.envelope["errors"]} == codes
    assert snapshot(tmp_path) == before
    assert "fail" in _checks(run).values()


def test_several_problems_are_reported_together_with_the_first_exit_code(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], promoted: Lab
) -> None:
    lab = _copy(promoted, tmp_path)
    (lab.repo / f"contracts/{SLUG}-contract-v1.json").write_text("{", encoding="utf-8")
    (lab.repo / "src").mkdir()
    (lab.repo / "src/paths.py").write_text("PATH = '../data'\n", encoding="utf-8")
    shutil.rmtree(lab.data)
    run = _check(capsys, lab)
    assert run.code == 2  # priority: validation before precondition
    codes = {error["code"] for error in run.envelope["errors"]}
    assert codes == {
        "invalid_json",
        "relative_data_path",
        "data_root_missing",
        "frozen_contract_missing",
        "edition_contract_missing",
    }
    assert sum(status == "fail" for status in _checks(run).values()) >= 3


def test_a_relative_data_dir_is_refused(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], promoted: Lab
) -> None:
    run = invoke(capsys, ["check", "--repo", str(promoted.repo), "--data-dir", "data"])
    assert (run.code, [error["code"] for error in run.envelope["errors"]]) == (5, ["data_root_not_absolute"])


def test_a_promotion_repeated_is_accepted_by_check(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], promoted: Lab
) -> None:
    lab = _copy(promoted, tmp_path)
    assert verb(lab, "promote", *OPERATOR).code == 0
    events = Ledger(lab.repo / f"investigations/{SLUG}/ledger.jsonl").events()
    assert [e["status"] for e in events if e["phase"] == "promote_publication"] == ["ok", "ok"]
    run = _check(capsys, lab)
    assert (run.code, run.envelope["errors"]) == (0, [])


def test_hidden_and_tmp_leftovers_are_ignored(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], promoted: Lab
) -> None:
    lab = _copy(promoted, tmp_path)
    junk = "not json at all {"
    (lab.repo / "publication" / ".stray.json").write_text(junk, encoding="utf-8")
    (lab.repo / "publication" / f"{SLUG}-leftover.json.tmp").write_text(junk, encoding="utf-8")
    (lab.repo / "contracts" / ".draft.json").write_text(junk, encoding="utf-8")
    (lab.repo / "investigations" / ".scratch").mkdir()
    (lab.repo / "investigations" / ".scratch" / "ledger.jsonl").write_text(junk, encoding="utf-8")
    (lab.data / "state" / ".partial.json").write_text(junk, encoding="utf-8")
    # A *.tmp folder holding a source file that refers to its parent: only the source scan reaches it.
    (lab.repo / "src" / "scratch.tmp").mkdir(parents=True)
    (lab.repo / "src" / "scratch.tmp" / "paths.py").write_text("PATH = '../data'\n", encoding="utf-8")
    run = _check(capsys, lab)
    assert (run.code, run.envelope["errors"]) == (0, [])
    assert not [name for name in _checks(run) if "stray" in name or "draft" in name or "scratch" in name]


# replay: records and kits, every inconclusive cause, tampering, and the solver choice.


@pytest.mark.parametrize(("unit", "verdict"), [("widget-1", "SAT"), ("widget-2", "UNSAT")])
def test_a_record_that_derives_its_verdict_again_exits_zero(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], unit: str, verdict: str
) -> None:
    run = invoke(capsys, ["replay", _record_file(tmp_path, _evidence(unit))])
    assert run.code == 0
    assert (run.envelope["data"]["status"], run.envelope["data"]["verdict"]) == ("verified", verdict)


def _record_file(base: Path, record: dict[str, Any]) -> str:
    path = base / "record.json"
    path.write_text(json.dumps(record), encoding="utf-8")
    return str(path)


@pytest.mark.parametrize(
    ("setup", "solver", "phrase"),
    [
        pytest.param(
            lambda b: _record_file(b, _evidence("widget-3")), None, "decides no claim", id="undecided"
        ),
        pytest.param(lambda b: _record_file(b, _evidence("widget-1")), "none", "z3-solver", id="no-solver"),
        pytest.param(
            lambda b: _record_file(b, _evidence("widget-1")), Verdict.TIMEOUT, "ran out of time", id="timeout"
        ),
        pytest.param(
            lambda b: _record_file(b, _evidence("widget-1")),
            Verdict.UNKNOWN,
            "could not decide",
            id="unknown",
        ),
        pytest.param(
            lambda b: _record_file(b, _evidence("widget-1")),
            Verdict.ERROR,
            "second method failed",
            id="error",
        ),
        pytest.param(
            lambda b: _record_file(
                b,
                build_evidence(
                    contract=frozen_contract(),
                    claim={
                        **claim_result(*UNITS["widget-1"], unit_ref="widget-1"),
                        "derivation": {"kind": "lean-input", "payload": "(lean)"},
                    },
                    reported={"published.mean": "2"},
                    source={
                        "id": "w",
                        "url": "https://widgets.example/w",
                        "sha256": "a" * 64,
                        "ref": "row 1",
                    },
                    subject={"ref": "widget-1", "grain": {}},
                    rows=_rows("widget-1"),
                ),
            ),
            None,
            "lab's own replay command",
            id="lean-input-without-adapter",
        ),
    ],
)
def test_an_inconclusive_record_gives_exit_3_with_the_next_action_for_its_cause(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    setup: Callable[[Path], str],
    solver: str | Verdict | None,
    phrase: str,
) -> None:
    path = setup(tmp_path)
    argv = ["replay", path]
    if solver == "none":
        argv += ["--solver", "none"]
    elif isinstance(solver, Verdict):
        monkeypatch.setattr(cli, "run_solver", FakeSolver([solver]))
    run = invoke(capsys, argv)
    assert run.code == 3
    (error,) = run.envelope["errors"]
    assert error["code"] == "replay_inconclusive"
    assert phrase in error["next_action"]


def test_a_record_with_a_changed_verdict_is_refused_as_a_mismatch(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    changed = seal_record(
        {
            key: value
            for key, value in {**_evidence("widget-1"), "verdict": "UNSAT"}.items()
            if key != "digest"
        }
    )
    run = invoke(capsys, ["replay", _record_file(tmp_path, changed)])
    assert (run.code, [error["code"] for error in run.envelope["errors"]]) == (2, ["verdict_mismatch"])


def test_a_record_whose_digest_does_not_match_is_refused(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    run = invoke(capsys, ["replay", _record_file(tmp_path, {**_evidence("widget-1"), "verdict": "UNSAT"})])
    assert (run.code, [error["code"] for error in run.envelope["errors"]]) == (2, ["seal_mismatch"])


def test_a_kit_of_decisive_and_undecided_records_replays_fully(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    kit = _kit(tmp_path)
    run = invoke(capsys, ["replay", str(kit)])
    assert run.code == 0
    data = run.envelope["data"]
    assert (data["kind"], data["verified"], data["inconclusive"], data["fully_replayed"]) == (
        "kit",
        2,
        1,
        True,
    )


def test_replay_reports_the_claim_a_kit_is_bound_to(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    bound = _formatted_kit(tmp_path)
    manifest = json.loads((bound / "manifest.json").read_text(encoding="utf-8"))
    for kit, claim in (
        (bound, (manifest["claim_digest"], "candidate")),
        (_kit(tmp_path / "bare"), (None, None)),
    ):
        run = invoke(capsys, ["replay", str(kit)])
        assert run.code == 0
        assert (run.envelope["data"]["claim_digest"], run.envelope["data"]["status"]) == claim


def test_a_kit_without_a_solver_verifies_nothing(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    kit = _kit(tmp_path)
    run = invoke(capsys, ["replay", str(kit), "--solver", "none"])
    assert (run.code, run.envelope["data"]["verified"], run.envelope["data"]["fully_replayed"]) == (
        3,
        0,
        False,
    )
    assert "z3-solver" in run.envelope["errors"][0]["next_action"]


def test_a_kit_with_nothing_decisive_is_inconclusive(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    kit = _kit(tmp_path / "one", ("widget-3",))
    run = invoke(capsys, ["replay", str(kit)])
    assert (run.code, [error["code"] for error in run.envelope["errors"]]) == (3, ["replay_inconclusive"])
    assert "No record here is SAT or UNSAT" in run.envelope["errors"][0]["next_action"]
    assert run.envelope["data"]["fully_replayed"] is False


def test_a_kit_whose_decisive_record_is_undecided_names_the_undecided_cause(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    kit = _kit(tmp_path)
    monkeypatch.setattr(cli, "run_solver", FakeSolver([Verdict.UNKNOWN, Verdict.TIMEOUT]))
    run = invoke(capsys, ["replay", str(kit)])
    assert run.code == 3
    assert "could not decide" in run.envelope["errors"][0]["next_action"]
    assert run.envelope["data"]["verified"] == 0


def test_a_kit_file_changed_after_the_build_is_refused(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    kit = _kit(tmp_path)
    (kit / "contract.json").write_bytes((kit / "contract.json").read_bytes() + b" ")
    run = invoke(capsys, ["replay", str(kit)])
    assert (run.code, [error["code"] for error in run.envelope["errors"]]) == (2, ["kit_digest_mismatch"])


def test_replay_without_z3_is_a_missing_solver(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setitem(sys.modules, "z3", None)
    run = invoke(capsys, ["replay", _record_file(tmp_path, _evidence("widget-1"))])
    assert (run.code, [error["code"] for error in run.envelope["errors"]]) == (5, ["solver_missing"])


def test_a_kit_attested_by_a_session_that_made_its_evidence_is_refused(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    run = invoke(capsys, ["replay", str(_attested_kit(tmp_path))])
    assert (run.code, [error["code"] for error in run.envelope["errors"]]) == (4, ["same_session"])


# check: the contract, edition and host rules beyond the damage table. Each expected code was read from the check's
# own output for that damage, and each is the code the rule names.


def _codes(run: Run) -> set[str]:
    return {error["code"] for error in run.envelope["errors"]}


def test_an_edited_and_restamped_frozen_contract_is_a_pin_mismatch(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], promoted: Lab
) -> None:
    lab = _copy(promoted, tmp_path)
    _edit_contract(lab.repo, lambda contract: contract.update(question="restamped question"), restamp=True)
    run = _check(capsys, lab)
    assert (run.code, _codes(run)) == (
        5,
        {"contract_pin_mismatch", "frozen_contract_missing", "edition_contract_missing"},
    )


def test_a_frozen_version_made_exploratory_again_is_refused(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], promoted: Lab
) -> None:
    lab = _copy(promoted, tmp_path)
    _edit_contract(lab.repo, lambda contract: contract.update(mode="exploratory"), restamp=True)
    run = _check(capsys, lab)
    assert (run.code, _codes(run)) == (
        5,
        {"contract_version_frozen", "frozen_contract_missing", "edition_contract_missing"},
    )


def test_a_frozen_contract_file_that_is_deleted_is_missing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], promoted: Lab
) -> None:
    lab = _copy(promoted, tmp_path)
    (lab.repo / f"contracts/{SLUG}-contract-v1.json").unlink()
    run = _check(capsys, lab)
    assert (run.code, _codes(run)) == (5, {"frozen_contract_missing", "edition_contract_missing"})


def _untouched(lab: Lab) -> None:
    return None


def _draft_v2(lab: Lab) -> None:
    """An exploratory version 2 beside the frozen version 1: a draft, which no ledger pins."""
    contract = json.loads((lab.repo / f"contracts/{SLUG}-contract-v1.json").read_text(encoding="utf-8"))
    contract.update(version=2, mode="exploratory")
    contract.pop("content_sha256")
    contract["content_sha256"] = contract_content_sha256(contract)
    (lab.repo / f"contracts/{SLUG}-contract-v2.json").write_text(json.dumps(contract), encoding="utf-8")


def _correction_open(lab: Lab) -> None:
    assert verb(lab, "correct", *OPERATOR, "--reason", "synthetic reason").code == 0


def _second_edition(lab: Lab) -> None:
    _correction_open(lab)
    publish(lab, session="session-verifier-2")


def _second_investigation(lab: Lab) -> None:
    init_investigation(HYPHEN, lab.repo)


@pytest.mark.parametrize(
    "setup",
    [
        pytest.param(_untouched, id="promoted-lab"),
        pytest.param(_draft_v2, id="draft-v2-beside-frozen-v1"),
        pytest.param(_correction_open, id="correction-in-progress"),
        pytest.param(_second_edition, id="second-edition-published"),
        pytest.param(_second_investigation, id="second-investigation-without-state"),
    ],
)
def test_a_healthy_repo_passes_with_a_draft_a_correction_or_a_second_investigation(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], promoted: Lab, setup: Callable[[Lab], None]
) -> None:
    lab = _copy(promoted, tmp_path)
    setup(lab)
    run = _check(capsys, lab)
    assert (run.code, run.envelope["errors"]) == (0, [])


def _hand_made(lab: Lab, status: str) -> None:
    """A manifest that no ledger promoted: its own result, a valid digest, and the promoted edition's sources."""
    promoted_manifest = json.loads(_manifest_file(lab.repo).read_text(encoding="utf-8"))
    contract = json.loads((lab.repo / f"contracts/{SLUG}-contract-v1.json").read_text(encoding="utf-8"))
    fields = {key: promoted_manifest[key] for key in ("limitation", "figure_alt", "example")}
    fields["result"] = "1 of 3 published means disagree (hand made)"
    records = [_evidence(unit, contract) for unit in UNITS]
    document = build_manifest(
        contract=contract,
        status=status,
        fields=fields,
        sources=promoted_manifest["sources"],
        files={},
        audit=_audit(contract, records),
        attestation=promoted_manifest["attestation"] if status == "promoted" else None,
    )
    name = f"{SLUG}-{document['claim_digest'][:16]}.json"
    (lab.repo / "publication" / name).write_bytes(canonical_json_bytes(document))


@pytest.mark.parametrize("status", ["promoted", "candidate"])
def test_a_manifest_that_no_ledger_promoted_is_not_an_edition(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], promoted: Lab, status: str
) -> None:
    lab = _copy(promoted, tmp_path)
    _hand_made(lab, status)
    run = _check(capsys, lab)
    assert (run.code, _codes(run)) == (2, {"edition_not_in_ledger"})
    (error,) = _edition_errors(run)
    assert error["next_action"].startswith("If promote wrote this file")  # the ledger is readable here


@pytest.mark.parametrize("status", ["candidate", "retired"])
def test_a_copy_of_the_current_edition_with_another_status_is_refused(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], promoted: Lab, status: str
) -> None:
    """publication/ holds only promoted editions and the retired notices of superseded ones."""
    lab = _copy(promoted, tmp_path)
    document = json.loads(_manifest_file(lab.repo).read_text(encoding="utf-8"))
    document["status"] = status
    (lab.repo / "publication" / "widgets-copy.json").write_text(json.dumps(document), encoding="utf-8")
    run = _check(capsys, lab)
    assert (run.code, _codes(run)) == (2, {"edition_not_in_ledger"})


def _edition_errors(run: Run) -> list[dict[str, Any]]:
    return [error for error in run.envelope["errors"] if error["code"] == "edition_not_in_ledger"]


@pytest.mark.parametrize(
    "damage",
    [
        pytest.param(_tamper_ledger, id="ledger-tampered"),
        pytest.param(_tear_ledger, id="ledger-torn"),
        pytest.param(_no_investigations, id="ledger-missing"),
    ],
)
def test_a_publication_file_whose_ledger_cannot_be_read_says_to_restore_the_ledger(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], promoted: Lab, damage: Callable[[Path, Path], None]
) -> None:
    lab = _copy(promoted, tmp_path)
    damage(lab.repo, lab.data)
    (error,) = _edition_errors(_check(capsys, lab))
    assert "Restore the ledger of this file's investigation" in error["next_action"]


def test_a_publication_file_of_another_investigation_whose_ledger_is_lost_says_to_restore_that_ledger(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], promoted: Lab
) -> None:
    """Checked with investigation a's data dir: b's edition is in publication/, and b's ledger is not in the repo."""
    lab = _copy(promoted, tmp_path)
    document = json.loads(_manifest_file(lab.repo).read_text(encoding="utf-8"))
    document["investigation"] = HYPHEN
    (lab.repo / "publication" / f"{HYPHEN}-copy.json").write_text(json.dumps(document), encoding="utf-8")
    run = _check(capsys, lab)
    assert run.code == 2
    (error,) = _edition_errors(run)
    assert "Restore the ledger of this file's investigation" in error["next_action"]


def test_a_superseded_edition_without_its_retired_notice_is_unpublished(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], promoted: Lab
) -> None:
    lab = _copy(promoted, tmp_path)
    _second_edition(lab)
    next((lab.repo / "publication").glob("*-retired.json")).unlink()
    run = _check(capsys, lab)
    assert (run.code, _codes(run)) == (5, {"edition_unpublished"})


def _failing(run: Run) -> set[str]:
    return {name for name, status in _checks(run).items() if status == "fail"}


def _rewrite(path: Path, change: Callable[[Any], Any]) -> None:
    path.write_text(json.dumps(change(json.loads(path.read_text(encoding="utf-8")))), encoding="utf-8")


def _superseded_pair(lab: Lab) -> tuple[Path, Path, Path]:
    """After a second edition: the retired notice, the superseded edition's manifest, the current edition's manifest."""
    publication = lab.repo / "publication"
    notice = next(publication.glob("*-retired.json"))
    superseded = publication / notice.name.replace("-retired", "")
    current = next(p for p in publication.glob("*.json") if "retired" not in p.name and p != superseded)
    return notice, superseded, current


def current_json(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


# Each case damages the notice of the superseded edition, then gives the outcome of check.
NOTICE_CASES = [
    pytest.param(
        lambda notice, superseded, current: notice.unlink(), (5, {"edition_unpublished"}), id="missing"
    ),
    pytest.param(
        lambda notice, superseded, current: notice.write_bytes(superseded.read_bytes()),
        (5, {"edition_unpublished"}),
        id="holds-the-edition-as-promoted",
    ),
    pytest.param(
        lambda notice, superseded, current: _rewrite(notice, lambda d: {**d, "status": "candidate"}),
        (5, {"edition_unpublished"}),
        id="holds-the-edition-as-candidate",
    ),
    pytest.param(
        lambda notice, superseded, current: _rewrite(
            notice, lambda d: {**current_json(current), "status": "retired"}
        ),
        (5, {"edition_unpublished"}),
        id="holds-the-other-edition-retired",
    ),
    pytest.param(lambda notice, superseded, current: None, (0, set()), id="right"),
]


@pytest.mark.parametrize(("damage", "outcome"), NOTICE_CASES)
def test_the_retired_notice_holds_its_superseded_edition_with_status_retired(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    promoted: Lab,
    damage: Callable[..., Any],
    outcome: Any,
) -> None:
    lab = _copy(promoted, tmp_path)
    _second_edition(lab)
    notice, superseded, current = _superseded_pair(lab)
    damage(notice, superseded, current)
    run = _check(capsys, lab)
    assert (run.code, _codes(run)) == outcome
    assert _failing(run) == ({f"publication/{notice.name}"} if outcome[0] else set())


STRAYS = [
    pytest.param("extra.csv", lambda folder: (folder / "extra.csv").write_text("a,b\n"), id="unnamed-csv"),
    pytest.param("old", lambda folder: (folder / "old").mkdir(), id="subfolder"),
    pytest.param("notes.txt", lambda folder: (folder / "notes.txt").write_text("notes"), id="text-file"),
    pytest.param(
        "widgets-ffff0000ffff0000-figure.svg",
        lambda folder: (folder / "widgets-ffff0000ffff0000-figure.svg").write_text("<svg/>"),
        id="figure-of-no-edition",
    ),
]


@pytest.mark.parametrize(("name", "make"), STRAYS)
def test_a_stray_in_publication_is_reported_by_name(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], promoted: Lab, name: str, make: Callable[[Path], Any]
) -> None:
    lab = _copy(promoted, tmp_path)
    make(lab.repo / "publication")
    run = _check(capsys, lab)
    assert (run.code, _codes(run)) == (2, {"edition_not_in_ledger"})
    assert _failing(run) == {f"publication/{name}"}


def test_a_readme_in_publication_is_not_a_stray(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], promoted: Lab
) -> None:
    lab = _copy(promoted, tmp_path)
    (lab.repo / "publication" / "README.md").write_text("Notes.\n", encoding="utf-8")
    run = _check(capsys, lab)
    assert (run.code, run.envelope["errors"]) == (0, [])


def _stray(repo: Path, name: str, text: str) -> str:
    (repo / "publication" / name).write_text(text, encoding="utf-8")
    return name


def _edited_edition(change: Callable[[Any], Any]) -> Callable[[Path], str]:
    def damage(repo: Path) -> str:
        path = _manifest_file(repo)
        _rewrite(path, change)
        return path.name

    return damage


SHAPE_CODES = {"edition_not_in_ledger", "edition_unpublished", "schema_invalid"}
# Each case damages one publication file. Its problem is that file's alone, and the other checks are still listed.
MALFORMED = [
    pytest.param(
        lambda repo: _stray(repo, "list.json", "[]"), 2, {"edition_not_in_ledger"}, id="stray-not-an-object"
    ),
    pytest.param(
        lambda repo: _stray(repo, "text.json", '"\\ud800"'),
        2,
        {"edition_not_in_ledger"},
        id="stray-lone-surrogate",
    ),
    pytest.param(
        _edited_edition(lambda document: []),
        5,
        {"edition_contract_missing", "edition_unpublished"},
        id="edition-not-an-object",
    ),
    pytest.param(_edited_edition(lambda d: {**d, "files": []}), 2, SHAPE_CODES, id="files-not-a-mapping"),
    pytest.param(
        _edited_edition(lambda d: {**d, "investigation": 5}), 2, SHAPE_CODES, id="investigation-not-a-string"
    ),
    pytest.param(
        _edited_edition(lambda d: {**d, "claim_digest": 5}), 2, SHAPE_CODES, id="claim-digest-not-a-string"
    ),
    pytest.param(
        _edited_edition(lambda d: {**d, "result": "\ud800"}),
        2,
        {"not_canonical"},
        id="lone-surrogate-in-text",
    ),
]


@pytest.mark.parametrize(("damage", "exit_code", "codes"), MALFORMED)
def test_a_malformed_publication_file_is_one_problem_and_every_other_check_still_runs(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    promoted: Lab,
    damage: Callable[[Path], str],
    exit_code: int,
    codes: set[str],
) -> None:
    lab = _copy(promoted, tmp_path)
    healthy = set(_checks(_check(capsys, lab)))
    name = damage(lab.repo)
    before = snapshot(tmp_path)
    run = _check(capsys, lab)
    assert (run.code, _codes(run)) == (exit_code, codes)
    assert _failing(run) == {f"publication/{name}"}
    assert set(_checks(run)) == healthy | {f"publication/{name}"}
    assert snapshot(tmp_path) == before


@pytest.mark.parametrize("as_folder", [False, True], ids=["file", "subfolder"])
def test_a_file_or_folder_named_like_a_retired_notice_sidecar_is_a_stray(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], promoted: Lab, as_folder: bool
) -> None:
    lab = _copy(promoted, tmp_path)
    _second_edition(lab)
    notice, _, _ = _superseded_pair(lab)
    stray = lab.repo / "publication" / notice.name.replace("-retired.json", "-retired-evidence.csv")
    if as_folder:
        stray.mkdir()
    else:
        stray.write_text("a,b\n", encoding="utf-8")
    run = _check(capsys, lab)
    assert (run.code, _codes(run)) == (2, {"edition_not_in_ledger"})
    assert _failing(run) == {f"publication/{stray.name}"}


@pytest.mark.parametrize(("damage", "outcome"), [case for case in NOTICE_CASES if case.values[1][0]])
def test_a_missing_or_wrong_notice_also_says_to_restore_it_from_version_control(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    promoted: Lab,
    damage: Callable[..., Any],
    outcome: Any,
) -> None:
    lab = _copy(promoted, tmp_path)
    _second_edition(lab)
    damage(*_superseded_pair(lab))
    run = _check(capsys, lab)
    assert _codes(run) == {"edition_unpublished"}
    (error,) = [error for error in run.envelope["errors"] if error["code"] == "edition_unpublished"]
    assert "restore the notice from version control" in error["next_action"]


def _check_in_a_process(lab: Lab) -> tuple[int, dict[str, Any]]:
    """Run check as its own process, so that a hang is a timeout failure and not a stuck test run."""
    done = subprocess.run(
        [sys.executable, "-m", "bettong.cli", "check", "--repo", str(lab.repo), "--data-dir", str(lab.data)],
        capture_output=True,
        text=True,
        env=_script_env(),
        timeout=30,
        check=False,
    )
    return done.returncode, json.loads(done.stdout)


def _pipe_as_stray(lab: Lab) -> Path:
    return lab.repo / "publication" / "x.json"


def _pipe_as_manifest(lab: Lab) -> Path:
    return _manifest_file(lab.repo)


def _pipe_as_notice(lab: Lab) -> Path:
    _second_edition(lab)
    return _superseded_pair(lab)[0]


def _pipe_as_named_file(lab: Lab) -> Path:
    return lab.repo / "publication" / (_manifest_file(lab.repo).name.removesuffix(".json") + "-evidence.csv")


needs_fifo = pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="needs named pipes")


@needs_fifo
@pytest.mark.parametrize(
    "where",
    [
        pytest.param(_pipe_as_stray, id="stray-json"),
        pytest.param(_pipe_as_manifest, id="promoted-manifest"),
        pytest.param(_pipe_as_notice, id="retired-notice"),
        pytest.param(_pipe_as_named_file, id="file-a-manifest-names"),
    ],
)
def test_a_named_pipe_in_publication_finishes_and_fails_only_its_own_file(
    tmp_path: Path, promoted: Lab, where: Callable[[Lab], Path]
) -> None:
    lab = _copy(promoted, tmp_path)
    pipe = where(lab)
    pipe.unlink(missing_ok=True)
    os.mkfifo(pipe)
    code, envelope = _check_in_a_process(lab)
    failing = {check["name"] for check in envelope["data"]["checks"] if check["status"] == "fail"}
    assert code != 0
    assert f"publication/{pipe.name}" in failing
    if where is _pipe_as_named_file:
        assert "file_unreadable" in {error["code"] for error in envelope["errors"]}


needs_access = pytest.mark.skipif(os.geteuid() == 0, reason="root reads a folder whatever its mode")


@needs_access
def test_an_unreadable_state_folder_is_a_failed_check_not_an_empty_one(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], promoted: Lab
) -> None:
    lab = _copy(promoted, tmp_path)
    (lab.data / "state").chmod(0)
    try:
        run = _check(capsys, lab)
    finally:
        (lab.data / "state").chmod(0o755)
    assert (run.code, _codes(run)) == (5, {"file_unreadable"})


@needs_access
def test_an_unreadable_publication_folder_fails_and_its_editions_are_then_unpublished(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], promoted: Lab
) -> None:
    """The promoted edition cannot be found in a folder that cannot be listed, so edition_unpublished follows the
    failed listing. Both are reported; the listing failure is the cause."""
    lab = _copy(promoted, tmp_path)
    (lab.repo / "publication").chmod(0)
    try:
        run = _check(capsys, lab)
    finally:
        (lab.repo / "publication").chmod(0o755)
    assert (run.code, _codes(run)) == (5, {"file_unreadable", "edition_unpublished"})


HOST_RULES = [
    pytest.param("data.widgets.example", ["*.widgets.example"], True, id="entry-under-endpoint-wildcard"),
    pytest.param("*.widgets.example", ["data.widgets.example"], True, id="wildcard-entry-covers-endpoint"),
    pytest.param("*.widgets.example", ["*.widgets.example"], True, id="same-wildcard"),
    pytest.param("DATA.Widgets.EXAMPLE", ["data.widgets.example"], True, id="case-insensitive"),
    pytest.param("widgets.example", ["*.widgets.example"], False, id="apex-not-under-endpoint-wildcard"),
    pytest.param("*.widgets.example", ["widgets.example"], False, id="wildcard-does-not-cover-apex"),
    pytest.param("unrelated.example", ["data.widgets.example"], False, id="unrelated-host"),
]


@pytest.mark.parametrize(("allowed", "endpoints", "covered"), HOST_RULES)
def test_an_allowed_host_is_covered_by_an_endpoint_either_way_round_and_without_case(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], allowed: str, endpoints: list[str], covered: bool
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    init_investigation(PLAIN, repo)
    contract_path = repo / f"contracts/{PLAIN}-contract-v1.json"
    contract = json.loads(contract_path.read_text(encoding="utf-8"))
    contract["policy"]["allowed_hosts"] = [allowed]
    contract.pop("content_sha256", None)  # a scaffolded contract is not stamped until it is written
    contract["content_sha256"] = contract_content_sha256(contract)
    contract_path.write_text(json.dumps(contract), encoding="utf-8")
    registry = data_sources()
    registry["sources"][0]["endpoint_hosts"] = endpoints
    (repo / "contracts/data-sources.json").write_text(json.dumps(registry), encoding="utf-8")
    run = invoke(capsys, ["check", "--repo", str(repo), "--data-dir", str(_data(tmp_path))])
    assert (run.code, _codes(run)) == ((0, set()) if covered else (2, {"host_not_registered"}))


# Empty values: an empty path never becomes the current folder.


def test_an_empty_data_dir_is_refused_and_is_not_the_current_folder(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], promoted: Lab
) -> None:
    run = invoke(capsys, ["doctor", "--data-dir", ""])
    assert (run.code, _codes(run)) == (2, {"usage_invalid"})
    run = invoke(capsys, ["check", "--repo", str(promoted.repo), "--data-dir", ""])
    assert (run.code, _codes(run)) == (2, {"usage_invalid"})


def test_an_empty_contract_path_is_refused_and_is_not_the_default(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    run = invoke(capsys, ["doctor", "--data-dir", str(_data(tmp_path)), "--contract", ""])
    assert (run.code, _codes(run)) == (2, {"usage_invalid"})


# Output at the file descriptor: an adapter's child process, and the restore of stdout after a command.


def test_a_child_process_of_an_adapter_cannot_write_into_the_document(
    capfd: pytest.CaptureFixture[str],
) -> None:
    def work() -> CommandResult:
        subprocess.run([sys.executable, "-c", "print('child says hello')"], check=True, timeout=60)
        return CommandResult({"done": True})

    assert run_command("probe", work, debug=False, pretty=False) == 0
    captured = capfd.readouterr()
    assert "child says hello" not in captured.out + captured.err
    assert json.loads(captured.out)["data"] == {"done": True}


@pytest.mark.parametrize(
    "work",
    [
        pytest.param(lambda: CommandResult({}), id="success"),
        pytest.param(_raising(RuntimeError("boom")), id="failure"),
    ],
)
def test_stdout_is_restored_after_the_command_ends(
    capfd: pytest.CaptureFixture[str], work: Callable[[], CommandResult]
) -> None:
    run_command("probe", work, debug=False, pretty=False)
    print("python level after")
    os.write(1, b"descriptor level after\n")
    assert capfd.readouterr().out.splitlines()[-2:] == ["python level after", "descriptor level after"]


def test_a_formatter_attribute_that_is_none_is_invalid(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(lab, "FORMATTER", None, raising=False)
    kit = _formatted_kit(tmp_path)
    run = invoke(capsys, ["validate", "manifest", str(kit / "manifest.json"), "--formatter", "lab:FORMATTER"])
    assert (run.code, _codes(run)) == (2, {"formatter_invalid"})
    assert run.envelope["errors"][0]["message"] == "the formatter attribute is None"


def test_python_dash_m_runs_the_command_line_and_prints_one_envelope() -> None:
    done = subprocess.run(
        [sys.executable, "-m", "bettong.cli", "capabilities"],
        capture_output=True,
        text=True,
        env=_script_env(),
        timeout=60,
        check=False,
    )
    assert done.returncode == 0
    assert done.stdout.count("\n") == 1
    assert json.loads(done.stdout)["command"] == "capabilities"


# stdout held by the work: a reference kept before the command, sys.__stdout__, or sys.stdout closed. Run in a real
# process with a pipe on stdout, so that the document is what a reader of the pipe gets.

STDOUT_SCRIPT = r"""
import os
import sys

from bettong.cli import CommandResult, run_command

MODE = sys.argv[1]
REAL = sys.stdout  # the object held before the command starts


def work():
    if MODE == "kept":
        REAL.write("kept reference\n")
        sys.__stdout__.write("dunder\n")
    else:
        sys.stdout.close()
    return CommandResult({"done": True})


code = run_command("probe", work, debug=False, pretty=False)
os.write(1, b"after the command\n")  # descriptor 1 must be back after the command
sys.exit(code)
"""


@pytest.mark.parametrize("mode", ["kept", "closed"])
def test_work_that_keeps_or_closes_stdout_still_gives_one_document_on_a_pipe(mode: str) -> None:
    done = subprocess.run(
        [sys.executable, "-c", STDOUT_SCRIPT, mode],
        capture_output=True,
        text=True,
        env=_script_env(),
        timeout=60,
        check=False,
    )
    assert done.returncode == 0, done.stderr
    lines = done.stdout.splitlines()
    documents = [json.loads(line) for line in lines if line.startswith("{")]
    assert [document["command"] for document in documents] == ["probe"]
    assert lines.count("after the command") == 1
    assert "kept reference" not in done.stdout and "dunder" not in done.stdout
    for line in done.stderr.splitlines():
        json.loads(line)  # stderr holds only the log line


def test_an_envelope_that_stdout_refuses_exits_5_and_logs_write_failed(tmp_path: Path) -> None:
    """The read end of stdout is closed before the command starts, so its one envelope cannot be written."""
    read, write = os.pipe()
    os.close(read)
    try:
        done = subprocess.run(
            [
                sys.executable,
                "-c",
                "import sys; from bettong.cli import main; sys.exit(main(['capabilities']))",
            ],
            stdout=write,
            stderr=subprocess.PIPE,
            text=True,
            env=_script_env(),
            timeout=60,
            check=False,
        )
    finally:
        os.close(write)
    assert done.returncode == 5
    (line,) = done.stderr.splitlines()  # no traceback: stderr holds only the log line
    log = json.loads(line)
    assert (log["event"], log["command"], log["exit_code"], log["codes"]) == (
        "command_finished",
        "capabilities",
        5,
        ["write_failed"],
    )


NO_STDOUT_SCRIPT = r"""
import os
import sys

from bettong.cli import CommandResult, lab_main, main, run_command

os.close(1)  # as a shell's >&- leaves it
sys.stdout = None
path, mode = sys.argv[1:]
taken = open(path, "w") if mode == "before" else None  # a lab's file, which gets the number 1


def work():
    file = taken or open(path, "w")
    file.write("the lab's line")
    file.flush()
    print("an adapter's print")
    return CommandResult({})


codes = [
    run_command("probe", work, debug=False, pretty=False),
    main(["capabilities"]),
    lab_main(["demo"], slug="lab", data_env="LAB_DATA_DIR", repo=".", adapters=None),
]
sys.exit(codes != [5, 5, 5])
"""


@pytest.mark.parametrize("mode", ["before", "during"])
def test_a_stdout_closed_at_start_ends_like_a_closed_pipe_and_no_lab_file_gets_the_envelope(
    tmp_path: Path, mode: str
) -> None:
    done = subprocess.run(
        [sys.executable, "-c", NO_STDOUT_SCRIPT, str(tmp_path / "lab.txt"), mode],
        capture_output=True,
        text=True,
        env=_script_env(),
        timeout=60,
        check=False,
    )
    assert (done.returncode, done.stdout) == (0, ""), done.stderr
    logs = [json.loads(line) for line in done.stderr.splitlines()]
    assert [(log["command"], log["exit_code"], log["codes"][-1]) for log in logs] == [
        (command, 5, "write_failed") for command in ("probe", "capabilities", "lab demo")
    ]
    assert (tmp_path / "lab.txt").read_text(encoding="utf-8") == "the lab's line"


def test_the_console_script_without_a_stdout_logs_one_line() -> None:
    command = [
        sys.executable,
        "-c",
        "import sys; from bettong.cli import main; sys.exit(main(['capabilities']))",
    ]
    done = subprocess.run(
        ["/bin/sh", "-c", 'exec "$@" >&-', "sh", *command],
        stderr=subprocess.PIPE,
        text=True,
        env=_script_env(),
        timeout=60,
        check=False,
    )
    (line,) = done.stderr.splitlines()
    assert (done.returncode, json.loads(line)["codes"]) == (5, ["write_failed"])


def test_a_stderr_closed_at_start_leaves_one_document_on_stdout() -> None:
    script = "import sys; from bettong.cli import main; sys.exit(main(['capabilities']))"
    done = subprocess.run(
        ["/bin/sh", "-c", 'exec "$@" 2>&-', "sh", sys.executable, "-c", script],
        stdout=subprocess.PIPE,
        text=True,
        env=_script_env(),
        timeout=60,
        check=False,
    )
    assert (done.returncode, json.loads(done.stdout)["command"]) == (0, "capabilities")


# init, validate and formatters: the data env name and the formatter's own refusals.


def test_the_bare_data_dir_name_is_refused_as_the_data_env(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    before = snapshot(tmp_path)
    run = invoke(capsys, ["init", PLAIN, "--into", str(repo), "--data-env", "DATA_DIR"])
    assert (run.code, _codes(run)) == (2, {"data_env_invalid"})
    assert snapshot(tmp_path) == before


class _Refusing:
    """A formatter whose every call raises the error it was given, as a lab's formatter may."""

    def __init__(self, error: BettongError) -> None:
        self.error = error

    def derive_fields(self, rows: Any) -> Any:
        raise self.error

    def regenerate_figure(self, path: Path, rows: Any) -> Any:
        raise self.error


@pytest.mark.parametrize(
    ("error", "exit_code"),
    [
        pytest.param(BlockedError("the lab is blocked", code="formatter_blocked"), 3, id="blocked"),
        pytest.param(PolicyDeniedError("the lab denies it", code="formatter_denied"), 4, id="denied"),
    ],
)
def test_a_formatter_that_refuses_exits_with_the_code_of_its_refusal(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    error: BettongError,
    exit_code: int,
) -> None:
    monkeypatch.setattr(lab, "FORMATTER", _Refusing(error), raising=False)
    kit = _formatted_kit(tmp_path)
    run = invoke(capsys, ["validate", "manifest", str(kit / "manifest.json"), "--formatter", "lab:FORMATTER"])
    assert (run.code, _codes(run)) == (exit_code, {error.code})
    declared = next(command for command in capability_manifest()["commands"] if command["name"] == "validate")
    assert run.code in declared["exit_codes"]


# The package surface and the import rule.


def test_v3_surface_and_all_v2_migration_paths() -> None:
    public = set(bettong.__all__)
    assert public == set(
        [
            "Actor",
            "Adapters",
            "BettongError",
            "BlockedError",
            "PolicyDeniedError",
            "PreconditionError",
            "Run",
            "RunStatus",
            "Store",
            "ValidationError",
            "__version__",
            "audit",
            "canonical",
            "capability_manifest",
            "cli",
            "contracts",
            "evidence",
            "exact",
            "fetch",
            "init_investigation",
            "leanbridge",
            "ledger",
            "pipeline",
            "policy",
            "publication",
            "regression",
            "replaykit",
            "solver",
            "testing",
        ]
    )
    assert len(public) == len(bettong.__all__) < 30
    moved = {
        "audit": ["build_audit", "check_coverage"],
        "canonical": ["canonical_json_bytes", "seal_record", "sha256_hex", "verify_seal"],
        "contracts": [
            "contract_content_sha256",
            "load_contract",
            "load_registry",
            "rules_digest",
            "validate_registry",
        ],
        "evidence": ["build_evidence", "replay_evidence"],
        "exact": ["parse_rational", "scale_to_integers"],
        "fetch": ["fetch_url", "ingest_bytes"],
        "leanbridge": ["LeanBridge", "check_agreement"],
        "ledger": ["Ledger", "RunState", "build_attestation", "verify_attestation"],
        "pipeline": [
            "acquire_sources",
            "attest_publication",
            "build_audit_report",
            "build_publication_candidate",
            "check_population",
            "compare_readers",
            "decode_population",
            "freeze_contract",
            "open_correction",
            "promote_publication",
            "qualify_investigation",
            "record_example",
            "register_sources",
            "replay_evidence_record",
            "replay_evidence_records",
            "validate_population",
        ],
        "policy": ["Policy", "GateResult", "can_promote"],
        "publication": ["build_manifest", "claim_digest_for", "validate_manifest"],
        "regression": ["RegressionCase", "check_golden", "qualify", "run_negative_controls"],
        "replaykit": ["build_replay_kit", "verify_replay_kit"],
        "solver": ["Verdict", "FakeSolver", "SolverResult", "run_solver"],
    }
    covered = set(public)
    for module, members in moved.items():
        assert module in public
        for member in members:
            assert hasattr(getattr(bettong, module), member)
            assert not hasattr(bettong, member)
            covered.add(member)
    assert set(V2_NAMES) <= covered
    assert all(hasattr(bettong, name) for name in bettong.__all__)


def _script_env() -> dict[str, str]:
    return {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "PYTHONPATH": str(ROOT / "src"),
        "PYTHONDONTWRITEBYTECODE": "1",
    }


def test_importing_bettong_does_not_import_z3() -> None:
    script = "import sys, bettong, bettong.cli; print('z3' in sys.modules)"
    done = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        env=_script_env(),
        timeout=60,
        check=False,
    )
    assert (done.returncode, done.stdout, done.stderr) == (0, "False\n", "")


# Subprocess cases: the installed console script, the generated lab CLI, and nothing else.


def _console_script() -> Path:
    script = Path(sys.executable).with_name("bettong")
    if not script.exists():
        pytest.skip("the bettong console script is not installed next to the interpreter")
    return script


def test_the_installed_console_script_prints_help_and_exits_zero() -> None:
    done = subprocess.run(
        [str(_console_script()), "--help"],
        capture_output=True,
        text=True,
        env=_script_env(),
        timeout=60,
        check=False,
    )
    assert done.returncode == 0
    assert done.stdout.startswith("usage: bettong")


def test_the_installed_console_script_runs_capabilities_as_one_envelope() -> None:
    done = subprocess.run(
        [str(_console_script()), "capabilities"],
        capture_output=True,
        text=True,
        env=_script_env(),
        timeout=60,
        check=False,
    )
    assert done.returncode == 0
    assert done.stdout.count("\n") == 1
    validate_instance("capability-manifest", json.loads(done.stdout)["data"])
    (log,) = done.stderr.splitlines()
    assert json.loads(log)["exit_code"] == 0


def test_the_generated_lab_cli_decides_its_synthetic_cases_with_no_lab_code(tmp_path: Path) -> None:
    repo = _scaffold(tmp_path)
    done = subprocess.run(
        [sys.executable, "-m", f"{PLAIN}.cli", "demo"],
        cwd=repo,
        capture_output=True,
        text=True,
        env={**_script_env(), "PYTHONPATH": os.pathsep.join([str(repo / "src"), str(ROOT / "src")])},
        timeout=60,
        check=False,
    )
    assert done.returncode == 0, done.stdout + done.stderr
    env = json.loads(done.stdout)
    assert (env["command"], env["errors"]) == (f"{PLAIN} demo", [])
    assert env["data"]["verdicts"] == {"feasible": "SAT", "infeasible": "UNSAT", "empty": "UNAVAILABLE"}


def test_a_kit_folder_with_a_record_file_the_audit_does_not_list_is_refused(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    kit = _formatted_kit(tmp_path)
    (kit / "evidence" / f"{'0' * 64}.jsonl").write_bytes(b"{}\n")
    run = invoke(capsys, ["validate", "manifest", str(kit / "manifest.json"), "--formatter", "lab:Formatter"])
    assert (run.code, [error["code"] for error in run.envelope["errors"]]) == (2, ["kit_unlisted_file"])


def test_usage_choice_keeps_flag_but_hides_supplied_value(capsys: pytest.CaptureFixture[str]) -> None:
    secret = "private-marker-value"
    result = invoke(capsys, ["replay", "record.json", "--solver", secret])
    assert result.code == 2
    assert "--solver" in result.envelope["errors"][0]["message"]
    assert secret not in result.out + result.err


def test_restricted_validation_redacts_diagnostics_but_retains_safe_result(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "registry.json"
    secret = "private-marker-value"
    path.write_text(json.dumps({"restricted": True, "detail": secret}), encoding="utf-8")
    result = invoke(capsys, ["validate", "registry", str(path), "--debug"])
    assert result.code != 0
    assert secret not in result.out + result.err
    assert result.envelope["errors"][0]["message"] == "The command failed."


def test_private_marker_suppresses_replay_failure_and_debug(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    secret = "private-marker-value"
    (tmp_path / "PRIVATE").write_text(secret, encoding="utf-8")

    def fail(*args: Any, **kwargs: Any) -> Any:
        raise ValidationError(secret, code="schema_invalid", next_action=secret)

    monkeypatch.setattr(cli, "verify_replay_kit", fail)
    result = invoke(capsys, ["replay", str(tmp_path), "--debug"])
    assert result.code == 2
    assert secret not in result.out + result.err
    assert result.envelope["errors"][0]["message"] == "The command failed."


def test_real_registry_and_audit_schema_names_are_classified_as_private(tmp_path: Path) -> None:
    registry = tmp_path / "data-sources.json"
    registry.write_text(json.dumps({"schema": "bettong.data-sources/1", "sources": [{"restricted": True}]}))
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps({"schema": "bettong.manifest/1"}))
    (tmp_path / "audit.json").write_text(json.dumps({"schema": "bettong.audit-report/3", "restricted": True}))
    parser = cli._parser(COMMANDS, prog="bettong", shared=cli._SHARED)
    assert cli._generic_sensitive(parser.parse_args(["validate", "registry", str(registry)]))
    assert cli._generic_sensitive(parser.parse_args(["validate", "manifest", str(manifest)]))


def test_private_check_envelope_only_exposes_safe_check_fields(capsys: pytest.CaptureFixture[str]) -> None:
    secret = "private-marker-value"
    result = CommandResult(
        {"checks": [{"name": secret, "status": "fail", "detail": secret}], "words": secret}
    )
    code = run_command("check", lambda: result, debug=True, pretty=False, sensitive=True)
    output = capsys.readouterr()
    assert code == 0
    assert secret not in output.out + output.err
    assert json.loads(output.out)["data"]["checks"] == [
        {"name": "check-0", "status": "fail", "detail": "redacted"}
    ]


@pytest.mark.parametrize(
    ("argv", "expected"),
    [
        (["inspect"], ("inspect", None, None, False, False, None, None)),
        (["plan"], ("plan", None, None, False, False, None, None)),
        (
            ["investigate", "--plan", "p", "--checkpoint-only"],
            ("investigate", "p", None, False, True, None, None),
        ),
        (
            ["investigate", "--plan", "p", "--resume", "c", "--details"],
            ("investigate", "p", None, True, False, "c", None),
        ),
        (["investigate", "--plan", "p", "--retry", "r"], ("investigate", "p", None, False, False, None, "r")),
        (
            ["verify", "--plan", "p", "--evidence", "e", "--details"],
            ("verify", "p", "e", True, False, None, None),
        ),
    ],
)
def test_reconciliation_dispatch(
    argv: list[str],
    expected: tuple[Any, ...],
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from bettong import reconcile

    calls: list[tuple[Any, ...]] = []

    def run(command: str, **kwargs: Any) -> dict[str, Any]:
        calls.append(
            (
                command,
                *(
                    kwargs[key]
                    for key in ("plan", "evidence", "details", "checkpoint_only", "resume", "retry")
                ),
            )
        )
        return {"result": "visible"}

    monkeypatch.setattr(reconcile, "run", run)
    result = invoke(capsys, argv)
    assert result.code == 0
    assert result.envelope["data"] == {"result": "visible"}
    assert calls == [expected]


@pytest.mark.parametrize(
    "argv",
    [
        ["investigate"],
        ["verify", "--plan", "p"],
        ["investigate", "--plan", "p", "--resume", "c", "--retry", "r"],
        ["investigate", "--plan", "p", "--checkpoint-only", "--resume", "c"],
    ],
)
def test_reconciliation_invalid_arguments(argv: list[str], capsys: pytest.CaptureFixture[str]) -> None:
    result = invoke(capsys, argv)
    assert (result.code, _codes(result)) == (2, {"usage_invalid"})


def test_reconciliation_failures_hide_private_diagnostics(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from bettong import reconcile

    def fail(*args: Any, **kwargs: Any) -> Any:
        raise ValidationError(
            "private-marker-value", code="schema_invalid", next_action="private-marker-value"
        )

    monkeypatch.setattr(reconcile, "run", fail)
    result = invoke(capsys, ["inspect", "--debug"])
    assert (result.code, _codes(result)) == (2, {"schema_invalid"})
    assert "private-marker-value" not in result.out + result.err


def test_reconciliation_capabilities(capsys: pytest.CaptureFixture[str]) -> None:
    result = invoke(capsys, ["capabilities", "--task", "reconciliation"])
    assert result.code == 0
    data = result.envelope["data"]
    validate_instance("capability-manifest", data)
    assert [entry["name"] for entry in data["commands"]] == [
        "prepare",
        "run",
        "lookup",
        "inspect",
        "plan",
        "investigate",
        "verify",
        "compare",
    ]
    assert isinstance(data["z3_available"], bool)
    assert data["skill"] == files("bettong").joinpath("SKILL.md").read_text(encoding="utf-8")
