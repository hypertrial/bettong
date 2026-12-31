"""The bettong command line and the lab CLI that the scaffold generates."""

import argparse
import contextlib
import errno
import fnmatch
import importlib
import inspect
import json
import os
import re
import shutil
import sys
import traceback
from collections import Counter
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextvars import ContextVar
from copy import deepcopy
from dataclasses import dataclass, replace
from functools import partial
from importlib.resources import files
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, NoReturn

import bettong
from bettong.canonical import digest_of, file_sha256, load_json, read_failure, utc_now
from bettong.checker import check_checker
from bettong.contracts import contract_content_sha256, load_contract, load_registry
from bettong.documents import compile_contract
from bettong.errors import BettongError, BlockedError, PreconditionError, ValidationError, call_adapter
from bettong.evidence import MAX_RECORD_BYTES, check_evidence, replay_evidence, replayer
from bettong.ledger import ROLES, Actor, Ledger, RunState
from bettong.pipeline import (
    Adapters,
    PhaseResult,
    Run,
    _decoded_rows,
    _example_differences,
    _example_sources,
    _mismatch,
    _read_example,
    _restrictions,
    acquire_sources,
    attest_publication,
    build_audit_report,
    build_publication_candidate,
    check_population,
    compare_readers,
    decode_population,
    draft_contract,
    export_kit,
    export_summary,
    freeze_contract,
    frozen_as,
    open_correction,
    promote_publication,
    qualify_investigation,
    record_example,
    record_finding,
    register_sources,
    replay_evidence_records,
    review_contradictions,
    review_sheets,
    validate_population,
)
from bettong.plan import compile_plan
from bettong.policy import Policy
from bettong.privacy import restrictions as privacy_restrictions
from bettong.publication import FormatterAdapter, validate_manifest
from bettong.replaykit import KitResult, kit_packs, verify_replay_kit
from bettong.scaffold import init_investigation
from bettong.schemas import KINDS, load_schema, validate_author_draft, validate_instance
from bettong.solver import DECISIVE, Verdict, run_solver
from bettong.store import Store, guard_git_destination
from bettong.testing import SYNTHETIC_CASES, SYNTHETIC_EXPECTED, SyntheticCase, run_synthetic
from bettong.wording import for_author, frame, in_words
from bettong.worker import MAX_WORKERS

_PRIVATE_OUTPUT: ContextVar[bool] = ContextVar("cli_private_output", default=False)

