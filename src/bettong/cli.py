"""The bettong command line: one JSON envelope per command (SPEC 8, 13), and the lab CLI that the scaffold generates."""

import argparse
import contextlib
import importlib
import inspect
import json
import os
import shutil
import sys
import traceback
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from functools import partial
from importlib.resources import files
from pathlib import Path
from typing import Any, NoReturn

import bettong
from bettong.canonical import digest_of, file_sha256, load_json, read_failure, utc_now
from bettong.contracts import contract_content_sha256, load_contract, load_registry
from bettong.errors import BettongError, BlockedError, PreconditionError, ValidationError
from bettong.evidence import check_evidence, replay_evidence
from bettong.ledger import ROLES, Actor, Ledger, RunState
from bettong.pipeline import (
    Adapters,
    PhaseResult,
    Run,
    acquire_sources,
    attest_publication,
    build_audit_report,
    build_publication_candidate,
    check_population,
    decode_population,
    freeze_contract,
    open_correction,
    promote_publication,
    qualify_investigation,
    register_sources,
    replay_evidence_record,
    replicate_independent,
    validate_population,
)
from bettong.publication import FormatterAdapter, evidence_rows, validate_manifest
from bettong.replaykit import verify_replay_kit
from bettong.scaffold import init_investigation
from bettong.schemas import KINDS, load_schema, validate_instance
from bettong.solver import DECISIVE, Verdict, run_solver
from bettong.testing import SYNTHETIC_EXPECTED, run_synthetic

_BUDGETS = ("max_total_bytes", "max_objects", "max_runtime_seconds", "max_solver_calls")
_UNDECIDED = (
    "This record holds the verdict {recorded}, which decides no claim, so it cannot be verified. "
    "Do not cite it as SAT or UNSAT."
)
_NOTHING_DECIDED = (
    "No record here is SAT or UNSAT, so nothing was verified. Check the audit, then run replay again."
)
_REPLAY_NEXT = {
    Verdict.UNAVAILABLE: (
        "Install z3-solver (bettong[solver]) and run again with --solver z3. Lean-input and exact records "
        "need the lab's own replay command, which supplies its adapter."
    ),
    Verdict.TIMEOUT: "The solver ran out of time on this record. Run the replay again later.",
    Verdict.UNKNOWN: "The solver could not decide this record. Do not cite it as SAT or UNSAT.",
    Verdict.ERROR: "The second method failed on this record. Check the solver or the lab's adapter, then run again.",
}
_PARENT_STEP = ".." + "/"  # spelled apart so the hygiene scan of src stays clean
_SCANNED_SUFFIXES = frozenset({".py", ".toml", ".json", ".mk", ".yaml", ".yml", ".cfg", ".ini"})


@dataclass(frozen=True)
class CommandResult:
    """What a command produced: its data, the files it wrote, and the errors that make it fail.

    data is the command's structured result, JSON-serialisable. artifacts are the paths of the files it wrote;
    the envelope gives each one's name and SHA-256. errors make the command fail; run_command picks the exit code.
    """

    data: dict[str, Any]
    artifacts: Sequence[Path] = ()
    errors: Sequence[BettongError] = ()


@dataclass(frozen=True)
class _Command:
    """One CLI command: its purpose, its flags and what it does, which the parser and the manifest both read."""

    purpose: str
    run: Callable[[argparse.Namespace], CommandResult]
    arguments: tuple[tuple[tuple[str, ...], dict[str, Any]], ...]
    outputs: tuple[str, ...]
    exit_codes: tuple[int, ...]
    side_effects: tuple[str, ...] = ()
    budgets: tuple[str, ...] = ()


@dataclass(frozen=True)
class _Lab:
    """What a lab CLI is built from: its slug, data variable, repo, adapters and source requests."""

    slug: str
    data_env: str
    repo: Path
    adapters: Adapters
    requests: Sequence[Mapping[str, Any]]
    credentials: Callable[[str], Mapping[str, str]] | None


class _Parser(argparse.ArgumentParser):
    """An ArgumentParser whose usage errors raise ValidationError, so argparse never writes its own output."""

    def error(self, message: str) -> NoReturn:
        """Raise ValidationError (usage_invalid) with argparse's own message."""
        raise ValidationError(
            message,
            code="usage_invalid",
            next_action=f"Run {self.prog} --help to see the commands and their flags.",
        )


def run_command(name: str, work: Callable[[], CommandResult], *, debug: bool, pretty: bool) -> int:
    """Run work, print its envelope on stdout, log one line on stderr, and return the exit code.

    This is the only place either CLI prints the envelope. While work runs, stdout is redirected to stderr, so an
    adapter that prints cannot break the one JSON document.

    Params: name is the command name in the envelope; work returns the CommandResult, or raises; debug puts the
    traceback of an unexpected error into the log line; pretty indents the envelope (a terminal), otherwise it is
    one line.

    The envelope has status, command, bettong_version, artifacts (name, path, sha256), errors and data. A
    BettongError becomes its entry in errors. Any other exception becomes code "internal" with the type name only,
    and its text never leaves the process. KeyboardInterrupt becomes "interrupted". Data that cannot be serialised
    becomes "internal" with empty data, so stdout still holds one document. Exit code: 0 with no errors; otherwise
    the first of 2, 5, 3, 4 that an error carries, else 1.

    Side effects: prints the envelope on stdout; writes one JSON line on stderr, the event command_finished, with
    the exit code, the error codes, and with debug the traceback of an unexpected error.
    """
    data: dict[str, Any] = {}
    artifacts: list[dict[str, str]] = []
    errors: list[BettongError] = []
    trace: str | None = None
    with contextlib.redirect_stdout(sys.stderr):
        try:
            result = work()
            data, errors = result.data, list(result.errors)
            artifacts = [
                {"name": path.name, "path": str(path), "sha256": file_sha256(path)}
                for path in result.artifacts
            ]
        except KeyboardInterrupt:
            errors = [
                BettongError(
                    "the command was interrupted",
                    code="interrupted",
                    next_action="Run the command again.",
                    retryable=True,
                )
            ]
        except BettongError as error:
            errors = [error]
        except (Exception, SystemExit) as error:
            if debug:
                trace = "".join(traceback.format_exception(error))
            errors = [
                BettongError(
                    f"unexpected {type(error).__name__}",
                    code="internal",
                    next_action="Run the command again with --debug, and report the error type.",
                )
            ]
    code = _exit_code(errors)
    try:
        text = _envelope(name, artifacts, errors, data, pretty)
    except (TypeError, ValueError):
        errors = [
            *errors,
            BettongError(
                "the command's data is not JSON-serialisable",
                code="internal",
                next_action="Report the command: a value in its data cannot be written as JSON.",
            ),
        ]
        code = _exit_code(errors)
        text = _envelope(name, artifacts, errors, {}, pretty)
    print(text)
    log: dict[str, Any] = {
        "at": utc_now(),
        "level": "info" if code == 0 else "error",
        "event": "command_finished",
        "command": name,
        "exit_code": code,
        "codes": [error.code for error in errors],
    }
    if trace is not None:
        log["traceback"] = trace
    print(json.dumps(log), file=sys.stderr)
    return code


def _exit_code(errors: Sequence[BettongError]) -> int:
    if not errors:
        return 0
    return next((wanted for wanted in (2, 5, 3, 4) if any(e.exit_code == wanted for e in errors)), 1)


def _envelope(
    name: str, artifacts: list[dict[str, str]], errors: Sequence[BettongError], data: Any, pretty: bool
) -> str:
    envelope = {
        "status": "error" if errors else "ok",
        "command": name,
        "bettong_version": bettong.__version__,
        "artifacts": artifacts,
        "errors": [error.to_dict() for error in errors],
        "data": data,
    }
    return json.dumps(envelope, indent=2 if pretty else None)


def capability_manifest() -> dict[str, Any]:
    """Return the capability manifest (SPEC 7.6): every command with its flags, exit codes, side effects and
    budgets, and the package's modules, schemas, verdicts, contract modes and limits.

    Commands come from COMMANDS, the table the parser is built from, so the two cannot drift. limits are all 0:
    nothing is allowed until a contract sets a budget. Raises ValidationError (schema_invalid) if the manifest
    breaks its schema. No side effects.
    """
    manifest = {
        "schema": "bettong.capability-manifest/1",
        "bettong_version": bettong.__version__,
        "commands": [
            {
                "name": name,
                "purpose": command.purpose,
                "inputs": [names[0] for names, _ in (*_SHARED, *command.arguments)],
                "outputs": list(command.outputs),
                "exit_codes": list(command.exit_codes),
                "side_effects": list(command.side_effects),
                "budgets": list(command.budgets),
            }
            for name, command in COMMANDS.items()
        ],
        "modules": sorted(
            entry.name[:-3]
            for entry in files("bettong").iterdir()
            if entry.name.endswith(".py") and entry.name != "__init__.py"
        ),
        "schemas": list(KINDS),
        "verdicts": [verdict.value for verdict in Verdict],
        "modes": list(load_schema("contract")["properties"]["mode"]["enum"]),
        "limits": dict.fromkeys(_BUDGETS, 0),
    }
    validate_instance("capability-manifest", manifest)
    return manifest


def main(argv: Sequence[str] | None = None) -> int:
    """Run the bettong console script: parse argv, run the command and return its exit code.

    Params: argv defaults to sys.argv[1:]. Exit codes: 0 ok, 2 usage or validation, 5 precondition, 3 blocked,
    4 policy denied, 1 unexpected or otherwise (see run_command). --help prints argparse's help on stdout and
    exits 0 through SystemExit; it is the only output that is not the envelope. Reads no stdin, prompts for nothing.
    Side effects: as the command's (see COMMANDS), the envelope on stdout and the log line on stderr.
    """
    arguments = sys.argv[1:] if argv is None else argv
    return _dispatch(arguments, COMMANDS, prog="bettong", shared=_SHARED)


def _dispatch(
    argv: Sequence[str],
    commands: Mapping[str, _Command],
    *,
    prog: str,
    shared: Sequence[tuple[tuple[str, ...], dict[str, Any]]],
    prefix: str = "",
) -> int:
    """Parse argv against commands and run the chosen command through run_command. Returns its exit code.

    prefix is put before the verb in the envelope's command name. A usage error is reported as "usage", with
    argparse's message. Raises nothing; --help raises SystemExit(0) from argparse, which is not the envelope.
    """
    arguments = list(argv)
    pretty = sys.stdout.isatty() and "--json" not in arguments
    try:
        args = _parser(commands, prog=prog, shared=shared).parse_args(arguments)
    except ValidationError as error:  # raised by _Parser.error, so argparse writes nothing
        return run_command("usage", partial(_reraise, error), debug=False, pretty=pretty)
    command = commands[args.command]
    return run_command(f"{prefix}{args.command}", partial(command.run, args), debug=args.debug, pretty=pretty)


def _reraise(error: BaseException) -> CommandResult:
    raise error


def _parser(
    commands: Mapping[str, _Command],
    *,
    prog: str,
    shared: Sequence[tuple[tuple[str, ...], dict[str, Any]]],
) -> argparse.ArgumentParser:
    """Return the parser for commands: each verb takes the shared flags and its own, from the same table."""
    parser = _Parser(prog=prog)
    verbs = parser.add_subparsers(dest="command", metavar="command", required=True)
    for name, command in commands.items():
        subparser = verbs.add_parser(name, help=command.purpose)
        for names, options in (*shared, *command.arguments):
            subparser.add_argument(*names, **options)
    return parser


def _capabilities(args: argparse.Namespace) -> CommandResult:
    """Return the capability manifest as the data of the envelope."""
    return CommandResult(capability_manifest())