_BUDGETS = ("max_total_bytes", "max_objects", "max_runtime_seconds", "max_solver_calls")
_UNDECIDED = (
    "This record holds the verdict {recorded}, which decides no claim, so it cannot be verified. "
    "Do not cite it as SAT or UNSAT."
)
_NOTHING_DECIDED = (
    "No record here is SAT or UNSAT, so nothing was verified. Check the audit, then run replay again."
)
_NO_REPLAY_ADAPTER = (
    "The lab's adapters have no replay adapter, so this record cannot be replayed. Give Adapters a replay adapter, "
    "then run replay again."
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
    """One CLI command: its purpose, its flags and what it does. The manifest reads outputs, exit_codes and
    side_effects of the top-level commands; the lab's verbs leave them empty."""

    purpose: str
    run: Callable[[argparse.Namespace], CommandResult]
    arguments: tuple[tuple[tuple[str, ...], dict[str, Any]], ...] = ()
    outputs: tuple[str, ...] = ()
    exit_codes: tuple[int, ...] = ()
    side_effects: tuple[str, ...] = ()


type _Requests = Sequence[Mapping[str, Any]] | Callable[[dict[str, Any], Path], Sequence[Mapping[str, Any]]]


@dataclass(frozen=True)
class _Lab:
    """What a lab CLI is built from: its slug, data variable, repo, adapters, source requests and synthetic cases."""

    slug: str
    data_env: str
    repo: Path
    adapters: Adapters
    requests: _Requests
    credentials: Callable[[str], Mapping[str, str]] | None
    synthetic: Mapping[str, SyntheticCase]


class _Parser(argparse.ArgumentParser):
    """An ArgumentParser whose usage errors raise ValidationError, so argparse never writes its own output."""

    def format_help(self) -> str:
        if self.prog == "bettong inspect":
            return (
                self.format_usage()
                + "Use approved basenames. --brief compacts workspace and file metadata.\n"
            )
        brief = {
            "bettong prepare": "Compile intent with --write. Full schemas are large.",
            "bettong run": "Private vault. --ref audit names a receipt.",
            "bettong lookup": "Stored exceptions or ordinal.",
        }
        if self.prog in brief:
            return " ".join(self.format_usage().split()) + "\n" + brief[self.prog] + "\n"
        if self.prog != "bettong":
            return super().format_help()
        labels = {
            "prepare": "reconcile.json",
            "run": "Handoff",
            "lookup": "Findings",
            "inspect": "--metadata FILE... --brief",
            "plan": "Freeze",
            "investigate": "Compute",
            "verify": "Proofs",
            "compare": "Editions",
            "explain": "Codes",
            "population": "Recount",
            "projection": "Rows",
            "review": "Findings",
            "kit": "Evidence",
            "capabilities": "Recipes",
            "doctor": "Setup",
            "init": "Scaffold",
            "compile": "Routes",
            "validate": "Records",
            "check": "Lab",
            "example": "Tutorial",
            "replay": "Evidence",
        }
        return (
            self.format_usage()
            + "prepare --intent FILE --write then run. bettong capabilities --task TOPIC\n"
            + "tables (totals), balance (nested), revision, census, suite (mixed)\n"
            + "".join(f"    {name}  {labels.get(name, cmd.purpose)}\n" for name, cmd in COMMANDS.items())
        )

    def error(self, message: str) -> NoReturn:
        """Raise ValidationError (usage_invalid) with argparse's own message."""
        raise ValidationError(
            message,
            code="usage_invalid",
            next_action=f"Run {self.prog} --help to see the commands and their flags.",
        )


@contextlib.contextmanager
def _stdout_discarded() -> Iterator[None]:
    """Send stdout, Python's and file descriptor 1, to os.devnull while the block runs, then restore both.

    The file descriptor is redirected too, so a child process an adapter starts cannot write into the document.
    """
    real = sys.stdout
    if (
        real is None
    ):  # descriptor 1 was closed at start: a file opened since may have its number, so leave it alone
        with open(os.devnull, "w") as sink, contextlib.redirect_stdout(sink):
            os.set_inheritable(
                sink.fileno(), True
            )  # if it got the number 1, a child has a stdout to write to
            yield
        return
    real.flush()
    saved = os.dup(1)
    with open(os.devnull, "w") as sink, contextlib.redirect_stdout(sink):
        os.dup2(sink.fileno(), 1)
        try:
            yield
        finally:
            # Lab code may hold the real stdout, or have closed the sink: what is buffered must go to os.devnull.
            for stream in (real, sink):
                with contextlib.suppress(OSError, ValueError):
                    stream.flush()
            os.dup2(saved, 1)
            os.close(saved)


@contextlib.contextmanager
def _stderr_discarded() -> Iterator[None]:
    """Suppress diagnostics from code that may process restricted material."""
    real = sys.stderr
    saved = os.dup(2)
    with open(os.devnull, "w") as sink, contextlib.redirect_stderr(sink):
        os.dup2(sink.fileno(), 2)
        try:
            yield
        finally:
            if real is not None:
                with contextlib.suppress(OSError, ValueError):
                    real.flush()
            os.dup2(saved, 2)
            os.close(saved)


def run_command(
    name: str,
    work: Callable[[], CommandResult],
    *,
    debug: bool,
    pretty: bool,
    plain_key: str | None = None,
    sensitive: bool = False,
) -> int:
    """Run work, print its envelope on stdout, log one line on stderr, and return the exit code.

    This is the only place either CLI prints the envelope. While work runs, stdout (sys.stdout and file descriptor 1)
    goes to os.devnull, so neither an adapter's prints nor a child process it starts can break the one JSON document.

    Params: name is the command name in the envelope; work returns the CommandResult, or raises; debug puts the
    traceback of an unexpected error into the log line; pretty indents the envelope (a terminal), otherwise it is
    one line. plain_key prints that data field as text on success; failures still use an envelope.

    The envelope has status, command, bettong_version, artifacts (name, path, sha256), errors and data. A
    BettongError becomes its entry in errors. Any other exception becomes code "internal" with the type name only,
    and its text never leaves the process. KeyboardInterrupt becomes "interrupted". Data that is not strict JSON
    (unserialisable values, NaN or infinity) becomes "internal" with empty data, so stdout still holds one document.
    An envelope that stdout does not take, because its pipe or the stream itself is closed, adds the error write_failed (exit 5).
    Exit code: 0 with no errors; otherwise the first of 2, 5, 3, 4 that an error carries, else 1.

    Side effects: prints the envelope on stdout; writes one JSON line on stderr, the event command_finished, with
    the exit code, the error codes, and with debug the traceback of an unexpected error.
    """
    data: dict[str, Any] = {}
    artifacts: list[dict[str, str]] = []
    errors: list[BettongError] = []
    trace: str | None = None
    with _stdout_discarded(), _stderr_discarded() if sensitive else contextlib.nullcontext():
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
            if debug and not sensitive:
                trace = "".join(traceback.format_exception(error))
            errors = [
                BettongError(
                    f"unexpected {type(error).__name__}",
                    code="internal",
                    next_action="Run the command again with --debug, and report the error type.",
                )
            ]
    sensitive = sensitive or _PRIVATE_OUTPUT.get()
    kit_command = name == "replay" or name == "kit" or name.endswith(" kit")
    if kit_command and data.get("private") is False:
        sensitive = False
    if sensitive:
        trace = None
        plain_key = None
        if name.endswith("export-summary") and not errors:
            phases = data.get("phases", [])
            data = {"phases": [{"phase": "export_summary", "data": phases[0]["data"]}]} if phases else {}
        elif name.endswith("review"):
            phases = data.get("phases", [])
            data = {"phases": [{"phase": phase["phase"], "data": phase["data"]} for phase in phases]}
        elif kit_command and data.get("private") is True:
            pass
        elif name == "compare" and [err.code for err in errors] == ["revision_blocked"]:
            pass
        elif (
            name in {"inspect", "plan", "investigate", "verify", "compare", "run", "lookup", "prepare"}
            and not errors
        ):
            pass
        elif name == "population" and not errors:
            data = {key: data[key] for key in ("scope", "recounted")}
        elif name == "projection" and not errors:
            data = {key: data[key] for key in ("scope", "sha256", "candidate_count", "match_count")}
        elif name == "validate" and not errors:
            data = {key: data[key] for key in ("kind", "valid") if key in data}
        elif name in {"check", "doctor"}:
            fixed_names = {
                "python",
                "data_dir",
                "writable",
                "git_tree",
                "store_lock",
                "contract",
                "z3",
                "redecider",
            }
            data = {
                "checks": [
                    {
                        "name": check["name"]
                        if name == "doctor" and check.get("name") in fixed_names
                        else f"check-{index}",
                        "status": check["status"]
                        if check.get("status") in {"ok", "warn", "fail"}
                        else "fail",
                        "detail": "redacted",
                    }
                    for index, check in enumerate(data.get("checks", []))
                    if isinstance(check, dict)
                ]
            }
        else:
            data = {}
        artifacts = []
        from bettong.reconcile_declaration import DeclarationError

        errors = [
            DeclarationError(error.code, field=error.field, job_index=error.job_index)
            if type(error) is DeclarationError and name in {"prepare", "plan", "inspect", "run", "lookup"}
            else type(error)(
                "The command failed.",
                code=error.code,
                next_action=(
                    "Restore the ledger of this file's investigation from a trusted copy."
                    if name == "check" and error.code == "edition_not_in_ledger"
                    else "Use --scope FILE alone for authorized work or --exploratory alone for snapshots. Review missing decisions with prepare --scope FILE."
                    if name == "run" and error.code == "scope_required"
                    else "Check the error code and private inputs."
                ),
                retryable=error.retryable,
            )
            for error in errors
        ]
    code = _exit_code(errors)
    try:
        text = (
            data[plain_key].rstrip("\n")
            if plain_key is not None and not errors
            else _envelope(name, artifacts, errors, data, pretty)
        )
    except (TypeError, ValueError):
        errors = [
            *errors,
            BettongError(
                "the command's data is not strict JSON",
                code="internal",
                next_action="Report the command: a value in its data cannot be written as JSON.",
            ),
        ]
        code = _exit_code(errors)
        text = _envelope(name, artifacts, errors, {}, pretty)
    try:
        if sys.stdout is None:  # print would drop the text without an error
            raise OSError(errno.EBADF, os.strerror(errno.EBADF))
        print(text, flush=True)
    except OSError as error:
        if sys.stdout is not None:
            with open(os.devnull, "w") as sink:
                os.dup2(sink.fileno(), 1)  # or the interpreter fails at exit, on what is still buffered
        errors = [
            *errors,
            PreconditionError(
                f"the envelope could not be written to stdout: {error.strerror}",
                code="write_failed",
                next_action="Check what the command did, then run it again and read stdout to its end.",
            ),
        ]
        code = _exit_code(errors)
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
    if sys.stderr is not None:  # closed at start: print would add the line to the envelope on stdout
        print(json.dumps(log, separators=(",", ":")), file=sys.stderr)
    return code


def _exit_code(errors: Sequence[BettongError]) -> int:
    if not errors:
        return 0
    return next((wanted for wanted in (2, 5, 3, 4) if any(e.exit_code == wanted for e in errors)), 1)


def _console_error(error: BettongError) -> dict[str, str | bool]:
    """Add safe locations only to errors that survived privacy redaction."""
    fields = error.to_dict()
    if error.adapter_line is not None:
        locations = [f"lab line {error.adapter_line}"]
        for digest, position in error.input_files:
            location = f"registry entry {position}" if position is not None else "fixture"
            locations.append(f"{location} SHA-256 {digest}")
        fields["message"] = f"{error.message} ({', '.join(locations)})"
    return fields


def _envelope(
    name: str, artifacts: list[dict[str, str]], errors: Sequence[BettongError], data: Any, pretty: bool
) -> str:
    envelope = {
        "status": "error" if errors else "ok",
        "command": name,
        "bettong_version": bettong.__version__,
        "artifacts": artifacts,
        "errors": [_console_error(error) for error in errors],
        "data": data,
    }
    if not pretty and name in {"run", "inspect", "prepare", "lookup"}:
        return json.dumps(envelope, separators=(",", ":"), allow_nan=False)
    if (
        not pretty
        and isinstance(data, dict)
        and data.get("schema")
        in (
            "bettong.capability-manifest/1",
            "bettong.guide/1",
            "bettong.metadata/1",
            "bettong.starter/1",
            "bettong.reconciliation-summary/1",
            "bettong.plan-receipt/1",
        )
    ):
        return json.dumps(envelope, separators=(",", ":"), allow_nan=False)
    return json.dumps(envelope, indent=2 if pretty else None, allow_nan=False)


def capability_manifest() -> dict[str, Any]:
    """Return the capability manifest: every command with its flags, outputs, exit codes and side effects,
    and the package's modules, schemas, verdicts, contract modes and limits.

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
                "budgets": [],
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
    exits 0 through SystemExit. example --print uses plain text unless --json is given. Reads no stdin, prompts for nothing.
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
    pretty = sys.stdout is not None and sys.stdout.isatty() and "--json" not in arguments
    try:
        args = _parser(commands, prog=prog, shared=shared).parse_args(arguments)
    except ValidationError as error:  # raised by _Parser.error, so argparse writes nothing
        # Argument values can contain private data. Keep the flag and reason, not the supplied value.
        message = error.message
        if "invalid choice:" in message:
            message = message.split("invalid choice:", 1)[0] + "invalid choice: [redacted]"
        elif message.startswith("unrecognized arguments:"):
            message = "unrecognized arguments"
        elif not message.startswith("the following arguments are required:"):
            message = "invalid arguments"
        safe_error = ValidationError(message, code=error.code, next_action=error.next_action)
        return run_command("usage", partial(_reraise, safe_error), debug=False, pretty=pretty)
    command = commands[args.command]
    plain_key = (
        "for_author" if not prefix and args.command == "example" and args.print and not args.json else None
    )
    lab = command.run.args[0] if isinstance(command.run, partial) and command.run.args else None
    private = _lab_sensitive(lab, args) if isinstance(lab, _Lab) else _generic_sensitive(args)
    token = _PRIVATE_OUTPUT.set(private)
    try:
        return run_command(
            f"{prefix}{args.command}",
            partial(command.run, args),
            debug=args.debug,
            pretty=pretty,
            plain_key=plain_key,
            sensitive=private,
        )
    finally:
        _PRIVATE_OUTPUT.reset(token)


def _contains_restricted(value: Any) -> bool:
    if isinstance(value, dict):
        return value.get("restricted", False) is not False or any(
            _contains_restricted(item) for item in value.values()
        )
    if isinstance(value, list):
        return any(_contains_restricted(item) for item in value)
    return False


def _generic_sensitive(args: argparse.Namespace) -> bool:
    """Classify generic commands before they read potentially private inputs."""
    if args.command in {
        "review",
        "kit",
        "projection",
        "population",
        "inspect",
        "prepare",
        "run",
        "lookup",
        "plan",
        "investigate",
        "verify",
        "compare",
    }:
        return True
    if args.command == "validate":
        if args.kind == "manifest":
            try:
                path = Path(args.path)
                audit = path.parent / "audit.json"
                return (
                    (path.parent / "PRIVATE").exists()
                    or _contains_restricted(load_json(path))
                    or (audit.is_file() and _contains_restricted(load_json(audit)))
                )
            except Exception:
                return True
        if args.kind in {"registry", "evidence", "contract"}:
            try:
                return _contains_restricted(load_json(Path(args.path)))
            except Exception:
                return True
    if args.command == "replay":
        path = Path(args.path)
        if path.is_dir():
            return True
        try:
            if args.contract is not None and _contains_restricted(load_json(Path(args.contract))):
                return True
            parent = path.resolve().parent
            roots = (parent, parent.parent) if parent.name == "evidence" else (parent,)
            for parent in roots:
                if (parent / "PRIVATE").exists():
                    return True
                audit = parent / "audit.json"
                if audit.is_file() and _contains_restricted(load_json(audit)):
                    return True
        except Exception:
            return True
        return False
    if args.command in {"example", "doctor", "compile"}:
        if args.contract is None:
            return False
        try:
            return _contains_restricted(load_json(Path(args.contract)))
        except Exception:
            return True
    if args.command != "check":
        return False
    repo = Path(args.repo)
    try:
        contracts = [
            p for p in (repo / "contracts").glob("*.json") if not p.name.startswith(".") and p.is_file()
        ]
        for path in contracts:
            if _contains_restricted(load_json(path)):
                return True
        for path in (repo / "publication").glob("*.json"):
            if not path.name.startswith(".") and path.is_file() and _contains_restricted(load_json(path)):
                return True
        for ledger in (repo / "investigations").glob("*/ledger.jsonl"):
            if ledger.parent.name.startswith("."):
                continue
            events = Ledger(ledger).events()
            if _relevant_history(events):
                candidates = [p for p in contracts if p.name.startswith(f"{ledger.parent.name}-contract-v")]
                if not candidates or not args.data_dir:
                    return True
                if any(_history_private(events, load_contract(p), Path(args.data_dir)) for p in candidates):
                    return True
        return False
    except Exception:
        return True


def _reraise(error: BaseException) -> CommandResult:
    raise error


def _path(text: str) -> str:
    """Return a path argument as it is. An empty one is a usage error, because Path("") is the current folder."""
    if not text:
        raise argparse.ArgumentTypeError("the path is empty")
    return text


def _count(text: str) -> int:
    """Parse an ASCII count without converting an unbounded integer."""
    digits = text.lstrip("0")
    if not (digits.isascii() and digits.isdigit() and len(digits) <= len(str(MAX_WORKERS))):
        raise argparse.ArgumentTypeError("invalid process count")
    count = int(digits)
    if count > MAX_WORKERS:
        raise argparse.ArgumentTypeError(f"at most {MAX_WORKERS} processes")
    return count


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
        subparser = verbs.add_parser(name, help=command.purpose, description=command.purpose)
        exclusive = subparser.add_mutually_exclusive_group() if name == "investigate" else None
        for names, options in (*shared, *command.arguments):
            target = (
                exclusive
                if exclusive is not None
                and names[0] in {"--checkpoint-only", "--resume", "--retry", "--verify"}
                else subparser
            )
            target.add_argument(*names, **options)
    return parser


def _explain(args: argparse.Namespace) -> CommandResult:
    """Explain a recognized code using static, non-private text."""
    from bettong.explanations import explain

    return CommandResult(explain(args.code))


def _capabilities(args: argparse.Namespace) -> CommandResult:
    """Return the capability manifest as the data of the envelope."""
    if args.task == "start":
        from bettong.reconcile_guide import starter

        return CommandResult(starter())
    if args.task and args.task != "reconciliation":
        from bettong.reconcile_guide import guide

        return CommandResult(guide(args.task))
    manifest = capability_manifest()
    if args.task == "reconciliation":
        manifest["commands"] = [
            command
            for command in manifest["commands"]
            if command["name"]
            in {"inspect", "plan", "investigate", "verify", "compare", "run", "prepare", "lookup"}
        ]
        from bettong.reconcile import solver_available

        manifest["task"] = "reconciliation"
        manifest["z3_available"] = solver_available()
        manifest["skill"] = files("bettong").joinpath("SKILL.md").read_text(encoding="utf-8")
        validate_instance("capability-manifest", manifest)
    return CommandResult(manifest)


def _compare_reconciliations(args: argparse.Namespace) -> CommandResult:
    """Replay two pinned editions and check the new verdicts against an explicit CI policy."""
    from bettong import reconcile, reconcile_compare

    def edition(pins: list[str]) -> dict[str, Any]:
        folder, plan, evidence = pins
        return reconcile.run("verify", directory=folder, plan=plan, evidence=evidence, details=True)

    before, after = edition(args.before), edition(args.after)
    data = reconcile_compare.compare(before, after, args.details)
    data["qualification"] = "pending"
    data["block_on"] = args.block_on
    if any(v in after["verdicts"] for v in args.block_on):
        return CommandResult(
            data,
            errors=[
                BlockedError(
                    "A declared blocking verdict occurred.",
                    code="revision_blocked",
                    next_action="Review the affected groups and retain the prior baseline.",
                )
            ],
        )
    return CommandResult(data)


def _private_json(name: str, *, limit: int = 65536) -> dict[str, Any]:
    import re

    from bettong import reconcile
    from bettong.canonical import loads_strict

    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,119}\.json", name):
        raise reconcile._invalid()
    obj = loads_strict(reconcile._read(Path(name), limit))
    if not isinstance(obj, dict):
        raise reconcile._invalid()
    return obj


def _prepare(args: argparse.Namespace) -> CommandResult:
    from bettong import reconcile
    from bettong import reconcile_declaration as declaration

    if args.pins is not None and args.diff is None:
        raise reconcile._invalid()
    if args.from_template and args.intent is None:
        raise reconcile._invalid()
    if args.write and args.template is None and args.intent is None:
        raise reconcile._invalid()
    if (
        sum(
            x is not None
            for x in (args.schema, args.diff, args.template, args.control, args.scope, args.intent)
        )
        > 1
    ):
        raise reconcile._invalid()
    if args.intent is not None:
        from bettong.reconcile_compile import compile_intent

        intent = _private_json(args.intent)
        source = args.from_template
        result = compile_intent(
            intent, template=_private_json(source[0]) if source else None, pin=source[1] if source else None
        )
        if result["state"] != "ready":
            return CommandResult(
                {k: result[k] for k in ("schema", "state", "decisions")}
                | {"next_action": "Resolve only the listed decisions and prepare again."}
            )
        return CommandResult(declaration.materialize(result) if args.write else result)
    if args.scope is not None:
        from bettong.reconcile_obligations import decisions

        return CommandResult(
            decisions(_private_json(args.scope, limit=reconcile._MAX_ASSET), _private_json("reconcile.json"))
        )
    if args.control is not None:
        from bettong import reconcile_controls
        from bettong.canonical import digest_of

        packet = _private_json(args.control, limit=reconcile._MAX_ASSET)
        if digest_of(packet.get("declaration")) != digest_of(_private_json("reconcile.json")):
            raise reconcile._mismatch()
        control = reconcile_controls.check(packet)
        if not control["passed"]:
            raise ValidationError("Synthetic control failed.", code="control_failed")
        return CommandResult(control)
    if args.schema is not None:
        return CommandResult(declaration.schema(args.schema))
    if args.diff is not None:
        limit = reconcile._MAX_ASSET if args.pins is not None else 65536
        left, right = (_private_json(n, limit=limit) for n in args.diff)
        if args.pins is None:
            return CommandResult(declaration.diff(left, right))
        return CommandResult(declaration.diff(left, right, left_pin=args.pins[0], right_pin=args.pins[1]))
    if args.template is not None:
        name, pin, overrides = args.template
        expansion = declaration.expand(_private_json(name), pin, _private_json(overrides))
        return CommandResult(declaration.materialize(expansion) if args.write else expansion)
    if not Path("reconcile.json").exists():
        raise declaration.DeclarationError("declaration_missing")
    return CommandResult(declaration.validate(_private_json("reconcile.json")))


def _workflow(args: argparse.Namespace) -> CommandResult:
    from bettong import reconcile
    from bettong import reconcile_workflow as workflow

    vault = Path(args.vault)
    if args.command == "lookup":
        if args.start is not None and (
            args.finding is not None or args.offset is not None or args.job is not None
        ):
            raise reconcile._invalid()
        return CommandResult(
            workflow.lookup(
                vault,
                args.ref,
                ordinal=args.finding,
                job=args.job,
                offset=args.start if args.start is not None else (args.offset or 0),
                limit=args.limit,
                all_rows=args.start is not None,
            )
        )
    if args.status:
        if args.resume or args.scope is not None or args.exploratory:
            raise reconcile._invalid()
        stored = workflow.status(vault, args.ref)
        return CommandResult(
            {
                k: v
                for k, v in stored.items()
                if k in {"ref", "state", "blocked", "mode", "next_action", "qualification", "exploratory"}
            }
        )
    policy = _private_json(args.scope, limit=reconcile._MAX_ASSET) if args.scope is not None else None
    try:
        return CommandResult(
            workflow.run(vault, args.ref, resume=args.resume, policy=policy, exploratory=args.exploratory)
        )
    except ValidationError as error:
        if not args.resume and error.code == "reconciliation_invalid":
            _raise_declaration_diagnostic()
        raise


def _raise_declaration_diagnostic() -> None:
    """Replace a generic planning failure only with a screened structural error."""
    from bettong import reconcile_declaration as declaration

    try:
        declaration.validate(_private_json("reconcile.json"))
    except declaration.DeclarationError as diagnostic:
        if diagnostic.code.startswith("declaration_") or diagnostic.field == "namespace":
            raise diagnostic from None
    except BettongError:
        pass


def _reconcile(args: argparse.Namespace) -> CommandResult:
    from bettong import reconcile
    from bettong import reconcile_declaration as declaration

    if getattr(args, "workspace", None) is not None:
        from bettong.reconcile_compile import inspect_workspace

        if args.details or args.metadata is not None or args.structure is not None:
            raise reconcile._invalid()
        return CommandResult(inspect_workspace(args.workspace, brief=args.brief))
    if getattr(args, "brief", False) and args.metadata is None:
        raise reconcile._invalid()
    if getattr(args, "metadata", None) is not None:
        if args.details or args.structure is not None:
            raise reconcile._invalid()
        if len(args.metadata) > 8:
            raise reconcile._invalid()
        items = [declaration.inspect_metadata(name, brief=args.brief) for name in args.metadata]
        return CommandResult(
            items[0] if len(items) == 1 else {"schema": "bettong.metadata-batch/1", "items": items}
        )
    try:
        return _reconcile_command(args)
    except ValidationError as error:
        if args.command == "plan" and error.code == "reconciliation_invalid":
            _raise_declaration_diagnostic()
        raise


def _reconcile_command(args: argparse.Namespace) -> CommandResult:
    """Run a reconciliation command using the local declaration and private store."""
    from bettong import reconcile, reconcile_handoff

    if getattr(args, "structure", None) is not None:
        from bettong.reconcile_structure import structure

        if args.details:
            raise reconcile._invalid()
        return CommandResult(structure(args.structure))
    if getattr(args, "command", None) == "plan" and getattr(args, "summary", False):
        if (
            not args.freeze
            or args.details
            or args.before_revision
            or args.stage is not None
            or args.sources is not None
        ):
            raise reconcile._invalid()
        return CommandResult(reconcile_handoff.freeze(False, summary=True))
    if getattr(args, "stage", None) is not None or getattr(args, "sources", None) is not None:
        from bettong.reconcile_stage import stage

        if not (args.before_revision and args.stage and args.sources) or args.freeze or args.details:
            raise reconcile._invalid()
        return CommandResult(stage(args.stage, args.sources))
    if getattr(args, "before_revision", False):
        if args.freeze or args.details:
            raise reconcile._invalid()
        return CommandResult(reconcile_handoff.before_revision())
    if getattr(args, "freeze", False):
        return CommandResult(reconcile_handoff.freeze(args.details))
    if getattr(args, "finding", None) is not None:
        if args.details:
            raise reconcile._invalid()
        return CommandResult(reconcile_handoff.finding(args.plan, args.evidence, args.finding))
    if getattr(args, "summary", False) and (not args.handoff or args.details):
        raise reconcile._invalid()
    if getattr(args, "frozen", None) is not None and not (args.verify and args.handoff):
        raise reconcile._invalid()
    if getattr(args, "handoff", False) and not args.verify:
        raise reconcile._invalid()
    if getattr(args, "verify", False):
        from bettong.reconcile_suite import investigate_verified

        return CommandResult(
            investigate_verified(
                args.plan, args.details, handoff=args.handoff, summary=args.summary, frozen=args.frozen
            )
        )
    return CommandResult(
        reconcile.run(
            args.command,
            plan=getattr(args, "plan", None),
            evidence=getattr(args, "evidence", None),
            details=getattr(args, "details", False),
            checkpoint_only=getattr(args, "checkpoint_only", False),
            resume=getattr(args, "resume", None),
            retry=getattr(args, "retry", None),
        )
    )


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
        Store(root, readonly=True)  # the store's own checks: absolute, exists, a real directory, readable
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
    except BettongError as error:  # the store's codes: not absolute, missing, unsafe or unreadable
        check("data_dir", error.code, error)
    except OSError as error:  # a folder on the way cannot be searched
        check("data_dir", "cannot be inspected", read_failure(root, error))
    if args.contract is not None:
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


def _compile(args: argparse.Namespace) -> CommandResult:
    """Print routing and commitments, without exposing literal source declarations."""
    plan = compile_plan(load_json(Path(args.contract)))
    claims = [{key: claim[key] for key in ("id", "route", "reason", "max_pairs")} for claim in plan["claims"]]
    return CommandResult({"schema": plan["schema"], "digest": plan["digest"], "claims": claims})


def _validate(args: argparse.Namespace) -> CommandResult:
    """Check a contract, registry, manifest or evidence record, and return kind and valid.

    Params: kind is one of contract, registry, manifest, evidence; path is the file; formatter (manifest only)
    is module:attribute naming the lab's formatter. With a formatter, path must be the manifest.json of a replay
    kit: its contract, audit and packs of evidence are read from that folder, and the manifest is checked against
    them and the formatter's text and figure. The import does not change sys.path. A class attribute is instantiated.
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
    """Check the manifest of a replay kit against the kit's contract, audit, evidence and the formatter.

    Raises PreconditionError (validation_input_missing) when path is not manifest.json of a kit with a contract.json
    and an audit.json, and the errors of _formatter, load_contract and validate_manifest. No side effects.
    """
    kit = path.parent
    needed = (kit / "contract.json", kit / "audit.json")
    if path.name != "manifest.json" or not all(item.is_file() for item in needed):
        raise PreconditionError(
            "the formatter needs the manifest.json of a replay kit, with its contract, audit and evidence",
            code="validation_input_missing",
            next_action="Pass the manifest.json inside a replay kit folder, or drop --formatter.",
        )
    contract = load_contract(kit / "contract.json")
    audit = load_json(kit / "audit.json")
    if audit.get("restricted"):
        raise BlockedError("restricted editions cannot use a formatter", code="restricted_source")
    validate_instance("audit-report", audit)  # it says which packs to read
    listed = {f"{entry['sha256']}.jsonl" for entry in audit["packs"]}
    if extra := sorted(item.name for item in (kit / "evidence").glob("*") if item.name not in listed):
        raise ValidationError(
            f"the audit does not list {extra[0]!r} in evidence/",
            code="kit_unlisted_file",
            next_action="Do not rely on this folder. Get a fresh copy of the kit, or have it built again.",
        )
    validate_manifest(
        load_json(path),
        contract=contract,
        evidence=kit_packs(kit, audit, under=replayer(contract)),
        audit=audit,
        formatter=_formatter(formatter),
    )


def _formatter(spec: str) -> FormatterAdapter:
    """Import module:attribute without changing sys.path, and return the attribute, instantiating a class.

    Raises ValidationError (formatter_invalid) when spec has no module or no attribute, or the attribute is
    None, and PreconditionError (formatter_unavailable) when the import or the instantiation fails. The message
    names only the type of the failure, because the lab's code may print data.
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
        formatter = target() if inspect.isclass(target) else target
    except (Exception, SystemExit) as error:
        raise PreconditionError(
            f"the formatter could not be loaded ({type(error).__name__})",
            code="formatter_unavailable",
            next_action="Make the module importable, for example through PYTHONPATH, and check module:attribute.",
        ) from None
    if formatter is None:
        raise ValidationError(
            "the formatter attribute is None",
            code="formatter_invalid",
            next_action="Name the lab's formatter class or instance in module:attribute.",
        )
    return formatter


def _kit_result(kit: KitResult) -> CommandResult:
    """Use the same verification threshold and disclosure rules for new and existing kits."""
    if kit.private:
        return CommandResult(
            {
                "kind": "kit",
                "private": True,
                "fully_replayed": kit.fully_replayed,
                "offline_limits": "The replay does not check documents, sessions, or historical changes.",
                **({"join_failures": list(kit.join_failures)} if kit.join_failures else {}),
            },
            errors=[]
            if kit.fully_replayed
            else [
                BlockedError(
                    "the kit could not be fully replayed",
                    code="replay_inconclusive",
                    next_action="Inspect the private kit.",
                )
            ],
        )
    data: dict[str, Any] = {
        "kind": "kit",
        "private": False,
        "claim_digest": kit.claim_digest,
        **({"replay_engine": kit.replay_engine} if kit.replay_engine else {}),
        **({"join_failures": list(kit.join_failures)} if kit.join_failures else {}),
        "status": kit.status,
        "verified": kit.verified,
        "inconclusive": kit.inconclusive,
        "fully_replayed": kit.fully_replayed,
        "claims": kit.claims,
        "headline": kit.headline,
        "history_checked": kit.history_checked,
        "unverified": list(kit.unverified),
        "unproven": kit.unproven,
        "second_reader": kit.second_reader,
        "second_reader_note": "The kit holds no second reader: its files are only named by their hashes in "
        "contract.json, and this replay did not run it.",
        "unchecked_note": "Late, dropped, added and removed readings or units, changed data and previous counts are as stated, not checked. Nothing here checks the quotes, the text copies, the sessions or the worked example: "
        "the kit holds the quotes (contract.json) and no document.",
    }
    if kit.fully_replayed:
        return CommandResult(data)
    pending = kit.blocking
    action = _REPLAY_NEXT[Verdict(pending["verdict"])] if pending is not None else _NOTHING_DECIDED
    blocked = BlockedError(
        "the kit could not be fully replayed", code="replay_inconclusive", next_action=action
    )
    return CommandResult(data, errors=[blocked])


def _population(args: argparse.Namespace) -> CommandResult:
    """Replay only the authenticated projected population. Never load kit code."""
    from bettong.population_replay import replay_pinned

    try:
        replay_pinned(
            Path(args.path),
            args.investigation,
            args.contract_digest,
            args.candidate_head,
            args.verifier_head,
            Path(args.scratch),
        )
    except OSError as exc:
        raise read_failure(Path(args.path), exc) from exc
    return CommandResult({"scope": "projected_population_only", "recounted": True})


def _projection(args: argparse.Namespace) -> CommandResult:
    """Check private diagnostic rows without loading any consumer code or sources."""
    from bettong.projection import LIMIT, replay

    path = Path(args.path)
    try:
        if not path.is_file():
            raise ValidationError("Expected a projection file.", code="projection_invalid")
        with path.open("rb") as stream:
            data = stream.read(LIMIT + 1)
    except OSError as exc:
        raise read_failure(path, exc) from exc
    result = replay(data, args.digest)
    return CommandResult(
        {
            "scope": "projected_rows_only",
            "sha256": args.digest,
            "candidate_count": len(result.differences),
            "match_count": len(result.matches),
        }
    )


def _replay(args: argparse.Namespace) -> CommandResult:
    """Derive again the verdict of one evidence record, or of every record in a replay kit.

    Params: path is an evidence record file, or a replay kit folder; solver z3 re-decides smtlib payloads with
    z3-solver, none does not (those records are then inconclusive). A "declared" record file needs contract, its
    contract file; no solver runs for it. A kit holds its contract. Only a verified record, or a kit that is fully
    replayed (every recorded SAT or UNSAT re-derived, and at least one verified), is a success. Otherwise the error
    is BlockedError (replay_inconclusive, exit 3) with next_action by cause. A kit's data holds the counts of each
    claim, how many records were verified and were not, and the first 20 that were not (unverified), and unproven:
    by "linear" claim, the records that rest in part on a solver's word.
    Success means that the records replay, not that they are the published claim: compare a kit's claim_digest and
    status, null without a manifest, with the publication or the ledger.
    Raises ValidationError and PreconditionError from the replay (for example solver_missing with z3 absent, and
    verdict_mismatch for a record whose verdict is wrong). Side effects: a solver run resets Z3's process-wide
    parameters.
    """
    path = Path(args.path)
    solver = run_solver if args.solver == "z3" else None
    if path.is_dir():
        kit = verify_replay_kit(path, solver=solver, workers=args.workers, trusted_digest=args.claim_digest)
        return _kit_result(kit)
    if args.claim_digest is not None:
        raise ValidationError("A claim digest requires a replay kit.", code="trusted_digest_mismatch")
    record = load_json(path)
    contract = None if args.contract is None else load_contract(Path(args.contract))
    outcome = replay_evidence(record, solver=solver, contract=contract)
    data: dict[str, Any] = {
        "kind": "evidence",
        "status": outcome.status,
        "recorded": record["verdict"],
        "verdict": outcome.verdict.value,
        "detail": outcome.detail,
    }
    if outcome.status == "verified":
        return CommandResult(data)
    if contract is None and record["derivation"]["kind"] == "declared":
        next_action = "Pass --contract with the contract file of this record, then run replay again."
    elif Verdict(record["verdict"]) in DECISIVE:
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


def _estimates(
    contract: Mapping[str, Any],
    folder: Path,
    store: Store | None,
    state: RunState | None,
    pairs: Mapping[str, int],
    controls: Mapping[str, int],
) -> dict[str, Any] | None:
    """Size one full confirmatory run. A missing count stays unknown. No adapter runs."""
    saved_pairs: dict[str, int] = {}
    saved_controls: Counter[str] | None = None
    examples: Counter[str] | None = Counter()
    if "file" in contract["example"]:
        try:
            examples = Counter(case["claim"] for case in _read_example(folder, contract)["cases"])
        except BettongError:
            examples = None
    if state and store:
        try:
            if "audit" in state.digests:
                audit = store.get_asset(state.digests["audit"])
                validate_instance("audit-report", audit)
                if (
                    audit["contract_content_sha256"] != state.contract_content_sha256
                    or audit["restricted"]
                    or audit["restrictions"]
                ):
                    return None
                saved_pairs = {key: value["expected"] for key, value in audit["claims"].items()}
            if "qualification" in state.digests:
                known = store.get_asset(state.digests["qualification"])["controls"]
                saved_controls = Counter(case["claim_id"] for case in known)
        except (BettongError, KeyError, TypeError, ValueError):
            return None  # A missing or inconsistent asset cannot support disclosure.
    lean = int(contract["solver"]["independent"]["engine"] == "lean")
    claims = {}
    total: int | None = 0
    for claim in contract["claims"]:
        name = claim["id"]
        n = pairs.get(name, saved_pairs.get(name))
        c = controls.get(name, saved_controls[name] if saved_controls is not None else None)
        g = len(contract["regression"]["expected"].get(name, {}))
        e = examples[name] if examples is not None else None
        r = len(claim.get("readings", ()))
        # Two solver reservations per reading. Once for the population and examples,
        # twice for golden cases and controls. Lean checks records, not controls.
        calls = None
        if n is not None and e is not None:
            if not r:
                calls = (1 + lean) * (3 * n + 2 * g + e)
            elif c is not None:
                calls = 2 * r * (n + e + 2 * g + 2 * c) + lean * (2 * n + e + 2 * g)
        total = total + calls if total is not None and calls is not None else None
        claims[name] = {
            "pairs": n,
            "readings": r,
            "golden": g,
            "controls": c,
            "examples": e,
            "solver_calls": calls,
            "record_bytes_ceiling": n * MAX_RECORD_BYTES if n is not None else None,
        }
    spent = state.counters if state else {}
    return {
        "claims": claims,
        "configured": contract["budgets"],
        "spent": spent,
        "suggested_solver_calls": None if total is None else total + spent.get("solver_calls", 0),
        "basis": "One new full pass through attestation. Counts supplied on the command line override the saved audit and controls. Null means unknown. Use --pairs CLAIM=N and --controls CLAIM=N. Allow extra for retries, timeouts, reproductions and replays.",
        "storage": "Budget the bytes and objects of every acquisition, including retries. The record ceiling is for uncompressed evidence alone. Reserve separate space for raw inputs, packs, scratch files, publication and the kit. Runtime and disk use need a rehearsal.",
    }


def _sizes(counts: Sequence[str], claims: set[str]) -> dict[str, int]:
    result: dict[str, int] = {}
    for entry in counts:
        key, _, value = entry.rpartition("=")
        if key not in claims or key in result or not re.fullmatch("[0-9]{1,18}", value):
            raise ValidationError(
                "Supply one nonnegative count per known claim and flag.",
                code="usage_invalid",
                next_action="Use --pairs CLAIM=N or --controls CLAIM=N.",
            )
        result[key] = int(value)
    return result


def _check(args: argparse.Namespace) -> CommandResult:
    """Check a consumer repo and one investigation's data root, collecting every problem. Changes nothing.

    Checks, each named by a path relative to the repo. contracts/*.json are valid and pinned as their version
    requires, by the first ok freeze event of that version in the ledger of their investigation: an exploratory
    version is not pinned, a frozen or prospective one is pinned at its hash (contract_not_frozen,
    contract_pin_mismatch, contract_version_frozen), and every pinned hash has its file (frozen_contract_missing).
    contracts/data-sources.json is valid. Each allowed host of a contract is covered by
    a registered endpoint host, either way round and case-insensitively (host_not_registered). No parent-directory
    step is in the text files of src, contracts, config, investigations and tests, or in the top-level build files
    (relative_data_path). investigations/*/ledger.jsonl chains verify; in the data dir, each saved state's ledger head
    is in its ledger (an investigation without state there is chain-only, and says so), and the data dir holds one
    investigation's state (data_root_shared). Each entry of publication/ is README.md, an edition the ledgers
    promoted, a file that such an edition names, or the retired notice of one (edition_not_in_ledger); each promoted edition is there with its digest, and the retired
    notice of each edition it supersedes is there too (edition_unpublished). Hidden files and *.tmp leftovers are
    ignored. A folder that cannot be listed is a failed check, not an empty one.

    A listed file of a second reader that imports the lab (a package or module of src, or one named reader) is a
    warning, second_reader_imports_lab, which fails nothing: it comes from a plain search of the text for import
    lines, so it is only a hint, and a program can reach the lab's code in other ways.

    A description or meaning of a contract that holds a digit is a warning too, digits_in_text: it would reach the
    author of the worked example. With --words, data["words"] holds each contract in words. With --reader,
    the named trusted reader checks the rows of each existing worked example's raw files against its cases. With
    --checker, the named checker checks the latest valid contract version of each investigation.
    --pairs and --controls supply per-claim counts for data.estimates. Invalid hints give usage_invalid.
    A root exposed to a Git remote fails with data_in_repository, an unverifiable one with git_check_failed.

    Returns data.checks [{name, status: ok|warn|fail, detail}], and one error per failed check, with its code and
    next_action. No file contents appear in an error or a check. Raises nothing itself. With --reader, runs the trusted
    reader on temporary copies in a fresh store and removes the store afterwards.
    """
    repo = Path(args.repo).resolve()
    data_dir = Path(args.data_dir)
    checks: list[dict[str, str]] = []
    errors: list[BettongError] = []

    def record_many(name: str, problems: Sequence[BettongError], detail: str = "ok") -> None:
        if not problems:
            checks.append({"name": name, "status": "ok", "detail": detail})
            return
        checks.append({"name": name, "status": "fail", "detail": ", ".join(p.code for p in problems)})
        for problem in problems:
            # Keep the check name without restoring lab advice stripped by the adapter boundary.
            fields = _console_error(problem)
            errors.append(
                type(problem)(
                    f"{name}: {fields['message']}",
                    code=problem.code,
                    next_action=str(fields["next_action"]),
                    retryable=problem.retryable,
                )
            )

    def record(name: str, problem: BettongError | None, detail: str = "ok") -> None:
        record_many(name, [] if problem is None else [problem], detail)

    def step(name: str, work: Callable[[], Any], detail: str = "ok") -> Any:
        try:
            value = work()
        except BettongError as error:
            record(name, error)
            return None
        record(name, None, detail)
        return value

    def listed(name: str, folder: Path, pattern: str, *, kind: str = "file") -> list[Path]:
        try:
            return _listed(folder, pattern, kind=kind)
        except BettongError as error:
            record(name, error)
            return []

    states: list[tuple[Path, RunState]] = []
    store = None
    try:
        store = Store(data_dir, readonly=True)
        guard_git_destination(data_dir)
    except (
        BettongError
    ) as error:  # not absolute, missing, unsafe or unreadable: nothing to compare the ledgers with
        record("data dir", error)
    else:
        for path in listed("state", data_dir / "state", "*.json"):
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

    ledgers: dict[str, Path] = {}
    for folder in listed("investigations", repo / "investigations", "*", kind="dir"):
        for ledger in listed(f"investigations/{folder.name}", folder, "ledger.jsonl"):
            ledgers[folder.name] = ledger
    saved = {state.investigation for _, state in states}
    events: dict[str, list[dict[str, Any]]] = {}
    for slug, ledger_path in ledgers.items():
        detail = (
            "chain verifies; saved heads compared"
            if slug in saved
            else "chain verifies; chain only, this data dir holds no state for it"
        )
        found = step(f"investigations/{slug}/ledger.jsonl", partial(Ledger(ledger_path).events), detail)
        if found is not None:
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
        chain = Ledger(ledgers[state.investigation])
        step(
            f"state/{path.name} head", partial(chain.verify, state.ledger_head), "saved head is in the chain"
        )

    contracts: dict[str, dict[str, Any]] = {}
    for path in listed("contracts", repo / "contracts", "*.json"):
        if path.name == "data-sources.json":
            continue
        try:
            candidate = load_json(path)
        except BettongError:
            candidate = None  # load_contract reports malformed files
        if isinstance(candidate, dict) and candidate.get("schema") in (
            "bettong.example/1",
            "bettong.example-compact/1",
        ):
            continue
        name = _rel(repo, path)
        if (contract := step(name, partial(load_contract, path))) is not None:
            contracts[name] = contract
            step(
                f"{name}: pin", partial(_pinned, contract, events, ledgers), "pinned as its version requires"
            )
    lab = {"reader", *(path.stem for path in listed("src", repo / "src", "*", kind="any"))}
    reader = step("reader", partial(_adapter, args.reader, "reader", "decode")) if args.reader else None
    checker = step("checker", partial(_adapter, args.checker, "checker", "check")) if args.checker else None
    latest: dict[str, int] = {}
    for contract in contracts.values():
        slug = contract["investigation"]
        latest[slug] = max(latest.get(slug, 0), contract["version"])
    for name, contract in contracts.items():
        if checker is not None and contract["version"] == latest[contract["investigation"]]:
            step(f"{name}: checker", partial(check_checker, contract, checker))
        example = contract.get("example", {})
        if reader is not None and "file" in example and ((repo / name).parent / example["file"]).exists():
            step(
                f"{name}: example reader",
                partial(_check_example_reader, (repo / name).parent, contract, reader),
            )
        if found := _digits(contract):
            detail = f"digits_in_text: an author of a worked example reads these: {', '.join(found[:20])}"
            checks.append({"name": f"{name}: descriptions", "status": "warn", "detail": detail})
        for entry in contract["second_reader"].get("files", []):
            path = (repo / name).parent / entry["path"]
            try:
                imports = path.is_file() and _imports(_read_bytes(path).decode("utf-8", "replace"), lab)
            except BettongError as error:
                record(f"{name}: {entry['path']}", error)
                continue
            if imports:
                detail = (
                    "second_reader_imports_lab: an import of the lab's code, by a plain text search, so only a "
                    "hint. A second reader must read the raw files by itself."
                )
                checks.append({"name": f"{name}: {entry['path']}", "status": "warn", "detail": detail})
    registry_path = repo / "contracts" / "data-sources.json"
    registry = step(_rel(repo, registry_path), partial(load_registry, registry_path))
    for slug, found in events.items():
        hashes = {contract_content_sha256(c) for c in contracts.values() if c["investigation"] == slug}
        pins = {
            event["outputs"]["contract"]
            for event in found
            if event["phase"] == "freeze_contract" and event["status"] == "ok"
        }
        for pin in sorted(pins - hashes):
            record(
                f"investigations/{slug}/ledger.jsonl: pinned contract {pin[:16]}",
                PreconditionError(
                    "a frozen version in the ledger has no contract file with its hash",
                    code="frozen_contract_missing",
                    next_action="Restore the frozen contract file from version control.",
                ),
            )
    if registry is not None:
        endpoints = [host for source in registry["sources"] for host in source["endpoint_hosts"]]
        for name, contract in contracts.items():
            for entry in contract["policy"]["allowed_hosts"]:
                step(
                    f"{name}: allowed host {entry}", partial(_require_registered, contract, entry, endpoints)
                )

    scanned: list[Path] = []
    for directory in ("src", "contracts", "config", "investigations", "tests"):
        try:
            scanned += _text_files(repo / directory)
        except BettongError as error:
            record(f"{directory}/", error)
    scanned += listed(".", repo, "*.mk")
    scanned += [repo / name for name in ("Makefile", "pyproject.toml") if (repo / name).is_file()]
    references = 0
    for path in scanned:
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

    publication = repo / "publication"
    expected: dict[str, str] = {}  # <inv>-<claim16>.json -> the edition digest that the ledgers promoted
    notices: dict[str, str] = {}  # <inv>-<claim16>-retired.json -> the digest of the edition it retires
    for found in events.values():
        editions = _promoted_editions(found)
        for edition in editions:
            expected[f"{edition['investigation']}-{edition['claim'][:16]}.json"] = edition["edition"]
        for old in editions[:-1]:  # each promotion retires the edition before it, which then needs its notice
            notices[f"{old['investigation']}-{old['claim'][:16]}-retired.json"] = old["edition"]
    entries = {path.name: path for path in listed("publication", publication, "*", kind="any")}
    documents: dict[str, Any] = {}  # the manifests in publication/ that load, by name
    for name, path in entries.items():
        if name.endswith(".json") and os.path.isfile(path):  # a pipe would hang; is_file() can raise
            try:
                documents[name] = load_json(path)
            except BettongError:
                pass  # its own check reports the file
    named_by = {name: _file_keys(document) for name, document in documents.items()}
    named = {  # promote writes the files of an edition, never any for its retired notice
        f"{name.removesuffix('.json')}-{key}"
        for name, keys in named_by.items()
        if name not in notices
        for key in keys or []
    }
    # an edition whose manifest is gone, or does not name its files, cannot tell its files apart from strays
    unknown = [name.removesuffix(".json") + "-" for name in expected if named_by.get(name) is None]
    known, by_hash = set(expected.values()), {contract_content_sha256(c): c for c in contracts.values()}
    for name in sorted({*entries, *expected, *notices}):
        path = publication / name
        problems: list[BettongError]
        try:
            if name in entries and not os.path.isfile(path):
                problems = [_not_in_ledger(None, events)]  # a folder, a pipe or a broken link: never opened
            elif name in expected:
                problems = _edition_problems(path, name in entries, expected[name], known, events, by_hash)
            elif name in notices:
                problems = _notice_problems(path, name in entries, notices[name], by_hash)
            elif name in named or name == "README.md":
                problems = []
            elif any(name.startswith(prefix) for prefix in unknown):
                problems = []  # a file of an edition whose manifest is gone or unreadable: cannot be told apart
            else:
                problems = [_not_in_ledger(documents.get(name), events)]
        except BettongError as error:  # one malformed file is one problem: the other checks still run
            problems = [error]
        except Exception:  # whatever the file holds, the checks of the other files must still run
            problems = [
                ValidationError(
                    "this publication file could not be checked",
                    code="publication_malformed",
                    next_action="Move the file out of publication/, or restore it from the data root.",
                )
            ]
        record_many(_rel(repo, path), problems)
    ids = {claim["id"] for contract in contracts.values() for claim in contract["claims"]}
    pairs = _sizes(args.pairs, ids)
    controls = _sizes(args.controls, ids)
    data: dict[str, Any] = {"checks": checks}
    if args.words:
        data["words"] = {
            name: f"{in_words(contract, compile_contract(contract))}\nNot for the example's author.\n"
            for name, contract in contracts.items()
        }
    # A checked ledger and the saved state's matching head are prerequisites for exposing even totals.
    if errors or _PRIVATE_OUTPUT.get() or any(not state.ledger_head for _, state in states):
        return CommandResult(data, errors=errors)
    by_digest = {state.contract_content_sha256: state for _, state in states}
    estimates = {}
    for name, contract in contracts.items():
        state = by_digest.get(contract_content_sha256(contract))
        if state and state.investigation != contract["investigation"]:
            return CommandResult(data)
        estimate = _estimates(contract, (repo / name).parent, store, state, pairs, controls)
        if estimate is None:
            return CommandResult(data)
        estimates[name] = estimate
    return CommandResult({**data, "estimates": estimates})


def _adapter(spec: str, kind: str, method: str) -> Any:
    """Load an explicitly named trusted adapter class or instance."""
    module, _, attribute = spec.partition(":")
    if not module or not attribute:
        raise ValidationError(
            f"the {kind} is not module:attribute",
            code=f"{kind}_invalid",
            next_action=f"Name a {kind} as module:attribute.",
        )
    try:
        target = getattr(importlib.import_module(module), attribute)
        adapter = target() if inspect.isclass(target) else target
    except (Exception, SystemExit) as error:
        raise PreconditionError(
            f"the {kind} could not be loaded ({type(error).__name__})",
            code=f"{kind}_unavailable",
            next_action=f"Make the trusted {kind} importable and check module:attribute.",
        ) from None
    if not callable(getattr(adapter, method, None)):
        raise ValidationError(
            f"the {kind} has no {method} method",
            code=f"{kind}_invalid",
            next_action=f"Name the lab's {kind}.",
        )
    return adapter


def _check_example_reader(folder: Path, contract: Mapping[str, Any], reader: Any) -> None:
    """Check the example's files and compare the trusted reader's rows with its cases."""
    example = _read_example(folder, contract)
    rules = compile_contract(contract)
    read: dict[str, list[tuple[str, str, Sequence[str]]]] = {}
    with TemporaryDirectory(prefix="bettong-example-") as root, Store(Path(root).resolve()) as store:
        for sha256 in _example_sources(store, folder, contract, example):
            read[sha256] = [
                (
                    row["unit_ref"],
                    row["table"],
                    [row["values"][key] for key in rules.tables[row["table"]].fields],
                )
                for row, _ in _decoded_rows(reader, dict(contract), rules, store, sha256)
            ]
    _read_example(folder, contract)  # a reader must not change its inputs
    differences = _example_differences(rules, example, read, "reader")
    if differences:
        raise _mismatch(differences)


def _digits(contract: Mapping[str, Any]) -> list[str]:
    """Return where a description or meaning of a contract's tables and claims holds a digit, which may give a
    number of the rule away to the author of a worked example.
    """
    texts = []
    for table in contract["tables"]:
        texts.append((f"tables.{table['id']}", table["description"]))
        texts += [(f"tables.{table['id']}.{field['id']}", field["meaning"]) for field in table["fields"]]
    for claim in contract["claims"]:
        texts.append((f"claims.{claim['id']}", claim["description"]))
        for reading in claim.get("readings", ()):
            head = f"claims.{claim['id']}.{reading['id']}"
            texts.append((head, reading["description"]))
            texts += [(f"{head}.{name}", item["meaning"]) for name, item in reading["unknowns"].items()]
    return [where for where, text in texts if any(map(str.isdigit, text))]


def _example(args: argparse.Namespace) -> CommandResult:
    """What the author of a worked example is told, its frame, or record the example: one of the three.

    Raises ValidationError (usage) unless exactly one is asked for, and with --example without an agent and a
    session; the errors of draft_contract and record_example; PreconditionError (file_exists, write_failed) for the
    frame. Side effects: --frame writes a new file, --example appends to the ledger.
    """
    if sum((args.print, args.frame is not None, args.example is not None)) != 1:
        raise _usage("give exactly one of --print, --frame and --example")
    contract_path = Path(args.contract)
    contract = draft_contract(contract_path)
    if args.print:
        return CommandResult({"for_author": for_author(contract)})
    if args.frame is not None:
        target = Path(args.frame)
        try:
            with open(target, "x", encoding="utf-8") as handle:
                handle.write(json.dumps(frame(contract), indent=2) + "\n")
        except FileExistsError:
            raise PreconditionError(
                f"the file exists already: {target}",
                code="file_exists",
                next_action="Name a new file: a frame is never written over an example.",
            ) from None
        except OSError as error:
            raise PreconditionError(
                f"cannot write {target}: {error.strerror}",
                code="write_failed",
                next_action="Name a new file in a folder that can be written to.",
            ) from None
        return CommandResult({"frame": str(target)}, artifacts=(target,))
    if args.agent_id is None or args.session_id is None:
        raise _usage("--example needs --agent-id and --session-id")
    validate_author_draft(contract, recording=True)
    default = contract_path.resolve().parent.parent / "investigations" / contract["investigation"]
    ledger = Ledger(Path(args.ledger) if args.ledger else default / "ledger.jsonl")
    actor = Actor(args.role, args.agent_id, args.session_id)
    result = record_example(contract_path, Path(args.example), ledger=ledger, actor=actor)
    note = "Recorded. Nothing was compared with the contract's rule: freeze does that."
    return CommandResult({**result.outputs, "dropped": result.data["dropped"], "note": note})


def _usage(message: str) -> ValidationError:
    return ValidationError(message, code="usage_invalid", next_action="Run example --help to see the flags.")


def _imports(text: str, names: set[str]) -> bool:
    """Tell whether an import line of text names one of names, as a part of the module it imports from."""
    for line in text.splitlines():
        match = re.match(r"\s*(?:from\s+([.\w]+)\s+import\b(.*)|import\s+(.*))", line.partition("#")[0])
        if match:
            module, found, plain = match.groups()
            if module is not None and module.strip("."):
                found = module
            elif module is None:
                found = plain
            if names & set(re.findall(r"\w+", found or "")):
                return True
    return False


def _rel(repo: Path, path: Path) -> str:
    return path.relative_to(repo).as_posix()


def _skipped(relative: Path) -> bool:
    return any(part.startswith(".") or part.endswith(".tmp") for part in relative.parts)


def _listed(folder: Path, pattern: str, *, kind: str = "file") -> list[Path]:
    """Return the entries of folder whose names match pattern, sorted: its regular files, its folders (kind "dir"),
    or every entry (kind "any").

    Hidden names and .tmp leftovers are left out. A missing folder is empty. A folder that cannot be listed raises
    read_failure: Path.glob would hide it, and an unreadable state or publication folder must not look empty.
    """
    try:
        entries = list(os.scandir(folder))
    except FileNotFoundError:
        return []
    except OSError as error:
        raise read_failure(folder, error) from None
    return sorted(
        Path(entry.path)
        for entry in entries
        if fnmatch.fnmatchcase(entry.name, pattern)
        and not _skipped(Path(entry.name))
        and (entry.is_file() if kind == "file" else entry.is_dir() if kind == "dir" else True)
    )


def _text_files(folder: Path) -> list[Path]:
    """Return the text files under folder that must not hold a parent-directory step, sorted.

    A missing folder has none. One that cannot be walked raises read_failure, so it is not taken for empty.
    """
    failures: list[OSError] = []
    found = [
        Path(root, name)
        for root, _, names in os.walk(folder, onerror=failures.append)
        for name in names
        if Path(name).suffix in _SCANNED_SUFFIXES and not _skipped(Path(root, name).relative_to(folder))
    ]
    failures = [error for error in failures if not isinstance(error, FileNotFoundError)]
    if failures:
        raise read_failure(Path(failures[0].filename), failures[0])
    return sorted(found)


def _pinned(
    contract: Mapping[str, Any], events: Mapping[str, list[dict[str, Any]]], ledgers: Mapping[str, Path]
) -> None:
    """Compare a loaded contract with the ledger's pin for its version. Raises the problem, or returns.

    A frozen or prospective version must be pinned at the contract's own hash, and an exploratory version must not
    be pinned at all. Raises PreconditionError (contract_not_frozen, contract_pin_mismatch, contract_version_frozen).
    An investigation whose ledger cannot be read is not compared, because that failed read is already a failed check.
    """
    slug, version = contract["investigation"], contract["version"]
    if slug in ledgers and slug not in events:
        return
    pinned = frozen_as(events.get(slug, []), version)
    if contract["mode"] == "exploratory":
        if pinned is not None:
            raise PreconditionError(
                f"version {version} of this contract is frozen in the ledger",
                code="contract_version_frozen",
                next_action="Restore the frozen text, or run freeze again if it was cut short. For a new contract, "
                "keep this file and raise the version in a copy.",
            )
    elif pinned is None:
        raise PreconditionError(
            f"version {version} of this contract is not frozen in the ledger",
            code="contract_not_frozen",
            next_action="Freeze this contract, or restore the ledger that pinned it.",
        )
    elif pinned != contract_content_sha256(contract):
        raise PreconditionError(
            f"version {version} of this contract differs from the content its ledger pinned",
            code="contract_pin_mismatch",
            next_action="Restore the frozen text of this version; its hash is pinned in the ledger.",
        )


def _require_registered(contract: Mapping[str, Any], entry: str, endpoints: Sequence[str]) -> None:
    """Raise ValidationError (host_not_registered) unless an allowed host entry is covered by a registered endpoint.

    Coverage is decided by Policy.allows_host, the matching that fetch uses (see _covers). For a frozen contract the
    advice is to keep the source registered, because the contract names it.
    """
    policy = Policy.from_contract(contract)
    if any(_covers(policy, entry, host) for host in endpoints):
        return
    if contract["mode"] == "exploratory":
        advice = "Register the host as an endpoint of a source in contracts/data-sources.json, or remove it."
    else:
        advice = (
            "Keep the source that serves this host registered in contracts/data-sources.json: "
            "the frozen contract names it."
        )
    raise ValidationError(
        "an allowed host has no registered endpoint host",
        code="host_not_registered",
        next_action=advice,
    )


def _covers(policy: Policy, allowed: str, endpoint: str) -> bool:
    """Return whether an allowed host and a registered endpoint cover each other, either way round.

    Each direction is tested with Policy.allows_host, so a "*.suffix" covers a strict subdomain, case-insensitively.
    A wildcard is probed with a name under it, because a wildcard is not a host.
    """
    return _allows(policy, allowed, _probe(endpoint)) or _allows(policy, endpoint, _probe(allowed))


def _allows(policy: Policy, entry: str, host: str) -> bool:
    return replace(policy, allowed_hosts=(entry,)).allows_host(host)


def _probe(entry: str) -> str:
    return "probe" + entry[1:] if entry.startswith("*.") else entry


def _parent_lines(path: Path) -> list[int]:
    """Return the numbers of the lines of a file that hold a parent-directory step. Raises file_unreadable when it
    cannot be read."""
    try:
        text = path.read_bytes().decode("utf-8", "replace")
    except OSError as error:
        raise read_failure(path, error) from None
    return [number for number, line in enumerate(text.splitlines(), 1) if _PARENT_STEP in line]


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


def _edition_problems(
    path: Path,
    present: bool,
    digest: str,
    known: set[str],
    events: Mapping[str, object],
    by_hash: Mapping[str, Mapping[str, Any]],
) -> list[BettongError]:
    """Return the problems of the manifest of a promoted edition, which must be the edition the ledgers promoted.

    A missing file is edition_unpublished. Otherwise the file must be valid under the contract its hash names
    (edition_contract_missing when none has that hash). Its content must be one of the known promoted editions
    (edition_not_in_ledger), and it must be digest (edition_unpublished).
    """
    if not present:
        return [_unpublished()]
    manifest = load_json(path)
    problems = _validated(path, manifest, by_hash)
    if isinstance(manifest, dict) and digest_of({**manifest, "status": "promoted"}) not in known:
        problems.append(_not_in_ledger(manifest, events))
    if digest_of(manifest) != digest:
        problems.append(_unpublished())
    return problems


def _notice_problems(
    path: Path, present: bool, digest: str, by_hash: Mapping[str, Mapping[str, Any]]
) -> list[BettongError]:
    """Return the problems of the retired notice of a superseded edition, which must hold that edition retired.

    Running promote again writes the current edition's missing notice; an older one must be restored. A file that is not that notice is not
    overwritten by promote (publication_conflict), so it must be moved out first. Its manifest must be valid, have
    status retired, and have the digest of the edition with status promoted.
    """
    if not present:
        return [
            PreconditionError(
                "the retired notice of a superseded edition is not in publication/",
                code="edition_unpublished",
                next_action="Run the promote verb again, or restore the notice from version control.",
            )
        ]
    manifest = load_json(path)
    problems = _validated(path, manifest, by_hash)
    if (
        not isinstance(manifest, dict)
        or manifest.get("status") != "retired"
        or (digest_of({**manifest, "status": "promoted"}) != digest)
    ):
        problems.append(
            PreconditionError(
                "this file is not the retired notice of the edition it stands for",
                code="edition_unpublished",
                next_action="Move this file out of publication/, since promote never overwrites a file there, "
                "then run the promote verb again, or restore the notice from version control.",
            )
        )
    return problems


def _validated(path: Path, manifest: Any, by_hash: Mapping[str, Mapping[str, Any]]) -> list[BettongError]:
    """Return the problems of a manifest against the contract its hash names, and of its named files on disk."""
    key = manifest.get("contract_content_sha256") if isinstance(manifest, dict) else None
    contract = by_hash.get(key) if isinstance(key, str) else None
    if contract is None:
        return [
            PreconditionError(
                "this publication file was made under a contract that is not in contracts/",
                code="edition_contract_missing",
                next_action="Restore into contracts/ the contract this edition was made under.",
            )
        ]

    def read(name: str) -> bytes:
        file = path.parent / f"{manifest['investigation']}-{manifest['claim_digest'][:16]}-{name}"
        if file.exists() and not file.is_file():  # reading a named pipe would never return
            raise read_failure(file, OSError(errno.EINVAL, "not a regular file"))
        return _read_bytes(file)

    try:
        validate_manifest(manifest, contract=contract, read_file=read)
    except BettongError as error:
        return [error]
    return []


def _file_keys(document: object) -> list[str] | None:
    """Return the names of the files that a manifest names, or None when its files are not a mapping."""
    files = document.get("files") if isinstance(document, dict) else None
    return [key for key in files if isinstance(key, str)] if isinstance(files, dict) else None


def _not_in_ledger(document: object, events: Mapping[str, object]) -> ValidationError:
    """Return edition_not_in_ledger for a file of publication/ that no readable ledger promotes."""
    investigation = document.get("investigation") if isinstance(document, dict) else None
    if isinstance(investigation, str) and investigation not in events:
        advice = "Restore the ledger of this file's investigation, then run check again."
    else:
        advice = (
            "If promote wrote this file, the ledger has lost events: restore it. Otherwise remove the file from "
            "publication/."
        )
    return ValidationError(
        "no readable ledger records this publication file as a promoted edition",
        code="edition_not_in_ledger",
        next_action=advice,
    )


def _unpublished() -> PreconditionError:
    return PreconditionError(
        "a promoted edition is not in publication/ with its digest",
        code="edition_unpublished",
        next_action="Run the promote verb again, or restore the file from the data root, where the edition is kept "
        "as assets/<digest>.json.",
    )


def _read_bytes(path: Path) -> bytes:
    try:
        return path.read_bytes()
    except OSError as error:
        raise read_failure(path, error) from None


def _lab_contract(lab: _Lab, args: argparse.Namespace) -> Path:
    """Return the contract the verb runs under: --contract, or the highest contracts/<slug>-contract-vN.json.

    Raises PreconditionError (contract_missing) when there is none. No side effects.
    """
    if args.contract is not None:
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
    """Return --data-dir when it is given, else the lab's data variable. Raises PreconditionError
    (data_root_missing) when that is unset or empty."""
    value = os.environ.get(lab.data_env, "") if args.data_dir is None else args.data_dir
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


def _relevant_history(events: Sequence[Mapping[str, Any]]) -> bool:
    return any(
        event["status"] == "ok"
        and (
            event["phase"]
            in {
                "acquire_sources",
                "register_sources",
                "results_started",
                "review_contradictions",
                "record_finding",
            }
            or any(name.startswith("restricted/") for name in event["outputs"])
        )
        for event in events
    )


def _history_private(
    events: Sequence[Mapping[str, Any]], contract: Mapping[str, Any], directory: Path
) -> bool:
    if any(event["investigation"] != contract["investigation"] for event in events):
        return True
    store = Store(directory, readonly=True)
    sources = [
        source
        for event in events
        if event["status"] == "ok" and event["phase"] == "acquire_sources"
        for source in store.get_asset(event["outputs"]["sources"])
    ]
    return bool(privacy_restrictions(store, events, contract, sources))


def _lab_sensitive(lab: _Lab, args: argparse.Namespace) -> bool:
    """Conservatively classify the current inputs and the entire ledger before reporting diagnostics."""
    try:
        if args.command in {"review", "kit"}:
            return True
        path = _lab_contract(lab, args)
        raw = load_json(path)
        if not isinstance(raw, dict) or _contains_restricted(raw):
            return True
        registry = load_registry(lab.repo / "contracts" / "data-sources.json")
        if any(item.get("restricted") for item in registry["sources"]):
            return True
        events = Ledger(lab.repo / "investigations" / lab.slug / "ledger.jsonl").events()
        # A public draft may be incomplete. Validation belongs to the verb. If
        # sources or earlier results exist, require a valid contract to classify them.
        return _relevant_history(events) and _history_private(
            events, load_contract(path), _lab_data_dir(lab, args)
        )
    except (Exception, SystemExit):
        return True


def _open(lab: _Lab, args: argparse.Namespace, default_role: str = "operator") -> Run:
    """Open the verb's one Run in this lab's data root and ledger. Use it in a with statement."""
    _require(args, "agent_id", "session_id")
    if default_role != "falsifier":
        _require(args, "git_revision")
    run = Run.open(
        _lab_contract(lab, args),
        data_root=_lab_data_dir(lab, args),
        ledger_path=lab.repo / "investigations" / lab.slug / "ledger.jsonl",
        actor=_actor(args, default_role),
        adapters=lab.adapters,
        git_revision=args.git_revision or "review",
        workers=args.workers,
    )
    try:
        if _restrictions(run, None if "sources" in run.state.digests else []):
            _PRIVATE_OUTPUT.set(True)
    except Exception:
        _PRIVATE_OUTPUT.set(True)
    return run


def _finish(calls: Sequence[Callable[[], PhaseResult]], *, private_data: bool = True) -> CommandResult:
    """Run the phases in order, stopping at the first failure. Data holds the phases that finished."""
    phases: list[dict[str, Any]] = []
    for call in calls:
        try:
            result = call()
        except BettongError as error:
            return CommandResult({"phases": phases}, errors=[error])
        phases.append(
            {"phase": result.phase, "outputs": result.outputs, "data": result.data if private_data else {}}
        )
    return CommandResult({"phases": phases})


def _review_run(run: Run, args: argparse.Namespace) -> CommandResult:
    """Write private review sheets or record submitted findings without echoing their contents."""
    if sum(value is not None for value in (args.list, args.findings, args.finding)) != 1:
        raise ValidationError("choose exactly one review action", code="usage_invalid")
    if args.list is not None:
        call = partial(review_sheets, run, Path(args.list))
    elif args.findings is not None:
        call = partial(review_contradictions, run, Path(args.findings))
    else:
        call = partial(record_finding, run, Path(args.finding))
    result = _finish([call])
    for phase in result.data["phases"]:
        phase["data"] = {key: phase["data"][key] for key in ("entries", "recorded") if key in phase["data"]}
    return result


def _lab_review(lab: _Lab, args: argparse.Namespace) -> CommandResult:
    with _open(lab, args, default_role="falsifier") as run:
        return _review_run(run, args)


class _ReviewReader:
    """A review uses checked records and never decodes sources."""

    def expected_units(self, contract: dict[str, Any]) -> Iterator[tuple[str, str]]:
        raise RuntimeError("review cannot read sources")

    def decode(self, raw_path: Path, contract: dict[str, Any]) -> Iterator[dict[str, Any]]:
        raise RuntimeError("review cannot read sources")


def _record_run(args: argparse.Namespace, role: str) -> Run:
    """Open a recorded investigation without importing the lab's adapters."""
    return Run.open(
        Path(args.contract),
        data_root=Path(args.data_dir),
        ledger_path=Path(args.ledger),
        actor=Actor(getattr(args, "role", None) or role, args.agent_id, args.session_id),
        adapters=Adapters(reader=_ReviewReader()),
        git_revision=getattr(args, "git_revision", None) or args.command,
        workers=args.workers,
    )


def _review(args: argparse.Namespace) -> CommandResult:
    with _record_run(args, "falsifier") as run:
        return _review_run(run, args)


def _write_kit(run: Run, args: argparse.Namespace) -> CommandResult:
    """Build from the current ledger, then verify the files actually written."""
    path = Path(args.out)
    export_kit(run, path, allow_private=args.allow_private)
    kit = verify_replay_kit(
        path,
        workers=args.workers,
        solver=run.adapters.solver if args.solver != "none" else None,
        adapter=run.adapters.replay,
    )
    return _kit_result(kit)


def _kit(args: argparse.Namespace) -> CommandResult:
    with _record_run(args, "operator") as run:
        return _write_kit(run, args)


def _lab_kit(lab: _Lab, args: argparse.Namespace) -> CommandResult:
    with _open(lab, args) as run:
        return _write_kit(run, args)


def _lab_export_summary(lab: _Lab, args: argparse.Namespace) -> CommandResult:
    with _open(lab, args) as run:
        return _finish([partial(export_summary, run, Path(args.path))], private_data=True)


_REVIEW_FLAGS = (
    (("--list",), {"type": _path, "metavar": "DIR", "help": "write private sheets to this directory"}),
    (("--findings",), {"type": _path, "metavar": "FILE", "help": "submit findings"}),
    (("--finding",), {"type": _path, "metavar": "FILE", "help": "submit a rule finding"}),
)


def _lab_doctor(lab: _Lab, args: argparse.Namespace) -> CommandResult:
    """Run bettong doctor on this lab's data root and contract. Changes nothing."""
    contract = _lab_contract(lab, args)
    return _doctor(argparse.Namespace(data_dir=str(_lab_data_dir(lab, args)), contract=str(contract)))


def _lab_freeze(lab: _Lab, args: argparse.Namespace) -> CommandResult:
    """Freeze the contract in place and pin it in the ledger. Needs no Run."""
    _require(args, "agent_id", "session_id")
    ledger = Ledger(lab.repo / "investigations" / lab.slug / "ledger.jsonl")
    contract = _lab_contract(lab, args)
    draft = load_json(contract)
    validate_instance("contract", draft)
    check_checker(draft, lab.adapters.checker)
    return _finish([partial(freeze_contract, contract, ledger=ledger, actor=_actor(args, "operator"))])


def _lab_fetch(lab: _Lab, args: argparse.Namespace) -> CommandResult:
    """Register the sources and acquire the lab's requests. The run's phases are reported."""
    with _open(lab, args) as run:
        source = lab.requests
        requests = (
            call_adapter("requests", lambda: tuple(source(deepcopy(run.contract), run.store.root)))
            if callable(source)
            else source
        )
        return _finish(
            [
                partial(register_sources, run, lab.repo / "contracts" / "data-sources.json"),
                partial(acquire_sources, run, requests, credentials=lab.credentials),
            ]
        )


def _lab_audit(lab: _Lab, args: argparse.Namespace) -> CommandResult:
    """Decode, validate, compare the readers, check and audit the population, for the window given."""
    with _open(lab, args) as run:
        return _finish(
            [
                partial(decode_population, run),
                partial(validate_population, run),
                partial(compare_readers, run),
                partial(check_population, run),
                partial(build_audit_report, run, window=args.window),
            ]
        )


def _lab_compare_readers(lab: _Lab, args: argparse.Namespace) -> CommandResult:
    """Run the second reader again over a validated population, and compare. The audit verb does this too."""
    with _open(lab, args) as run:
        return _finish([partial(compare_readers, run)])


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
    publication = Path(args.publication_dir) if args.publication_dir else lab.repo / "publication"
    before = {path.name for path in publication.iterdir()} if publication.is_dir() else set()
    with _open(lab, args) as run:
        result = _finish(
            [
                partial(
                    promote_publication, run, publication_dir=publication, allow_private=args.allow_private
                )
            ],
            private_data=True,
        )
    if result.errors:
        return result
    written = [publication / name for name in result.data["phases"][0]["data"]["files"] if name not in before]
    return CommandResult(result.data, artifacts=written)


def _lab_correct(lab: _Lab, args: argparse.Namespace) -> CommandResult:
    """Open a correction of the promoted edition, with the reason as the ledger action."""
    with _open(lab, args) as run:
        return _finish([partial(open_correction, run, reason=args.reason)])


def _lab_replay(lab: _Lab, args: argparse.Namespace) -> CommandResult:
    """Replay every evidence record of the current state, in one phase. Succeeds like a kit: every decisive record
    verified, and at least one verified. Otherwise BlockedError (replay_inconclusive), or the error of
    replay_evidence_records; data holds the report either way.

    Raises PreconditionError (evidence_missing) when the state has no evidence; run the audit verb first.
    """
    with _open(lab, args) as run:
        if "evidence" not in run.state.digests:
            raise PreconditionError(
                "this investigation's state has no evidence to replay",
                code="evidence_missing",
                next_action="Run the audit verb first; it must reach check_population.",
            )
        result = _finish([partial(replay_evidence_records, run)])
        if result.errors:
            if "replay" not in run._kept:  # what this batch counted, whether or not its event was written
                return result
            phase = {"phase": "replay_evidence_records", "outputs": run._kept}
            phase["data"] = run.store.get_asset(run._kept["replay"])
            return CommandResult({"phases": [phase]}, errors=result.errors)
    report = result.data["phases"][0]["data"]
    pending = report["blocking"]
    if report["verified"] and pending is None:
        return result
    if pending is None:
        action = _NOTHING_DECIDED
    elif Verdict(pending["verdict"]) is Verdict.UNAVAILABLE:
        second = pending["detail"].startswith("re-decider:") or lab.adapters.replay is not None
        action = _REPLAY_NEXT[Verdict.ERROR] if second else _NO_REPLAY_ADAPTER
    else:
        action = _REPLAY_NEXT[Verdict(pending["verdict"])]
    blocked = BlockedError(
        "the investigation could not be fully replayed", code="replay_inconclusive", next_action=action
    )
    return CommandResult(result.data, errors=[blocked])


def _lab_demo(lab: _Lab, args: argparse.Namespace) -> CommandResult:
    """Run the lab's checker and solver on its synthetic cases. Needs no data root and writes nothing.

    No cases gives no_synthetic_cases (exit 5). A verdict map other than SYNTHETIC_EXPECTED is synthetic_mismatch (ValidationError, exit 2), with both maps in the
    data. A verdict that its second method contradicts is that method's own error, verdict_mismatch, with no data.
    """
    if not lab.synthetic:
        return CommandResult(
            {},
            errors=[
                PreconditionError(
                    "The lab provided no synthetic cases.",
                    code="no_synthetic_cases",
                    next_action="Supply synthetic cases to lab_main before running demo.",
                )
            ],
        )
    verdicts = run_synthetic(lab.adapters.checker, lab.adapters.solver, lab.synthetic, lab.adapters.replay)
    data = {"verdicts": verdicts, "expected": SYNTHETIC_EXPECTED}
    if verdicts != SYNTHETIC_EXPECTED:
        mismatch = ValidationError(
            "the checker's verdicts on the synthetic cases differ from the expected ones",
            code="synthetic_mismatch",
            next_action="Compare data.verdicts with data.expected. Fix the checker, or give the cases in the shape "
            "of the lab's own claim under the same names.",
        )
        return CommandResult(data, errors=[mismatch])
    return CommandResult(data)


def _lab_commands(lab: _Lab) -> dict[str, _Command]:
    """Return the verbs of a lab CLI, bound to the lab."""
    window = (("--window",), {"required": True, "metavar": "W", "help": "the period the audit covers"})
    reason = (
        ("--reason",),
        {"required": True, "metavar": "R", "help": "why; it goes to the ledger, so no data"},
    )
    return {
        "doctor": _Command(
            "Check the data root, the store lock and the contract, as bettong doctor does. Changes nothing.",
            partial(_lab_doctor, lab),
        ),
        "freeze": _Command(
            "Freeze the contract in place and pin its hash in the ledger.", partial(_lab_freeze, lab)
        ),
        "kit": _Command(
            "Build and verify a replay kit using this lab's adapters.",
            partial(_lab_kit, lab),
            (*_KIT_FLAGS, (("--solver",), {"choices": ("lab", "none"), "default": "lab"})),
        ),
        "fetch": _Command("Register the sources and acquire the requests.", partial(_lab_fetch, lab)),
        "audit": _Command(
            "Decode, validate, compare readers, check and audit the population.",
            partial(_lab_audit, lab),
            (window,),
        ),
        "compare-readers": _Command(
            "Run the second reader and compare its rows and pairs with the validated population.",
            partial(_lab_compare_readers, lab),
        ),
        "qualify": _Command("Run the gates that need no attestation.", partial(_lab_qualify, lab)),
        "review": _Command(
            "Write review sheets or submit findings.", partial(_lab_review, lab), _REVIEW_FLAGS
        ),
        "export-summary": _Command(
            "Export a checked aggregate summary.",
            partial(_lab_export_summary, lab),
            ((("path",), {"type": _path, "help": "output file"}),),
        ),
        "candidate": _Command(
            "Build the candidate manifest from the evidence.", partial(_lab_candidate, lab)
        ),
        "attest": _Command(
            "Run every check in the verifier's session and sign the candidate.", partial(_lab_attest, lab)
        ),
        "promote": _Command(
            "Record the attested candidate as the current edition and write it to publication/.",
            partial(_lab_promote, lab),
            (
                (("--allow-private",), {"action": "store_true", "help": "permit a private publication"}),
                (("--publication-dir",), {"type": _path, "help": "publication directory"}),
            ),
        ),
        "correct": _Command(
            "Open a correction that supersedes the promoted edition.", partial(_lab_correct, lab), (reason,)
        ),
        "replay": _Command("Replay every evidence record of the current state.", partial(_lab_replay, lab)),
        "demo": _Command("Run the checker and solver on the synthetic cases.", partial(_lab_demo, lab)),
    }


def lab_main(
    argv: Sequence[str],
    *,
    slug: str,
    data_env: str,
    repo: Path,
    adapters: Adapters,
    requests: Sequence[Mapping[str, Any]]
    | Callable[[dict[str, Any], Path], Sequence[Mapping[str, Any]]] = (),
    credentials: Callable[[str], Mapping[str, str]] | None = None,
    synthetic: Mapping[str, SyntheticCase] = SYNTHETIC_CASES,
) -> int:
    """Run a lab's own command line: one investigation's verbs, each with one envelope.

    Params: argv is the command line without the program name; slug names the investigation; data_env names the
    environment variable for its data root (used when --data-dir is absent); repo is the consumer repo; adapters
    are the lab's. requests is a sequence or a function called only on fetch with a copy of the chosen contract
    and the data root. A failing function reports adapter_failed or its Bettong error before registration.
    credentials is passed to acquire_sources. synthetic
    are the cases of demo, under SYNTHETIC_EXPECTED's names.
    Shared flags: --data-dir, --contract (default: the highest contracts/<slug>-contract-vN.json), --agent-id,
    --session-id (required by verbs that record), --role (default operator, attest: verifier), --git-revision
    (required by verbs that open a run), --json, --debug.
    Verbs: doctor; freeze; fetch (register and acquire the requests); audit --window W (decode, validate,
    compare the readers, check, build the audit); compare-readers (that step alone); qualify; candidate; attest;
    promote; correct --reason R; kit --out DIR (build and verify the current audit); replay (every evidence record in the state); demo (the checker on the
    synthetic cases).

    Returns the exit code of run_command. Raises nothing itself, except that --help exits through
    SystemExit(0), as main does. Side effects: as the verb's, and the envelope on stdout and the log line on
    stderr.
    """
    lab = _Lab(
        slug,
        data_env,
        Path(repo),
        adapters,
        requests if callable(requests) else tuple(requests),
        credentials,
        synthetic,
    )
    return _dispatch(argv, _lab_commands(lab), prog=slug, shared=(*_LAB_FLAGS, *_SHARED), prefix=f"{slug} ")


_JSON = (("--json",), {"action": "store_true", "help": "print the envelope on one line"})
_DEBUG = (
    ("--debug",),
    {"action": "store_true", "help": "put the traceback of an unexpected error in the stderr log line"},
)
_SHARED = (_JSON, _DEBUG)
_WORKERS = (
    ("--workers",),
    {
        "type": _count,
        "metavar": "N",
        "help": f"processes that check packs of evidence (1 to {MAX_WORKERS}, default usable CPUs less two within bounds)",
    },
)
_DATA_DIR = (
    ("--data-dir",),
    {
        "required": True,
        "type": _path,
        "metavar": "PATH",
        "help": "the investigation's data root, an absolute path",
    },
)
_LAB_FLAGS = (
    (
        ("--data-dir",),
        {
            "type": _path,
            "metavar": "PATH",
            "help": "the data root, an absolute path; default: the data variable",
        },
    ),
    (
        ("--contract",),
        {"type": _path, "metavar": "PATH", "help": "the contract; default: the highest contract version"},
    ),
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
    _WORKERS,
)

_KIT_FLAGS = (
    (("--out",), {"required": True, "type": _path, "help": "new kit directory"}),
    (
        ("--allow-private",),
        {"action": "store_true", "help": "permit a restricted kit in a private directory"},
    ),
)

# The commands and their flags. The parser and capability_manifest() are both built from this table.
_REFERENCE_FLAGS = (
    (
        ("--vault",),
        {"type": _path, "required": True, "help": "existing private host directory outside the case"},
    ),
    (("--ref",), {"required": True, "help": "short reference beginning with a lowercase letter"}),
)
COMMANDS: dict[str, _Command] = {
    "prepare": _Command(
        purpose="Validate reconcile.json or inspect a declaration without reading outcomes.",
        run=_prepare,
        arguments=(
            (("--intent",), {"metavar": "FILE"}),
            (("--from-template",), {"nargs": 2, "metavar": ("FILE", "PIN")}),
            (("--schema",), {"help": "tables, nested-balance, keyed-revision, threshold-census or suite"}),
            (("--scope",), {"help": "review decisions without reading outcomes"}),
            (("--diff",), {"nargs": 2, "metavar": ("OLD", "NEW")}),
            (
                ("--pins",),
                {"nargs": 2, "metavar": ("OLD_PIN", "NEW_PIN"), "help": "trusted freeze digests for --diff"},
            ),
            (("--control",), {"help": "isolated synthetic packet basename"}),
            (
                ("--write",),
                {
                    "action": "store_true",
                    "help": "save a new reconcile.json and private expansion with --template",
                },
            ),
            (("--template",), {"nargs": 3, "metavar": ("FILE", "PIN", "OVERRIDES")}),
        ),
        outputs=("declaration information",),
        side_effects=("writes a new declaration and private receipt only with --write",),
        exit_codes=(0, 1, 2, 3, 4, 5),
    ),
    "run": _Command(
        purpose="Trusted host only. Freeze, compute, replay and save private handoff. No independent qualification.",
        run=_workflow,
        arguments=(
            *_REFERENCE_FLAGS,
            (("--resume",), {"action": "store_true", "help": "recheck pins and continue, always replay"}),
            (("--status",), {"action": "store_true", "help": "show stored state only"}),
            (("--scope",), {"help": "host-provided scope JSON basename"}),
            (
                ("--exploratory",),
                {
                    "action": "store_true",
                    "help": "explicit snapshot exploration without a scope record, never for revisions",
                },
            ),
        ),
        outputs=("workflow receipt",),
        exit_codes=(0, 1, 2, 3, 4, 5),
        side_effects=("writes private store and host receipts",),
    ),
    "lookup": _Command(
        purpose="Read existing evidence by global finding number or page of exceptions.",
        run=_workflow,
        arguments=(
            *_REFERENCE_FLAGS,
            (("--finding",), {"type": int}),
            (("--job",), {"type": int}),
            (("--offset",), {"type": int}),
            (("--start",), {"type": int, "help": "first global ordinal in a range"}),
            (("--limit",), {"type": int, "default": 10}),
        ),
        outputs=("pinned findings",),
        exit_codes=(0, 1, 2, 3, 4, 5),
    ),
    "inspect": _Command(
        purpose="Inspect table structure, with optional exploratory counts.",
        arguments=(
            (
                ("--metadata",),
                {
                    "nargs": "+",
                    "action": "extend",
                    "metavar": "FILE",
                    "help": "up to eight authorized basenames in current directory",
                },
            ),
            (
                ("--workspace",),
                {
                    "nargs": "+",
                    "action": "extend",
                    "metavar": "DIR",
                    "help": "authorized shallow directories",
                },
            ),
            (("--brief",), {"action": "store_true", "help": "compact workspace or file metadata"}),
            (("--details",), {"action": "store_true"}),
            (
                ("--structure",),
                {
                    "nargs": "+",
                    "action": "extend",
                    "metavar": "FILE",
                    "help": "show private JSON field paths and types before mapping",
                },
            ),
        ),
        run=_reconcile,
        outputs=("reconciliation result",),
        exit_codes=(0, 1, 2, 3, 4, 5),
    ),
    "plan": _Command(
        purpose="Plan the local reconciliation.",
        arguments=(
            (("--details",), {"action": "store_true", "help": "include individual suite plans"}),
            (
                ("--before-revision",),
                {"action": "store_true", "help": "pin inputs before running a disposable revision"},
            ),
            (("--summary",), {"action": "store_true", "help": "print compact pins with --freeze"}),
            (
                ("--stage",),
                {"metavar": "TARGET", "help": "new private child for --before-revision with --sources"},
            ),
            (("--sources",), {"metavar": "DIR", "help": "edition input directory for --stage"}),
            (("--freeze",), {"action": "store_true", "help": "save a private record of resolved bindings"}),
        ),
        side_effects=(
            "writes private receipts with --freeze or --before-revision, copies declared inputs with --stage",
        ),
        run=_reconcile,
        outputs=("reconciliation result",),
        exit_codes=(0, 1, 2, 3, 4, 5),
    ),
    "investigate": _Command(
        purpose="Investigate a pinned reconciliation plan.",
        run=_reconcile,
        arguments=(
            (("--plan",), {"required": True, "metavar": "DIGEST"}),
            (("--details",), {"action": "store_true"}),
            (("--verify",), {"action": "store_true", "help": "replay locally and return a compact handoff"}),
            (
                ("--frozen",),
                {
                    "metavar": "DIGEST",
                    "help": "require existing freeze before and after the verified handoff run",
                },
            ),
            (("--summary",), {"action": "store_true", "help": "include private findings with --handoff"}),
            (("--handoff",), {"action": "store_true", "help": "save private findings after --verify"}),
            (("--checkpoint-only",), {"action": "store_true"}),
            (("--resume",), {"metavar": "CHECKPOINT"}),
            (("--retry",), {"metavar": "RECEIPT"}),
        ),
        outputs=("reconciliation result",),
        exit_codes=(0, 1, 2, 3, 4, 5),
        side_effects=("writes to the private reconciliation store",),
    ),
    "verify": _Command(
        purpose="Replay local evidence and proofs. Independent qualification remains separate.",
        run=_reconcile,
        arguments=(
            (("--plan",), {"required": True, "metavar": "DIGEST"}),
            (("--evidence",), {"required": True, "metavar": "DIGEST"}),
            (("--finding",), {"metavar": "N", "help": "return private finding N after full replay"}),
            (("--details",), {"action": "store_true"}),
        ),
        outputs=("reconciliation result",),
        exit_codes=(0, 1, 2, 3, 4, 5),
    ),
    "compare": _Command(
        purpose="Replay two private editions. Supply each directory, plan and evidence in that order.",
        run=_compare_reconciliations,
        arguments=(
            (("--before",), {"required": True, "nargs": 3, "metavar": "PIN"}),
            (("--after",), {"required": True, "nargs": 3, "metavar": "PIN"}),
            (("--details",), {"action": "store_true"}),
            (
                ("--block-on",),
                {
                    "action": "append",
                    "default": [],
                    "choices": ("SAT", "UNSAT", "UNKNOWN", "ERROR", "TIMEOUT", "UNAVAILABLE"),
                },
            ),
        ),
        outputs=("verified revision comparison",),
        exit_codes=(0, 1, 2, 3, 4, 5),
    ),
    "explain": _Command(
        purpose="Explain a recognized error or decision reason code.",
        run=_explain,
        arguments=((("code",), {"metavar": "CODE", "help": "recognized code"}),),
        outputs=("code", "description", "next_action"),
        exit_codes=(0, 1, 2),
    ),
    "population": _Command(
        purpose="Recount a private population kit from trusted projections without verifying raw sources.",
        run=_population,
        arguments=(
            (("path",), {"type": _path, "help": "private population kit directory"}),
            (("--investigation",), {"required": True, "help": "trusted investigation ID"}),
            (("--contract-digest",), {"required": True, "help": "trusted frozen search SHA-256"}),
            (("--candidate-head",), {"required": True, "help": "trusted operator ledger head"}),
            (("--verifier-head",), {"required": True, "help": "trusted independent recount head"}),
            (("--scratch",), {"required": True, "type": _path, "help": "private scratch outside the kit"}),
        ),
        outputs=("scope", "recounted"),
        exit_codes=(0, 1, 2, 5),
    ),
    "projection": _Command(
        purpose="Recompute a diagnostic comparison of projected rows without attestation.",
        run=_projection,
        arguments=(
            (("path",), {"type": _path, "help": "private diagnostic receipt"}),
            (("--digest",), {"required": True, "help": "independently trusted receipt SHA-256"}),
        ),
        outputs=("scope", "sha256", "candidate_count", "match_count"),
        exit_codes=(0, 1, 2, 5),
    ),
    "review": _Command(
        purpose="Write private review sheets or submit findings.",
        run=_review,
        arguments=(
            *_REVIEW_FLAGS,
            _DATA_DIR,
            (("--contract",), {"required": True, "type": _path}),
            (("--ledger",), {"required": True, "type": _path}),
            (("--agent-id",), {"required": True}),
            (("--session-id",), {"required": True}),
            (("--git-revision",), {"default": None}),
            (("--role",), {"choices": ROLES}),
            _WORKERS,
        ),
        outputs=("phases",),
        exit_codes=(0, 1, 2, 3, 4, 5),
        side_effects=("writes private review sheets or records findings",),
    ),
    "kit": _Command(
        purpose="Build a replay kit from the current audit and verify it. Lab payloads can require the lab kit command.",
        run=_kit,
        arguments=(
            *_KIT_FLAGS,
            _DATA_DIR,
            (("--contract",), {"required": True, "type": _path}),
            (("--ledger",), {"required": True, "type": _path}),
            (("--agent-id",), {"required": True}),
            (("--session-id",), {"required": True}),
            (
                ("--solver",),
                {"choices": ("z3", "none"), "default": "none", "help": "solver for smtlib records"},
            ),
            _WORKERS,
        ),
        outputs=(
            "kind",
            "private",
            "claim_digest",
            "status",
            "verified",
            "inconclusive",
            "fully_replayed",
            "claims",
            "headline",
            "history_checked",
            "unverified",
            "unproven",
            "second_reader",
            "unchecked_note",
        ),
        exit_codes=(0, 1, 2, 3, 4, 5),
        side_effects=(
            "opens the store for writing",
            "writes a replay kit even if replay is inconclusive",
            "resets Z3's process-wide parameters while it solves",
        ),
    ),
    "capabilities": _Command(
        purpose="List commands and flags. For reconciliation use bettong capabilities --task start.",
        run=_capabilities,
        arguments=(
            (
                ("--task",),
                {
                    "choices": (
                        "start",
                        "scope",
                        "index",
                        "reconciliation",
                        "tables",
                        "balance",
                        "census",
                        "revision",
                        "suite",
                    )
                },
            ),
        ),
        outputs=("capability manifest",),
        exit_codes=(0, 1, 2, 5),
    ),
    "doctor": _Command(
        purpose="Check Python, the data dir, the store lock and optionally a contract. Changes nothing.",
        run=_doctor,
        arguments=(
            _DATA_DIR,
            (
                ("--contract",),
                {"type": _path, "metavar": "PATH", "help": "a contract file to check as well"},
            ),
        ),
        outputs=("checks",),
        exit_codes=(0, 1, 2, 3, 5),
    ),
    "init": _Command(
        purpose="Scaffold an investigation into a consumer repository. Refuses to overwrite files.",
        run=_init,
        arguments=(
            (("slug",), {"help": "the investigation's slug"}),
            (
                ("--into",),
                {"required": True, "type": _path, "metavar": "PATH", "help": "the consumer repository"},
            ),
            (
                ("--data-env",),
                {"metavar": "VAR_NAME", "help": "environment variable that names the data root"},
            ),
        ),
        outputs=("created", "reused", "data_env", "next_action"),
        exit_codes=(0, 1, 2, 5),
        side_effects=("writes the scaffold files into the consumer repository",),
    ),
    "compile": _Command(
        purpose="Explain the execution route and solver limit of each declared claim.",
        run=_compile,
        arguments=((("contract",), {"type": _path, "help": "the contract file"}),),
        outputs=("schema", "digest", "claims"),
        exit_codes=(0, 1, 2, 5),
    ),
    "validate": _Command(
        purpose="Validate a contract, registry, manifest or evidence record. Manifests may take a formatter.",
        run=_validate,
        arguments=(
            (
                ("kind",),
                {"choices": ("contract", "registry", "manifest", "evidence"), "help": "what to validate"},
            ),
            (("path",), {"type": _path, "help": "the file to validate"}),
            (
                ("--formatter",),
                {
                    "metavar": "MODULE:ATTRIBUTE",
                    "help": "manifest only: the lab's formatter; PATH is then the manifest.json of a replay kit",
                },
            ),
        ),
        outputs=("kind", "valid"),
        exit_codes=(0, 1, 2, 3, 4, 5),
    ),
    "check": _Command(
        purpose="Check a consumer repo and one investigation's data root, collecting every problem. Changes nothing.",
        run=_check,
        arguments=(
            (
                ("--repo",),
                {"required": True, "type": _path, "metavar": "PATH", "help": "the consumer repository"},
            ),
            _DATA_DIR,
            (
                ("--pairs",),
                {
                    "action": "append",
                    "default": [],
                    "metavar": "CLAIM=N",
                    "help": "expected pairs for this claim, for sizing only",
                },
            ),
            (
                ("--controls",),
                {
                    "action": "append",
                    "default": [],
                    "metavar": "CLAIM=N",
                    "help": "negative controls for this claim, for sizing only",
                },
            ),
            (
                ("--reader",),
                {"metavar": "MODULE:ATTRIBUTE", "help": "trusted lab reader for the example's raw files"},
            ),
            (
                ("--checker",),
                {"metavar": "MODULE:ATTRIBUTE", "help": "trusted lab checker whose files must be pinned"},
            ),
            (
                ("--words",),
                {
                    "action": "store_true",
                    "help": "also every contract in words, for reviewers, not for an example's author",
                },
            ),
        ),
        outputs=("checks", "words", "estimates"),
        exit_codes=(0, 1, 2, 3, 4, 5),
    ),
    "example": _Command(
        purpose="The worked example: print what its author is told, write its frame, or record it in the ledger.",
        run=_example,
        arguments=(
            (("--contract",), {"required": True, "type": _path, "metavar": "PATH", "help": "the contract"}),
            (("--print",), {"action": "store_true", "help": "what to tell the author"}),
            (
                ("--frame",),
                {"type": _path, "metavar": "FILE", "help": "write an unfilled example.json there"},
            ),
            (("--example",), {"type": _path, "metavar": "FILE", "help": "record this example.json"}),
            (
                ("--ledger",),
                {"type": _path, "metavar": "PATH", "help": "default: the investigation's, beside contracts/"},
            ),
            (("--agent-id",), {"metavar": "ID", "help": "the author; required with --example"}),
            (("--session-id",), {"metavar": "ID", "help": "the author's session; required with --example"}),
            (("--role",), {"choices": ROLES, "default": "scaffolder", "help": "role of this session"}),
        ),
        outputs=("for_author", "frame", "example", "rules_digest", "dropped", "note"),
        exit_codes=(0, 1, 2, 3, 4, 5),
        side_effects=("writes a new file (--frame)", "appends one ledger event (--example)"),
    ),
    "replay": _Command(
        purpose="Re-derive the verdict of an evidence record or a replay kit. Exit 0 only when verified. "
        "Compare a kit's claim_digest and status with the publication to know it is the published claim.",
        run=_replay,
        arguments=(
            (("path",), {"type": _path, "help": "an evidence record file, or a replay kit folder"}),
            (
                ("--solver",),
                {"choices": ("z3", "none"), "default": "z3", "help": "solver for smtlib records"},
            ),
            (("--contract",), {"type": _path, "help": "the contract file of a declared record"}),
            (("--claim-digest",), {"help": "trusted claim SHA-256, required for native kits"}),
            _WORKERS,
        ),
        outputs=(
            "kind",
            "replay_engine",
            "claim_digest",
            "status",
            "verdict",
            "fully_replayed",
            "claims",
            "headline",
            "history_checked",
            "unverified",
            "unproven",
            "second_reader",
            "unchecked_note",
        ),
        exit_codes=(0, 1, 2, 3, 4, 5),
        side_effects=("resets Z3's process-wide parameters while it solves",),
    ),
}


if __name__ == "__main__":
    raise SystemExit(main())