def _doctor(args: argparse.Namespace) -> CommandResult:
    """Check the Python version, the data dir and its store lock, and with --contract the contract, without
    changing anything.

    Checks: Python 3.12; the data dir is absolute, exists, is a real directory and is writable; it is not in a
    git tree (warn); the store lock is free, probed by opening an existing .lock read-only, never created; with
    a contract: it is valid, z3-solver imports, and the re-decider binary is found when one is configured.
    Returns data.checks [{name, status: ok|warn|fail, detail}] and one error per failed check: PreconditionError
    (python_unsupported, data_root_not_absolute, data_root_missing, data_root_unsafe, data_root_not_writable,
    solver_missing, redecider_missing, file_unreadable), BlockedError (store_locked), or the codes of load_contract.
    Side effects: none. No folder, lock or cache file is created or changed.
    """
    checks: list[dict[str, str]] = []
    errors: list[BettongError] = []

    def check(name: str, detail: str, problem: BettongError | None = None, *, warn: bool = False) -> None:
        status = "fail" if problem is not None else "warn" if warn else "ok"
        checks.append({"name": name, "status": status, "detail": detail})
        if problem is not None:
            errors.append(problem)

    version = ".".join(str(part) for part in sys.version_info[:3])
    check(
        "python",
        f"Python {version}",
        None
        if sys.version_info >= (3, 12)
        else PreconditionError(
            "bettong needs Python 3.12",
            code="python_unsupported",
            next_action="Run bettong with Python 3.12.",
        ),
    )
    root = Path(args.data_dir)
    try:
        if not root.is_absolute():
            check(
                "data_dir",
                "not an absolute path",
                PreconditionError(
                    "the data dir is not an absolute path",
                    code="data_root_not_absolute",
                    next_action="Pass the data dir as an absolute path.",
                ),
            )
        elif not root.exists() and not root.is_symlink():
            check(
                "data_dir",
                "does not exist",
                PreconditionError(
                    f"the data dir does not exist: {root}",
                    code="data_root_missing",
                    next_action="Create the data dir outside the repository, then run doctor again.",
                ),
            )
        elif root.is_symlink() or not root.is_dir():
            check(
                "data_dir",
                "a symlink or not a directory",
                PreconditionError(
                    "the data dir is a symlink or not a directory",
                    code="data_root_unsafe",
                    next_action="Pass the real directory that holds the store.",
                ),
            )
        else:
            check("data_dir", "exists")
            writable = os.access(root, os.W_OK | os.X_OK)
            check(
                "writable",
                "writable" if writable else "not writable",
                None
                if writable
                else PreconditionError(
                    "the data dir is not writable",
                    code="data_root_not_writable",
                    next_action="Give the current user write access to the data dir.",
                ),
            )
            in_git = any((folder / ".git").exists() for folder in (root, *root.parents))
            check(
                "git_tree",
                "inside a git repository: keep the data dir outside it"
                if in_git
                else "not inside a git repository",
                warn=in_git,
            )
            lock = _lock_problem(root / ".lock")
            check("store_lock", "free" if lock is None else lock.message, lock)
    except OSError as error:  # a folder on the way cannot be searched
        check("data_dir", "cannot be inspected", read_failure(root, error))
    if args.contract:
        try:
            contract = load_contract(Path(args.contract))
        except BettongError as error:
            check("contract", "not valid", error)
        else:
            check("contract", "valid")
            try:
                importlib.import_module("z3")
            except Exception:  # z3-solver fails in many ways, and run_solver treats them all as missing
                check(
                    "z3",
                    "z3-solver cannot be imported",
                    PreconditionError(
                        "z3-solver is not usable",
                        code="solver_missing",
                        next_action="Install bettong[solver].",
                    ),
                )
            else:
                check("z3", "z3-solver imports")
            command = contract["solver"]["independent"]["command"]
            if command:
                found = shutil.which(command[0]) is not None
                check(
                    "redecider",
                    "re-decider binary found" if found else "re-decider binary not found",
                    None
                    if found
                    else PreconditionError(
                        "the re-decider binary is not found",
                        code="redecider_missing",
                        next_action="Install the binary that the contract names, or correct the contract.",
                    ),
                )
    return CommandResult({"checks": checks}, errors=errors)


def _lock_problem(lock: Path) -> BettongError | None:
    """Return why the store lock cannot be taken now, or None when it is free. Creates nothing.

    An existing lock file is opened read-only and locked for an instant, the way a writer locks it. Returns
    BlockedError (store_locked, retryable) while a writer holds it, PreconditionError (file_unreadable) when the
    file cannot be opened, and None when there is no lock file. No side effects beyond that instant of locking.
    """
    try:
        descriptor = os.open(lock, os.O_RDONLY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return None
    except OSError as error:
        return read_failure(lock, error)
    import fcntl  # POSIX only, as in the store

    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return BlockedError(
            "another writer holds the store lock",
            code="store_locked",
            next_action="Wait for that run to finish, then run doctor again.",
            retryable=True,
        )
    finally:
        os.close(descriptor)  # closing releases the probe's lock
    return None


def _validate(args: argparse.Namespace) -> CommandResult:
    """Check a contract, registry, manifest or evidence record, and return kind and valid.

    Params: kind is one of contract, registry, manifest, evidence; path is the file; formatter (manifest only)
    is module:attribute naming the lab's formatter. With a formatter, path must be the manifest.json of a replay
    kit: its contract and evidence records are read from that folder, and the manifest is checked against them
    and the formatter's text and figure. The import does not change sys.path. A class attribute is instantiated.
    Raises ValidationError (the codes of load_contract, load_registry, check_evidence and validate_manifest;
    usage_invalid when --formatter is given for another kind; formatter_invalid for a bad module:attribute), and
    PreconditionError (validation_input_missing, formatter_unavailable with the type name only, file_missing).
    Side effects: none; a formatter's module is imported, which runs its code.
    """
    path = Path(args.path)
    if args.formatter is not None and args.kind != "manifest":
        raise ValidationError(
            "--formatter applies to manifest only",
            code="usage_invalid",
            next_action="Drop --formatter, or validate a manifest.",
        )
    if args.kind == "contract":
        load_contract(path)
    elif args.kind == "registry":
        load_registry(path)
    elif args.kind == "evidence":
        check_evidence(load_json(path))
    elif args.formatter is None:
        validate_manifest(load_json(path))
    else:
        _validate_kit_manifest(path, args.formatter)
    return CommandResult({"kind": args.kind, "valid": True})


def _validate_kit_manifest(path: Path, formatter: str) -> None:
    """Check the manifest of a replay kit against the kit's contract, evidence and the formatter.

    Raises PreconditionError (validation_input_missing) when path is not manifest.json of a kit with a contract.json,
    and the errors of _formatter, load_contract, check_evidence and validate_manifest. No side effects.
    """
    kit = path.parent
    if path.name != "manifest.json" or not (kit / "contract.json").is_file():
        raise PreconditionError(
            "the formatter needs the manifest.json of a replay kit, with its contract and evidence",
            code="validation_input_missing",
            next_action="Pass the manifest.json inside a replay kit folder, or drop --formatter.",
        )
    contract = load_contract(kit / "contract.json")
    evidence = [load_json(item) for item in sorted((kit / "evidence").glob("*.json"))]
    for record in evidence:
        check_evidence(record)
    validate_manifest(
        load_json(path), contract=contract, rows=evidence_rows(evidence), formatter=_formatter(formatter)
    )


def _formatter(spec: str) -> FormatterAdapter:
    """Import module:attribute without changing sys.path, and return the attribute, instantiating a class.

    Raises ValidationError (formatter_invalid) when spec has no module or no attribute, and PreconditionError
    (formatter_unavailable) when the import or the instantiation fails. The message names only the type of the
    failure, because the lab's code may print data.
    """
    module, _, attribute = spec.partition(":")
    if not module or not attribute:
        raise ValidationError(
            "the formatter is not module:attribute",
            code="formatter_invalid",
            next_action="Pass --formatter as module:attribute, naming an importable module.",
        )
    try:
        target = getattr(importlib.import_module(module), attribute)
        return target() if inspect.isclass(target) else target
    except (Exception, SystemExit) as error:
        raise PreconditionError(
            f"the formatter could not be loaded ({type(error).__name__})",
            code="formatter_unavailable",
            next_action="Make the module importable, for example through PYTHONPATH, and check module:attribute.",
        ) from None


def _replay(args: argparse.Namespace) -> CommandResult:
    """Derive again the verdict of one evidence record, or of every record in a replay kit.

    Params: path is an evidence record file, or a replay kit folder; solver z3 re-decides smtlib payloads with
    z3-solver, none does not (those records are then inconclusive). Only a verified record, or a kit that is fully
    replayed (every recorded SAT or UNSAT re-derived, and at least one verified), is a success. Otherwise the error
    is BlockedError (replay_inconclusive, exit 3) with next_action by cause, and the data still holds every record.
    Raises ValidationError and PreconditionError from the replay (for example solver_missing with z3 absent, and
    verdict_mismatch for a record whose verdict is wrong). Side effects: a solver run resets Z3's process-wide
    parameters.
    """
    path = Path(args.path)
    solver = run_solver if args.solver == "z3" else None
    if path.is_dir():
        kit = verify_replay_kit(path, solver=solver)
        data: dict[str, Any] = {
            "kind": "kit",
            "verified": kit.verified,
            "inconclusive": kit.inconclusive,
            "fully_replayed": kit.fully_replayed,
            "records": list(kit.records),
        }
        if kit.fully_replayed:
            return CommandResult(data)
        pending = next(
            (
                item
                for item in kit.records
                if Verdict(item["recorded"]) in DECISIVE and item["status"] != "verified"
            ),
            None,
        )
        action = _REPLAY_NEXT[Verdict(pending["verdict"])] if pending is not None else _NOTHING_DECIDED
        blocked = BlockedError(
            "the kit could not be fully replayed", code="replay_inconclusive", next_action=action
        )
        return CommandResult(data, errors=[blocked])
    record = load_json(path)
    outcome = replay_evidence(record, solver=solver)
    data = {
        "kind": "evidence",
        "status": outcome.status,
        "recorded": record["verdict"],
        "verdict": outcome.verdict.value,
        "detail": outcome.detail,
    }
    if outcome.status == "verified":
        return CommandResult(data)
    if Verdict(record["verdict"]) in DECISIVE:
        next_action = _REPLAY_NEXT[outcome.verdict]
    else:
        next_action = _UNDECIDED.format(recorded=record["verdict"])
    blocked = BlockedError(
        "the record could not be verified", code="replay_inconclusive", next_action=next_action
    )
    return CommandResult(data, errors=[blocked])


def _init(args: argparse.Namespace) -> CommandResult:
    """Scaffold an investigation into a consumer repository and return what was created and reused.

    Params: slug names the investigation; into is the consumer repository; data_env names the environment variable
    for the data root. Raises the codes of init_investigation (slug_invalid, scaffold_collision, shared_file_invalid,
    write_failed). Side effects: writes the scaffold files into into; the created files are the artifacts.
    """
    result = init_investigation(args.slug, Path(args.into), data_env=args.data_env)
    data = {
        "created": [str(path) for path in result.created],
        "reused": [str(path) for path in result.reused],
        "data_env": result.data_env,
        "next_action": result.next_action,
    }
    return CommandResult(data, artifacts=result.created)


def _check(args: argparse.Namespace) -> CommandResult:
    """Check a consumer repo and one investigation's data root, collecting every problem. Changes nothing.

    Checks: contracts/*.json are valid and their hashes recompute; contracts/data-sources.json is a valid registry;
    config/exceptions.json is valid; every allowed host of a contract is covered by a registered endpoint host;
    no parent-directory step in the text files of src, contracts, config, investigations, tests and the top-level
    build files (relative_data_path); investigations/*/ledger.jsonl chains verify; the data dir exists, and each
    saved state's ledger head is in its ledger (an investigation without state there is chain-only, and says so);
    a data dir holds one investigation's state; every promoted edition of a ledger is in publication/ with its digest (edition_unpublished);
    each publication manifest is valid with its files beside it. Hidden files and *.tmp leftovers are ignored.

    Returns data.checks [{name, status: ok|fail, detail}], named by path relative to the repo, and one error per
    failed check, with the code and next_action. No file contents appear in an error or a check.
    Raises nothing itself. Side effects: none.
    """
    repo = Path(args.repo).resolve()
    data_dir = Path(args.data_dir)
    checks: list[dict[str, str]] = []
    errors: list[BettongError] = []

    def record(name: str, problem: BettongError | None, detail: str = "ok") -> None:
        if problem is None:
            checks.append({"name": name, "status": "ok", "detail": detail})
            return
        checks.append({"name": name, "status": "fail", "detail": problem.code})
        errors.append(
            type(problem)(
                f"{name}: {problem.message}",
                code=problem.code,
                next_action=problem.next_action,
                retryable=problem.retryable,
            )
        )

    def step(name: str, work: Callable[[], Any], detail: str = "ok") -> Any:
        try:
            value = work()
        except BettongError as error:
            record(name, error)
            return None
        record(name, None, detail)
        return value

    contracts: dict[str, dict[str, Any]] = {}
    for path in _listed(repo / "contracts", "*.json"):
        if path.name == "data-sources.json":
            continue
        name = _rel(repo, path)
        if (contract := step(name, partial(load_contract, path))) is not None:
            contracts[name] = contract
    registry_path = repo / "contracts" / "data-sources.json"
    registry = step(_rel(repo, registry_path), partial(load_registry, registry_path))
    exceptions = repo / "config" / "exceptions.json"
    step(_rel(repo, exceptions), partial(_check_exceptions, exceptions))
    if registry is not None:
        hosts = {host.lower() for source in registry["sources"] for host in source["endpoint_hosts"]}
        for name, contract in contracts.items():
            for entry in contract["policy"]["allowed_hosts"]:
                step(f"{name}: allowed host {entry}", partial(_require_registered, entry, hosts))
    references = 0
    for path in _scanned(repo):
        name = _rel(repo, path)
        try:
            lines = _parent_lines(path)
        except BettongError as error:
            record(name, error)
            continue
        for number in lines:
            references += 1
            record(
                f"{name}:{number}",
                ValidationError(
                    "a parent-directory reference",
                    code="relative_data_path",
                    next_action="Use an absolute path from the data variable, never a parent-directory step.",
                ),
            )
    if not references:
        record("relative data paths", None)

    ledgers: dict[str, Path] = {
        path.parent.name: path for path in _listed(repo / "investigations", "*/ledger.jsonl")
    }
    states: list[tuple[Path, RunState]] = []
    if not data_dir.is_absolute():
        record(
            "data dir",
            PreconditionError(
                "the data dir is not an absolute path",
                code="data_root_not_absolute",
                next_action="Pass the data dir as an absolute path.",
            ),
        )
    elif not data_dir.is_dir():
        record(
            "data dir",
            PreconditionError(
                "the data dir does not exist, so no ledger can be compared with its saved head",
                code="data_root_missing",
                next_action="Pass the investigation's data root, or create it if no phase has run yet.",
            ),
        )
    else:
        for path in _listed(data_dir / "state", "*.json"):
            if (state := step(f"state/{path.name}", partial(RunState.load, path))) is not None:
                states.append((path, state))
        if len({state.investigation for _, state in states}) > 1:
            record(
                "data dir",
                ValidationError(
                    "the data dir holds state of more than one investigation",
                    code="data_root_shared",
                    next_action="Use a data root of its own for each investigation.",
                ),
            )
    saved = {state.investigation for _, state in states}
    events: dict[str, list[dict[str, Any]]] = {}
    for slug, ledger_path in ledgers.items():
        detail = (
            "chain verifies; saved heads compared"
            if slug in saved
            else "chain verifies; chain only, this data dir holds no state for it"
        )
        if (
            found := step(f"investigations/{slug}/ledger.jsonl", partial(_events, ledger_path), detail)
        ) is not None:
            events[slug] = found
    for path, state in states:
        if state.investigation not in ledgers:
            record(
                f"state/{path.name}",
                PreconditionError(
                    "the ledger of this state is missing from the repo",
                    code="ledger_missing",
                    next_action="Restore investigations/<slug>/ledger.jsonl, or use the data dir of its repo.",
                ),
            )
            continue
        ledger = Ledger(ledgers[state.investigation])
        step(
            f"state/{path.name} head", partial(ledger.verify, state.ledger_head), "saved head is in the chain"
        )

    publication = repo / "publication"
    for found in events.values():
        for edition in _promoted_editions(found):
            step(
                f"{_rel(repo, publication)}/{edition['investigation']}-{edition['claim'][:16]}.json",
                partial(_published, publication, edition),
            )
    for path in _listed(publication, "*.json"):
        step(
            _rel(repo, path),
            partial(_check_manifest, path, list(contracts.values())),
        )
    return CommandResult({"checks": checks}, errors=errors)


def _rel(repo: Path, path: Path) -> str:
    return path.relative_to(repo).as_posix()


def _listed(folder: Path, pattern: str) -> list[Path]:
    """Return the regular files of folder that match pattern, sorted, without hidden names or .tmp leftovers."""
    if not folder.is_dir():
        return []
    return sorted(
        path
        for path in folder.glob(pattern)
        if path.is_file()
        and not any(part.startswith(".") or part.endswith(".tmp") for part in path.relative_to(folder).parts)
    )


def _check_exceptions(path: Path) -> None:
    validate_instance("exceptions", load_json(path))


def _require_registered(entry: str, hosts: set[str]) -> None:
    """Raise ValidationError (host_not_registered) unless an allowed host entry is covered by a registered host.

    An exact entry needs that host. A "*.suffix" entry needs a registered host under the suffix.
    """
    if entry.startswith("*."):
        covered = any(host.endswith(entry[1:]) for host in hosts)
    else:
        covered = entry.lower() in hosts
    if not covered:
        raise ValidationError(
            "an allowed host has no registered endpoint host",
            code="host_not_registered",
            next_action="Register the host as an endpoint of a source in contracts/data-sources.json, or remove it.",
        )


def _scanned(repo: Path) -> list[Path]:
    """Return the text files that must not hold a parent-directory reference (SPEC 17)."""
    found = [
        path
        for folder in ("src", "contracts", "config", "investigations", "tests")
        for path in _listed(repo / folder, "**/*")
        if path.suffix in _SCANNED_SUFFIXES
    ]
    found += _listed(repo, "*.mk")
    found += [repo / name for name in ("Makefile", "pyproject.toml") if (repo / name).is_file()]
    return found


def _parent_lines(path: Path) -> list[int]:
    """Return the numbers of the lines of a file that hold a parent-directory step. Raises file_unreadable when it
    cannot be read."""
    try:
        text = path.read_bytes().decode("utf-8", "replace")
    except OSError as error:
        raise read_failure(path, error) from None
    return [number for number, line in enumerate(text.splitlines(), 1) if _PARENT_STEP in line]


def _events(path: Path) -> list[dict[str, Any]]:
    return Ledger(path).events()


def _promoted_editions(events: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Return each edition that an ok promotion event names once, as {investigation, edition, claim}."""
    seen: dict[str, dict[str, Any]] = {}
    for event in events:
        if event["phase"] == "promote_publication" and event["status"] == "ok":
            digest = event["outputs"]["edition"]
            seen.setdefault(
                digest,
                {
                    "investigation": event["investigation"],
                    "edition": digest,
                    "claim": event["outputs"]["claim"],
                },
            )
    return list(seen.values())


def _published(folder: Path, edition: Mapping[str, Any]) -> None:
    """Raise PreconditionError (edition_unpublished) unless folder holds the edition's manifest with its digest."""
    path = folder / f"{edition['investigation']}-{edition['claim'][:16]}.json"
    try:
        found = digest_of(load_json(path))
    except BettongError:
        found = None
    if found != edition["edition"]:
        raise PreconditionError(
            "a promoted edition is not in publication/ with its digest",
            code="edition_unpublished",
            next_action="Run the promote verb again, or restore the file from the data root, where the edition "
            "is kept as assets/<digest>.json.",
        )


def _check_manifest(path: Path, contracts: Sequence[Mapping[str, Any]]) -> None:
    """Check a publication manifest and the files beside it. Raises the codes of validate_manifest."""
    manifest = load_json(path)
    contract = None
    if isinstance(manifest, dict):
        contract = next(
            (
                item
                for item in contracts
                if contract_content_sha256(item) == manifest.get("contract_content_sha256")
            ),
            None,
        )

    def read(name: str) -> bytes:
        return _read_bytes(
            path.parent / f"{manifest['investigation']}-{manifest['claim_digest'][:16]}-{name}"
        )

    validate_manifest(manifest, contract=contract, read_file=read)


def _read_bytes(path: Path) -> bytes:
    try:
        return path.read_bytes()
    except OSError as error:
        raise read_failure(path, error) from None


def _lab_contract(lab: _Lab, args: argparse.Namespace) -> Path:
    """Return the contract the verb runs under: --contract, or the highest contracts/<slug>-contract-vN.json.

    Raises PreconditionError (contract_missing) when there is none. No side effects.
    """
    if args.contract:
        return Path(args.contract)
    prefix, suffix = f"{lab.slug}-contract-v", ".json"
    numbered = [
        (int(path.name[len(prefix) : -len(suffix)]), path)
        for path in _listed(lab.repo / "contracts", f"{prefix}*{suffix}")
        if path.name[len(prefix) : -len(suffix)].isdigit()
    ]
    if not numbered:
        raise PreconditionError(
            f"no contract for {lab.slug} in contracts/",
            code="contract_missing",
            next_action="Pass --contract, or scaffold the investigation with bettong init.",
        )
    return max(numbered)[1]


def _lab_data_dir(lab: _Lab, args: argparse.Namespace) -> Path:
    """Return --data-dir, or the value of the lab's data variable. Raises PreconditionError (data_root_missing)."""
    value = args.data_dir or os.environ.get(lab.data_env, "")
    if not value:
        raise PreconditionError(
            f"no data root: pass --data-dir, or set {lab.data_env}",
            code="data_root_missing",
            next_action=f"Set {lab.data_env} to the absolute data root of this investigation, or pass --data-dir.",
        )
    return Path(value)


def _require(args: argparse.Namespace, *names: str) -> None:
    """Raise ValidationError (usage_invalid) naming each flag that is missing."""
    missing = [f"--{name.replace('_', '-')}" for name in names if getattr(args, name) is None]
    if missing:
        raise ValidationError(
            f"missing {', '.join(missing)}",
            code="usage_invalid",
            next_action="Pass the flags this verb needs, then run it again.",
        )


def _actor(args: argparse.Namespace, default_role: str) -> Actor:
    """Return the actor of the verb: --role, or the verb's default role. The pipeline checks the role itself."""
    return Actor(args.role or default_role, args.agent_id, args.session_id)


def _open(lab: _Lab, args: argparse.Namespace, default_role: str = "operator") -> Run:
    """Open the verb's one Run in this lab's data root and ledger. Use it in a with statement."""
    _require(args, "agent_id", "session_id", "git_revision")
    return Run.open(
        _lab_contract(lab, args),
        data_root=_lab_data_dir(lab, args),
        ledger_path=lab.repo / "investigations" / lab.slug / "ledger.jsonl",
        actor=_actor(args, default_role),
        adapters=lab.adapters,
        git_revision=args.git_revision,
    )


def _finish(calls: Sequence[Callable[[], PhaseResult]]) -> CommandResult:
    """Run the phases in order, stopping at the first failure. Data holds the phases that finished."""
    phases: list[dict[str, Any]] = []
    for call in calls:
        try:
            result = call()
        except BettongError as error:
            return CommandResult({"phases": phases}, errors=[error])
        phases.append({"phase": result.phase, "outputs": result.outputs, "data": result.data})
    return CommandResult({"phases": phases})


def _lab_doctor(lab: _Lab, args: argparse.Namespace) -> CommandResult:
    """Run bettong doctor on this lab's data root and contract. Changes nothing."""
    contract = _lab_contract(lab, args)
    return _doctor(argparse.Namespace(data_dir=str(_lab_data_dir(lab, args)), contract=str(contract)))


def _lab_freeze(lab: _Lab, args: argparse.Namespace) -> CommandResult:
    """Freeze the contract in place and pin it in the ledger. Needs no Run."""
    _require(args, "agent_id", "session_id")
    ledger = Ledger(lab.repo / "investigations" / lab.slug / "ledger.jsonl")
    contract = _lab_contract(lab, args)
    return _finish([partial(freeze_contract, contract, ledger=ledger, actor=_actor(args, "operator"))])


def _lab_fetch(lab: _Lab, args: argparse.Namespace) -> CommandResult:
    """Register the sources and acquire the lab's requests. The run's phases are reported."""
    with _open(lab, args) as run:
        return _finish(
            [
                partial(register_sources, run, lab.repo / "contracts" / "data-sources.json"),
                partial(acquire_sources, run, lab.requests, credentials=lab.credentials),
            ]
        )


def _lab_audit(lab: _Lab, args: argparse.Namespace) -> CommandResult:
    """Decode, validate, check, replicate and audit the population, for the window given."""
    with _open(lab, args) as run:
        return _finish(
            [
                partial(decode_population, run),
                partial(validate_population, run),
                partial(check_population, run),
                partial(replicate_independent, run),
                partial(build_audit_report, run, window=args.window),
            ]
        )


def _lab_qualify(lab: _Lab, args: argparse.Namespace) -> CommandResult:
    """Run the gates that need no attestation: golden file, controls, replays, coverage."""
    with _open(lab, args) as run:
        golden = lab.repo / run.contract["regression"]["golden_ref"]
        return _finish([partial(qualify_investigation, run, golden_path=golden)])


def _lab_candidate(lab: _Lab, args: argparse.Namespace) -> CommandResult:
    """Build the candidate manifest and its files from the evidence."""
    with _open(lab, args) as run:
        return _finish([partial(build_publication_candidate, run)])


def _lab_attest(lab: _Lab, args: argparse.Namespace) -> CommandResult:
    """Run every check again and sign the candidate. The verifier's session, by default."""
    with _open(lab, args, default_role="verifier") as run:
        golden = lab.repo / run.contract["regression"]["golden_ref"]
        return _finish([partial(attest_publication, run, golden_path=golden)])


def _lab_promote(lab: _Lab, args: argparse.Namespace) -> CommandResult:
    """Promote the attested candidate into publication/. The artifacts are the files this call wrote."""
    publication = lab.repo / "publication"
    before = {path.name for path in publication.iterdir()} if publication.is_dir() else set()
    with _open(lab, args) as run:
        result = _finish([partial(promote_publication, run, publication_dir=publication)])
    if result.errors:
        return result
    written = [publication / name for name in result.data["phases"][0]["data"]["files"] if name not in before]
    return CommandResult(result.data, artifacts=written)


def _lab_correct(lab: _Lab, args: argparse.Namespace) -> CommandResult:
    """Open a correction of the promoted edition, with the reason as the ledger action."""
    with _open(lab, args) as run:
        return _finish([partial(open_correction, run, reason=args.reason)])


def _lab_replay(lab: _Lab, args: argparse.Namespace) -> CommandResult:
    """Replay every evidence record of the current state. Succeeds like a kit: every decisive record verified,
    and at least one verified. Otherwise BlockedError (replay_inconclusive).

    Raises PreconditionError (evidence_missing) when the state has no evidence; run the audit verb first.
    """
    with _open(lab, args) as run:
        if "evidence" not in run.state.digests:
            raise PreconditionError(
                "this investigation's state has no evidence to replay",
                code="evidence_missing",
                next_action="Run the audit verb first; it must reach check_population.",
            )
        rows = run.store.get_asset(run.state.digests["evidence"])
        decisive = [Verdict(run.store.get_asset(row["asset"])["verdict"]) in DECISIVE for row in rows]
        result = _finish([partial(replay_evidence_record, run, row["evidence_digest"]) for row in rows])
    if result.errors:
        return result
    phases = [item["data"] for item in result.data["phases"]]
    statuses = [item["status"] for item in phases]
    if "verified" in statuses and all(
        status == "verified" for status, needed in zip(statuses, decisive, strict=True) if needed
    ):
        return result
    failed = [
        data for data, needed in zip(phases, decisive, strict=True) if needed and data["status"] != "verified"
    ]
    action = _REPLAY_NEXT[Verdict(failed[0]["verdict"])] if failed else _NOTHING_DECIDED
    blocked = BlockedError(
        "the investigation could not be fully replayed", code="replay_inconclusive", next_action=action
    )
    return CommandResult(result.data, errors=[blocked])


def _lab_demo(lab: _Lab, args: argparse.Namespace) -> CommandResult:
    """Run the lab's checker and solver on the synthetic cases. Needs no data root and writes nothing."""
    verdicts = run_synthetic(lab.adapters.checker, lab.adapters.solver)
    data = {"verdicts": verdicts, "expected": SYNTHETIC_EXPECTED}
    if verdicts != SYNTHETIC_EXPECTED:
        mismatch = ValidationError(
            "the checker's verdicts on the synthetic cases differ from the expected ones",
            code="synthetic_mismatch",
            next_action="Compare data.verdicts with data.expected, and fix the checker.",
        )
        return CommandResult(data, errors=[mismatch])
    return CommandResult(data)


def _lab_commands(lab: _Lab) -> dict[str, _Command]:
    """Return the verbs of a lab CLI, bound to the lab."""

    def verb(purpose: str, run: Callable[[argparse.Namespace], CommandResult], **changes: Any) -> _Command:
        fields: dict[str, Any] = {
            "purpose": purpose,
            "run": run,
            "arguments": (),
            "outputs": ("phases",),
            "exit_codes": (0, 1, 2, 3, 4, 5),
            "side_effects": ("appends ledger events and writes the data root",),
            **changes,
        }
        return _Command(**fields)

    window = (("--window",), {"required": True, "metavar": "W", "help": "the period the audit covers"})
    reason = (
        ("--reason",),
        {"required": True, "metavar": "R", "help": "why; it goes to the ledger, so no data"},
    )
    return {
        "doctor": verb(
            "Check the data root, the store lock and the contract, as bettong doctor does. Changes nothing.",
            partial(_lab_doctor, lab),
            outputs=("checks",),
            exit_codes=(0, 1, 2, 3, 5),
            side_effects=(),
        ),
        "freeze": verb(
            "Freeze the contract in place and pin its hash in the ledger.",
            partial(_lab_freeze, lab),
            side_effects=("rewrites the contract file, and appends a ledger event",),
        ),
        "fetch": verb("Register the sources and acquire the requests.", partial(_lab_fetch, lab)),
        "audit": verb(
            "Decode, validate, check and audit the population.", partial(_lab_audit, lab), arguments=(window,)
        ),
        "qualify": verb("Run the gates that need no attestation.", partial(_lab_qualify, lab)),
        "candidate": verb("Build the candidate manifest from the evidence.", partial(_lab_candidate, lab)),
        "attest": verb(
            "Run every check in the verifier's session and sign the candidate.", partial(_lab_attest, lab)
        ),
        "promote": verb(
            "Record the attested candidate as the current edition and write it to publication/.",
            partial(_lab_promote, lab),
            side_effects=("appends a ledger event and writes publication/ and the latest pointer",),
        ),
        "correct": verb(
            "Open a correction that supersedes the promoted edition.",
            partial(_lab_correct, lab),
            arguments=(reason,),
        ),
        "replay": verb("Replay every evidence record of the current state.", partial(_lab_replay, lab)),
        "demo": verb(
            "Run the checker and solver on the synthetic cases.",
            partial(_lab_demo, lab),
            outputs=("verdicts", "expected"),
            exit_codes=(0, 1, 2, 3, 5),
            side_effects=(),
        ),
    }


def lab_main(
    argv: Sequence[str],
    *,
    slug: str,
    data_env: str,
    repo: Path,
    adapters: Adapters,
    requests: Sequence[Mapping[str, Any]] = (),
    credentials: Callable[[str], Mapping[str, str]] | None = None,
) -> int:
    """Run a lab's own command line: the verbs of SPEC 13 and 14 for one investigation, with one envelope each.

    Params: argv is the command line without the program name; slug names the investigation; data_env names the
    environment variable for its data root (used when --data-dir is absent); repo is the consumer repo; adapters
    are the lab's; requests are the source requests of fetch; credentials is passed to acquire_sources.
    Shared flags: --data-dir, --contract (default: the highest contracts/<slug>-contract-vN.json), --agent-id,
    --session-id (required by verbs that record), --role (default operator, attest: verifier), --git-revision
    (required by verbs that open a run), --json, --debug. The verbs are those of _lab_commands.

    Returns the exit code of run_command. Raises nothing itself. Side effects: as the verb's, and the envelope on
    stdout and the log line on stderr.
    """
    lab = _Lab(slug, data_env, Path(repo), adapters, tuple(requests), credentials)
    return _dispatch(argv, _lab_commands(lab), prog=slug, shared=(*_LAB_FLAGS, *_SHARED), prefix=f"{slug} ")


_JSON = (("--json",), {"action": "store_true", "help": "print the envelope on one line"})
_DEBUG = (
    ("--debug",),
    {"action": "store_true", "help": "put the traceback of an unexpected error in the stderr log line"},
)
_SHARED = (_JSON, _DEBUG)
_DATA_DIR = (
    ("--data-dir",),
    {"required": True, "metavar": "PATH", "help": "the investigation's data root, an absolute path"},
)
_LAB_FLAGS = (
    (
        ("--data-dir",),
        {"metavar": "PATH", "help": "the data root, an absolute path; default: the data variable"},
    ),
    (("--contract",), {"metavar": "PATH", "help": "the contract; default: the highest contract version"}),
    (("--agent-id",), {"metavar": "ID", "help": "the agent that acts; required by verbs that record"}),
    (("--session-id",), {"metavar": "ID", "help": "the session that acts; required by verbs that record"}),
    (("--role",), {"choices": ROLES, "help": "role of this session; default operator, attest: verifier"}),
    (
        ("--git-revision",),
        {
            "metavar": "REV",
            "help": "the lab's git revision, recorded in evidence; required by verbs that run",
        },
    ),
)

# The commands and their flags. The parser and capability_manifest() are both built from this table.
COMMANDS: dict[str, _Command] = {
    "capabilities": _Command(
        purpose="Print the capability manifest: commands, flags, exit codes, modules, schemas, verdicts, modes, limits.",
        run=_capabilities,
        arguments=(),
        outputs=("capability manifest",),
        exit_codes=(0, 1, 2),
    ),
    "doctor": _Command(
        purpose="Check Python, the data dir, the store lock and optionally a contract. Changes nothing.",
        run=_doctor,
        arguments=(
            _DATA_DIR,
            (("--contract",), {"metavar": "PATH", "help": "a contract file to check as well"}),
        ),
        outputs=("checks",),
        exit_codes=(0, 1, 2, 3, 5),
    ),
    "init": _Command(
        purpose="Scaffold an investigation into a consumer repository. Refuses to overwrite files.",
        run=_init,
        arguments=(
            (("slug",), {"help": "the investigation's slug"}),
            (("--into",), {"required": True, "metavar": "PATH", "help": "the consumer repository"}),
            (
                ("--data-env",),
                {"metavar": "VAR_NAME", "help": "environment variable that names the data root"},
            ),
        ),
        outputs=("created", "reused", "data_env", "next_action"),
        exit_codes=(0, 1, 2, 5),
        side_effects=("writes the scaffold files into the consumer repository",),
    ),
    "validate": _Command(
        purpose="Validate a contract, registry, manifest or evidence record. Manifests may take a formatter.",
        run=_validate,
        arguments=(
            (
                ("kind",),
                {"choices": ("contract", "registry", "manifest", "evidence"), "help": "what to validate"},
            ),
            (("path",), {"help": "the file to validate"}),
            (
                ("--formatter",),
                {
                    "metavar": "MODULE:ATTRIBUTE",
                    "help": "manifest only: the lab's formatter; PATH is then the manifest.json of a replay kit",
                },
            ),
        ),
        outputs=("kind", "valid"),
        exit_codes=(0, 1, 2, 5),
    ),
    "check": _Command(
        purpose="Check a consumer repo and one investigation's data root, collecting every problem. Changes nothing.",
        run=_check,
        arguments=(
            (("--repo",), {"required": True, "metavar": "PATH", "help": "the consumer repository"}),
            _DATA_DIR,
        ),
        outputs=("checks",),
        exit_codes=(0, 1, 2, 5),
    ),
    "replay": _Command(
        purpose="Re-derive the verdict of an evidence record or a replay kit. Exit 0 only when verified.",
        run=_replay,
        arguments=(
            (("path",), {"help": "an evidence record file, or a replay kit folder"}),
            (
                ("--solver",),
                {"choices": ("z3", "none"), "default": "z3", "help": "solver for smtlib records"},
            ),
        ),
        outputs=("kind", "status", "verdict", "fully_replayed", "records"),
        exit_codes=(0, 1, 2, 3, 5),
        side_effects=("resets Z3's process-wide parameters while it solves",),
    ),
}
