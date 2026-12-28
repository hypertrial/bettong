"""The investigation pipeline: lab adapters, resumable runs and the phase functions.

A phase stores its assets, appends one ledger event, then saves the run state. The state decides what counts:
a result whose state was never saved is not used, and running the phase again replaces it.
"""

import hashlib
import json
import math
import os
import pickle
import re
import sqlite3
import tempfile
import time
from bisect import bisect_right
from collections import Counter, defaultdict, deque
from collections.abc import Callable, Generator, Iterable, Iterator, Mapping, Sequence
from contextlib import closing
from contextvars import ContextVar
from copy import copy, deepcopy
from dataclasses import asdict, dataclass, field, replace
from functools import partial, wraps
from itertools import batched, chain, count, groupby, pairwise
from operator import itemgetter
from pathlib import Path, PurePosixPath
from types import TracebackType
from typing import Any, Concatenate, Protocol, Self, cast

import bettong
from bettong import (
    findings,
    native,
    privacy,
    review,
    stream_audit,
    stream_correction,
    stream_decisions,
    stream_edition,
    stream_followup,
    stream_lifecycle,
    stream_plan,
    stream_readers,
    stream_replacement,
    stream_selection,
    stream_successor,
)
from bettong.audit import FRAME_KIND, build_audit, gate_failures
from bettong.canonical import (
    canonical_json_bytes,
    digest_of,
    file_sha256,
    load_json,
    loads_strict,
    read_failure,
    sha256_hex,
    sync_directory,
    utc_now,
    write_atomic,
)
from bettong.checker import check_checker
from bettong.compare import compare_rules, remarks
from bettong.contracts import (
    contract_content_sha256,
    load_contract,
    load_registry,
    rules_digest,
    validate_contract,
)
from bettong.documents import (
    applying,
    check_citations,
    check_documents,
    check_listed,
    compile_contract,
    rules_of,
)
from bettong.errors import (
    NOT_JUDGED,
    BettongError,
    BlockedError,
    PolicyDeniedError,
    PreconditionError,
    ValidationError,
    call_adapter,
)
from bettong.evidence import (
    MAX_RECORD_BYTES,
    ClaimResult,
    Packs,
    ReplayAdapter,
    Replayer,
    ReplayResult,
    after_rules,
    ask_second,
    build_checked_evidence,
    check_evidence,
    check_lab,
    checked_packs,
    checker_missing,
    decide_record,
    left_out,
    made_under,
    not_effective,
    out_of_time,
    preferred_failure,
    public_url,
    published_row,
    read_rows,
    received,
    replay_checked,
    replayer,
)
from bettong.example import check_example, example_files, expand_example, missing_cases, own_problems, places
from bettong.fetch import Transport, fetch_url
from bettong.history import History, Marks, _check_native_marker, marker_outputs
from bettong.leanbridge import LeanBridge, check_agreement, check_program
from bettong.ledger import (
    ROLES,
    STATEMENTS,
    Actor,
    Ledger,
    RunState,
    build_attestation,
    verify_attestation,
)
from bettong.policy import Policy, Usage, _publication_policy, _regression_failures, can_promote
from bettong.publication import (
    FIELDS,
    FormatterAdapter,
    build_manifest,
    derive_publication,
    evidence_rows,
    lab_result,
    validate_manifest,
)
from bettong.regression import NegativeControl, RegressionCase, check_golden, qualify, run_negative_controls
from bettong.rules import MAX_CLAIM_CELLS, Rules, claim_cells, solver_work
from bettong.schemas import raise_problems, validate_author_draft, validate_instance
from bettong.second import (
    Differences,
    Second,
    check_started_program,
    compare_pairs,
    compare_rows,
    compare_verdicts,
    open_listed,
    pack_lines,
    path_problem,
    program_sha256,
    read_listed,
    run_second,
)
from bettong.solver import DECISIVE, Solver, SolverResult, Verdict, run_solver
from bettong.store import Store, pack_values, sort_key
from bettong.worker import Workers, worker_count

# The canonical order, and the roles that may run each phase.
PHASES: dict[str, tuple[str, ...]] = {
    "freeze_contract": ("operator",),
    "register_sources": ("operator",),
    "acquire_sources": ("operator",),
    "decode_population": ("operator",),
    "validate_population": ("operator",),
    "compare_readers": ("operator", "falsifier"),
    "check_population": ("operator",),
    "build_audit_report": ("operator",),
    "qualify_investigation": ("operator", "falsifier"),
    "review_contradictions": ("falsifier",),
    "build_publication_candidate": ("operator",),
    "attest_publication": ("verifier",),
    "promote_publication": ("operator", "verifier"),
}
# Outside the order: an earlier record can be replayed at any time, and a promoted edition can be corrected.
SIDE_PATHS: dict[str, tuple[str, ...]] = {
    "replay_evidence_record": ROLES,
    "replay_evidence_records": ROLES,
    "record_finding": ("falsifier",),
    "review_sheets": ("falsifier",),
    "export_summary": ("operator", "verifier"),
    "open_correction": ("operator",),
}

PACK_UNITS = 4_000  # units in a pack of rows, and pairs in a pack of pairs
PACK_ROWS = 200_000  # a pack of rows also closes after the unit that brings it to this many rows
# A pack of rows or of records also closes after the unit that brings its lines to this many bytes, far under
# what the store takes.
PACK_BYTES = 1 << 28
MAX_UNIT_ROWS = 1_000_000  # a unit is never split, so one with more could not be read back safely
# What the rows of one claim of one unit may take in a record. The other half of MAX_RECORD_BYTES is for the rest:
# a decision (under 2 MiB as text in the record), the published values once more and what a checker adds.
MAX_UNIT_BYTES = MAX_RECORD_BYTES // 2
_UNVERIFIED = 20  # records that a replay of all of them lists

_ROW_KEYS = {"unit_ref", "table", "ref", "values"}
_END = object()
_METHOD_FOR = {"smtlib": "solver", "lean-input": "lean", "exact": "replay"}  # names of Adapters fields


class ReaderAdapter(Protocol):
    """Lab code that knows the units of a population and reads them out of a source file."""

    def expected_units(self, contract: dict[str, Any]) -> Iterable[tuple[str, str]]:
        """Return a (claim_id, unit_ref) pair for every unit each claim covers, each pair once, whether or not
        the unit has data. A claim may cover only some units.
        """
        ...

    def decode(self, raw_path: Path, contract: dict[str, Any]) -> Iterable[dict[str, Any]]:
        """Yield the rows of one source file, which must not be changed.

        A row has exactly unit_ref, table, ref and values. table is a table of the contract, and ref locates the
        row in the file: no two rows of one table and unit have the same one. values maps every declared field of
        the table, no more and no fewer, to the text in the source. A cell the source leaves out is "", which the
        contract must declare as missing if it means that. Keep every stored byte, including outer spaces.
        Bettong reads the text. The rows of a unit serve every claim expected for it.
        """
        ...


class CheckerAdapter(Protocol):
    """Lab code that decides one "lab" claim for one unit."""

    def check(
        self,
        claim_id: str,
        unit_ref: str,
        rows: dict[str, list[dict[str, Any]]],
        contract: dict[str, Any],
    ) -> ClaimResult:
        """Return the result of one claim for one unit, naming this claim_id and unit_ref.

        rows maps each table of the claim to its rows of the unit, in key order, as {"ref", "values"}. values
        holds the fields the claim lists and the keys, each as {"raw", "value", "status", "reason"} with status
        "ok", "missing" or "invalid": value is a rational in lowest terms, or the text of a text field, and is None
        unless ok. The published values go into the evidence from the source, not from this result.
        """
        ...


@dataclass(frozen=True)
class Adapters:
    """The lab code, and the second methods, that a run uses.

    reader decodes source files. checker checks each "lab" claim of each unit; a contract whose claims are all
    "linear" needs none. lean is the LeanBridge for lean-input payloads, and for engine lean. formatter derives publication text and the figure. solver decides smtlib payloads, by run_solver
    unless replaced. replay re-derives lean-input and exact payloads. controls are the negative controls of
    qualification.

    The solver's results must name the contract's solver.engine. A control holds the text rows of one unit for
    one claim, which are read like real data before the checker gets them.
    """

    reader: ReaderAdapter
    checker: CheckerAdapter | None = None
    lean: LeanBridge | None = None
    formatter: FormatterAdapter | None = None
    solver: Solver = run_solver
    replay: ReplayAdapter | None = None
    controls: Sequence[NegativeControl] = ()


@dataclass(frozen=True)
class PhaseResult:
    """What a phase produced: outputs maps names to asset digests, data holds a summary."""

    phase: str
    outputs: dict[str, str]
    data: dict[str, Any]


@dataclass
class _Attempt:
    """One marker and what the coordinator knows about decisions returned before a failure."""

    marker: str
    history: History
    decided: int = 0
    outstanding: int = 0
    local: bool = False


# Jobs served by the coordinator itself can report partial progress even if they raise. A subprocess has
# no such access. Never claim zero while a dispatched job could have made an unreported decision.
_local_attempt: ContextVar[_Attempt | None] = ContextVar("local_attempt", default=None)


@dataclass(frozen=True)
class RunStatus:
    """Advisory checkpoint. Only running a phase can establish whether it passes."""

    phase: str
    next_step: str | None
    roles: tuple[str, ...]
    missing: tuple[str, ...]
    ledger_hash: str | None


@dataclass
class Run:
    """One session's work under one contract. Open it with Run.open, and use it as a context manager.

    Every phase that takes a Run runs the same steps. First, the store must be open for writing, the
    ledger must still hold the head saved in the state, the session's role must allow the phase, the phase
    before it must have produced its digests (phase_out_of_order), and runtime must be left in the budget.
    Then it does its work, and appends one ledger event: ok, blocked or failed. Last, it saves the state with
    the new ledger head and the spend. A failure is recorded the same way and raised again. The state then
    keeps its phase and digests, so a retry starts from the same point. Runtime spent is charged either way.
    """

    contract: dict[str, Any]
    policy: Policy
    store: Store
    ledger: Ledger
    state: RunState
    state_path: Path
    actor: Actor
    adapters: Adapters
    git_revision: str
    usage: Usage
    folder: Path  # of the contract's file: the paths of the second reader's files are relative to it
    workers: Workers = field(default_factory=Workers)  # for the full check of evidence; closed after a phase
    # Reset by the wrapper for each phase: when it began, its ledger action, the outputs to keep if it fails,
    # the ledger head its result depends on (None: any), what to do once its event is in the ledger, and whether
    # the state keeps its phase and digests.
    _started: float = field(default=0.0, init=False, repr=False)
    _action: str = field(default="", init=False, repr=False)
    _kept: dict[str, str] = field(default_factory=dict, init=False, repr=False)
    _judged_on: dict[str, Any] | None = field(default=None, init=False, repr=False)
    _then: Callable[[], None] | None = field(default=None, init=False, repr=False)
    _aside: bool = field(default=False, init=False, repr=False)
    # The re-decider's program, as this phase resolved and hashed it; None until the phase first starts it.
    _program: str | None = field(default=None, init=False, repr=False)
    _attempt: _Attempt | None = field(default=None, init=False, repr=False)
    _stream_lean: dict[str, dict[str, int]] = field(default_factory=dict, init=False, repr=False)
    _stream_marker: str | None = field(default=None, init=False, repr=False)
    _commit_pending: bool = field(default=False, init=False, repr=False)
    _opened_contract: dict[str, Any] = field(init=False, repr=False)

    def __post_init__(self) -> None:
        # A failed phase still belongs to the investigation and engine we opened.
        self._opened_contract = _copy(self.contract)

    @classmethod
    def open(
        cls,
        contract_path: Path,
        *,
        data_root: Path,
        ledger_path: Path,
        actor: Actor,
        adapters: Adapters,
        git_revision: str,
        workers: int | None = None,
        private_capacity: Callable[[], int] | None = None,
    ) -> Self:
        """Open the store and resume from the saved state, or start clean when this contract has none.

        For a sparse synthetic correction, private_capacity must return the store ceiling already
        admitted against the joint budget. Keep that allocation reserved until the run closes.
        The state lives in data_root/state/<contract content sha256>.json, so an edited contract starts
        clean, budgets included. git_revision is the lab's revision, recorded in evidence. data_root must be
        absolute. An investigation has one data root, which it shares with no other. The folder of contract_path
        holds the files of the second reader.

        workers is the number of processes checking evidence packs, from 1 to 256. None uses the usable
        CPUs less two, clamped to that range. Few packs require no workers. Workers import Bettong only.
        The lab's adapters run in this process. A phase stops its workers when it ends. Results, errors and
        every stored byte are the same for any worker count. The count is not stored.

        The next phase is the one after state.phase in PHASES; register_sources when state.phase is empty or
        "open_correction". An exploratory run goes from build_audit_report to build_publication_candidate, and
        ends there. A failed phase leaves state.phase as it was, so the same rule applies. An edition whose
        promotion was cut short is finished by running promote_publication again, while the contract has runtime
        left; after that, promoting a correction under a newer version finishes it too.

        Raises ValidationError: investigation_mismatch (the ledger holds another investigation's events),
        state_mismatch (the state file is not for this contract), store_path_unsafe, and ledger_tampered, also
        when the event that any saved state of this investigation was saved after is gone, and usage_invalid
        (workers). Raises
        PolicyDeniedError (contract_version_frozen: an exploratory contract whose version the ledger pins),
        PreconditionError: write_failed, and data_root_shared when the root holds the state of another
        investigation. Also raises the errors of load_contract, Store, Ledger and RunState.load.
        Side effects: creates the data root and its state folder when missing, and holds the store's writer
        lock until the run is closed.
        """
        processes = Workers(worker_count(workers))
        contract = load_contract(contract_path)
        policy = Policy.from_contract(contract)
        if stream_plan.active(contract):
            stream_plan.configuration(contract, contract_path.absolute().parent)
        elif native.active(contract):
            native.binding(contract)
            native.plan_for(contract)
            native.configuration(contract, contract_path.absolute().parent)
        investigation, sha256 = contract["investigation"], contract_content_sha256(contract)
        ledger = Ledger(ledger_path)
        # Reject an older generation before Store can create, lock or sweep anything.
        prior_events = _events_of(ledger, investigation)
        if native.active(contract):
            native.require(
                all(e.get("engine") == contract["extensions"]["x_native"]["binary"] for e in prior_events),
                "engine_mismatch",
            )
        elif any("engine" in e for e in prior_events):
            native.require(False, "engine_mismatch")
        previous = data_root / "state"
        if previous.is_dir() and not previous.is_symlink():
            for checkpoint in previous.glob("*.json"):
                if checkpoint.is_file() and not checkpoint.is_symlink():
                    RunState.load(checkpoint)
        limit = None
        if stream_plan.delta_mode(contract):
            native.require(callable(private_capacity), "native_binding_invalid")
            assert private_capacity is not None
            limit = private_capacity()
            native.require(type(limit) is int and 0 < limit < 200_000_000_000, "native_binding_invalid")
        else:
            native.require(private_capacity is None, "native_unsupported")
        store = Store(data_root, max_total_bytes=limit)
        try:
            if limit is not None:
                store._reserve(1)
            state_path = _state_folder(store.root) / f"{sha256}.json"
            events = _events_of(ledger, investigation)
            if contract["mode"] == "exploratory" and frozen_as(events, contract["version"]) is not None:
                raise PolicyDeniedError(
                    f"version {contract['version']} of this contract is frozen in the ledger",
                    code="contract_version_frozen",
                    next_action="Restore the frozen file, or run freeze_contract if it was cut short. To explore "
                    "something else, raise the version.",
                )
            # Every state, because an edit of the contract must not hide a rolled-back ledger.
            for path in sorted(state_path.parent.glob("*.json")):
                saved = RunState.load(path)
                if saved.investigation != investigation:
                    raise PreconditionError(
                        f"the data root holds saved state of another investigation: {path}",
                        code="data_root_shared",
                        next_action="Use a data root of its own for each investigation.",
                    )
                ledger.verify(saved.ledger_head)
            state = RunState.load(state_path) if state_path.exists() else RunState(investigation, sha256)
            if state.contract_content_sha256 != sha256:
                raise ValidationError(
                    f"run state is not for this contract: {state_path}",
                    code="state_mismatch",
                    next_action="Restore the state file saved for this contract, or remove it to start clean.",
                )
            usage = Usage.from_dict(state.counters)
            if stream_plan.active(contract) and not stream_plan.delta_mode(contract):
                from bettong import stream_candidate

                state = stream_candidate.resume(store, ledger, state, state_path, events, contract=contract)
        except BaseException:
            store.close()
            raise
        return cls(
            contract,
            policy,
            store,
            ledger,
            state,
            state_path,
            actor,
            adapters,
            git_revision,
            usage,
            contract_path.absolute().parent,
            processes,
        )

    def status(self) -> RunStatus:
        """Read the recorded checkpoint and known blockers without running a phase or adapters."""
        self.store.require_writer()
        _require_contract_identity(self)
        self.ledger.verify(self.state.ledger_head)
        events = _events_of(self.ledger, self.state.investigation)
        head = events[-1]["hash"] if events else None
        phase = self.state.phase
        exploratory = self.contract["mode"] == "exploratory"
        current = _current(self)
        pin = self.state.contract_content_sha256
        frozen = frozen_as(events, self.contract["version"])
        missing: list[str] = []
        step: str | None
        if self._commit_pending:
            step = "reopen"
            missing.append("write_failed")
        elif (
            current
            and current["inputs"]["contract"] == pin
            and self.state.digests.get("supersedes") != current["outputs"]["edition"]
        ):
            streaming = stream_plan.active(self.contract)
            pointer = self.store.get_pointer("stream_latest" if streaming else "latest")
            pending = pointer != current["outputs"]["edition"]
            if streaming:
                pending = _delivery_pending(self.state, current, pointer, head)
            if pending:
                step = "resume_delivery" if streaming else "promote_publication"
                missing.append("edition_committed")
            else:
                step = None
        elif not exploratory and frozen is not None and frozen != pin:
            step = "restore_contract"
            missing.append("contract_version_frozen")
        elif (
            not exploratory
            and current
            and _version_of(self, current["inputs"]["contract"]) > self.contract["version"]
        ):
            step = "restore_contract"
            missing.append("contract_version_older")
        elif not exploratory and frozen is None:
            step = "freeze_contract"
        elif not exploratory and current and "supersedes" not in self.state.digests:
            step = "open_correction"
        elif phase in ("", "open_correction"):
            step = "register_sources"
        elif exploratory and phase == "build_audit_report":
            step = "build_publication_candidate"
        elif exploratory and phase == "build_publication_candidate":
            step = None
        elif phase in ("qualify_investigation", "review_contradictions"):
            entries = _review_list(self, self.state.digests)
            recent = events
            if stream_plan.delta_mode(self.contract):
                terminal = next(_proofs(self, "check_population"), None)
                if terminal is None or "stream_transition" not in terminal["outputs"]:
                    raise PreconditionError("Missing corrected population", code="phase_out_of_order")
                recent = events[terminal["seq"] :]
            try:
                findings.check_selection(self.store, recent, self.contract, entries)
            except BlockedError as error:
                step = "review_contradictions"
                missing.append(error.code)
            else:
                step = "build_publication_candidate"
        elif phase in PHASES and phase != "promote_publication":
            order = tuple(PHASES)
            step = order[order.index(phase) + 1]
        else:
            raise ValidationError("Unrecognized checkpoint", code="state_mismatch")
        roles = (PHASES | SIDE_PATHS).get(step, ()) if step else ()
        if (
            step in ("restore_contract", "resume_delivery")
            or (step == "promote_publication" and stream_plan.active(self.contract))
            or (
                step in ("compare_readers", "qualify_investigation") and stream_plan.delta_mode(self.contract)
            )
        ):
            roles = ("operator",)
        if roles and self.actor.role not in roles:
            missing.append("role_not_allowed")
        if step in PHASES or step in SIDE_PATHS:
            assert step is not None
            try:
                if not exploratory and _has_example(self.contract) and step != "freeze_contract":
                    example = _pinned_example(self, events)
                    if example and example[1]["actor"]["session_id"] == self.actor.session_id:
                        raise _separate_session()
                if step == "review_contradictions":
                    findings.independent(events, self.actor.session_id)
                if step == "attest_publication" and self.actor.session_id in _operating_sessions(self):
                    raise _separate_session()
            except PolicyDeniedError as error:
                missing.append(error.code)
            if step != "freeze_contract":
                try:
                    _established(self, step)
                    replace(self.usage).charge(self.policy, runtime_seconds=1)
                except (PreconditionError, PolicyDeniedError) as error:
                    missing.append(error.code)
        if self.ledger.head() != ({"seq": events[-1]["seq"], "hash": head} if events else None):
            raise PreconditionError("Ledger changed during status check", code="ledger_moved")
        return RunStatus(phase, step, roles, tuple(missing), head)

    def __enter__(self) -> Self:
        """Return the open run."""
        return self

    def __exit__(
        self, kind: type[BaseException] | None, error: BaseException | None, trace: TracebackType | None
    ) -> None:
        """Stop the workers and close the store."""
        try:
            self.workers.close()
        finally:
            self.store.close()


def _delivery_pending(
    state: RunState, event: Mapping[str, Any], pointer: str | None, head: str | None
) -> bool:
    """Private delivery can set the pointer before saving the promotion checkpoint."""
    edition = event["outputs"]["edition"]
    # A corrected delivery binds the paired inventory on the attempt only.
    inputs = {k: v for k, v in event["inputs"].items() if k != "paired_inventory"}
    saved = {"contract": state.contract_content_sha256, **state.digests}
    if (
        state.phase == "promote_publication"
        and state.ledger_head == {"seq": event["seq"], "hash": event["hash"]}
        and pointer == edition
        and saved == {**inputs, **event["outputs"]}
    ):
        return False
    if (
        state.phase == "attest_publication"
        and event["hash"] == head
        and state.ledger_head == {"seq": event["seq"] - 1, "hash": event["prev_hash"]}
        and inputs == saved
        and pointer in (state.digests.get("supersedes"), edition)
    ):
        return True
    raise ValidationError("Inconsistent private delivery checkpoint", code="state_mismatch")


def _state_folder(root: Path) -> Path:
    folder = root / "state"
    try:
        folder.mkdir(mode=0o700, exist_ok=True)
        sync_directory(root)
    except OSError as error:
        raise PreconditionError(
            f"cannot create {folder}: {error.strerror}",
            code="write_failed",
            next_action="Check that the data root is writable and holds no other entry named state.",
        ) from error
    if folder.is_symlink():
        raise ValidationError(
            f"unsafe path in the store: {folder}",
            code="store_path_unsafe",
            next_action="Replace the symlink with a real directory.",
        )
    return folder


def _events_of(ledger: Ledger, investigation: str) -> list[dict[str, Any]]:
    """Return the ledger's events, after checking that they all belong to investigation."""
    events = ledger.events()
    if any(event["investigation"] != investigation for event in events):
        raise ValidationError(
            f"ledger {ledger.path} holds events of an investigation other than {investigation!r}",
            code="investigation_mismatch",
            next_action="Use the ledger that belongs to this investigation. Keep one ledger for each.",
        )
    return events


def _guarded[T](
    phase: str,
    work: Callable[[], T],
    record: Callable[[BettongError], None],
    *,
    sensitive: Callable[[], bool] | None = None,
) -> T:
    """Return work(). When it fails, pass the error to record, then raise it.

    An unexpected exception is replaced by an "internal" error that names only its type. An interrupt is raised
    as it is and recorded as "interrupted", unless its __cause__ is a BettongError that judged something: a Pool
    links the two when Ctrl-C comes while it stops its workers for that error, which is then what is recorded.
    If recording fails too, the raised error carries a note.
    """
    try:
        return work()
    except BaseException as error:
        raised = error
    # Outside the handler, so that a replaced exception, whose text can hold data, is not chained.
    # An interrupt casts no doubt on an attestation, so it must not take a finding's place. Only __cause__: Python
    # sets __context__ to whatever is being handled up the stack, a caller's or a lab's own error included.
    cause = raised.__cause__ if isinstance(raised, KeyboardInterrupt) else None
    failure = cause if isinstance(cause, BettongError) and cause.code not in NOT_JUDGED else raised
    if not isinstance(failure, BettongError):
        interrupted = not isinstance(raised, Exception)
        failure = BettongError(
            f"{phase} was stopped by {type(raised).__name__}",
            code="interrupted" if interrupted else "internal",
            next_action="Run the phase again." if interrupted else "Report this as a fault in Bettong.",
            retryable=interrupted,
        )
        if not interrupted:
            raised = failure
    if sensitive is not None and sensitive():
        clean = type(failure)(
            "The private phase failed.",
            code=failure.code,
            next_action="Check the error code and private inputs.",
            retryable=failure.retryable,
        )
        if isinstance(raised, BettongError):
            raised = clean
        elif cause is failure:
            raised.__cause__ = clean
        failure = clean
    try:
        record(failure)
    except Exception as problem:
        reason = problem.code if isinstance(problem, BettongError) else type(problem).__name__
        raised.add_note(f"This failure could not be fully recorded in the ledger and run state: {reason}")
    raise raised


def _append(
    ledger: Ledger,
    contract: Mapping[str, Any],
    actor: Actor,
    phase: str,
    action: str,
    *,
    inputs: Mapping[str, str],
    outputs: Mapping[str, str] | None = None,
    error: BettongError | None = None,
    expected_head: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Append the event that ends a phase, and return the ledger head after it."""
    status = "ok" if error is None else "blocked" if isinstance(error, BlockedError) else "failed"
    identity = {}
    if native.active(contract):
        engine = native.binding(contract)
        identity["engine"] = engine.sha256
    event = ledger.append(
        {
            **identity,
            "investigation": contract["investigation"],
            "phase": phase,
            "actor": actor.to_dict(),
            "action": action,
            "status": status,
            "inputs": dict(inputs),
            "outputs": dict(outputs or {}),
            "error": None if error is None else error.to_dict(),
        },
        expected_head=expected_head,
    )
    return {"seq": event["seq"], "hash": event["hash"]}


def _require_role(phase: str, actor: Actor) -> None:
    allowed = (PHASES | SIDE_PATHS)[phase]
    if actor.role not in allowed:
        raise PolicyDeniedError(
            f"role {actor.role} may not run {phase}",
            code="role_not_allowed",
            next_action=f"Have an agent in this role run it: {' or '.join(allowed)}.",
        )


def _phase[**P](
    work: Callable[Concatenate[Run, P], PhaseResult],
) -> Callable[Concatenate[Run, P], PhaseResult]:
    """Make work, named after an entry of PHASES or SIDE_PATHS, a recorded phase.

    Before work: the ledger must still hold the head in the state (a failure here is raised without being
    recorded, because that ledger cannot be trusted), the role must be allowed, the preceding phase must have
    produced the digests in the state, and runtime must be left. After work: one ledger event, then what work
    left to do once it is recorded, then the state.
    A success replaces the digests of this phase and drops those of later ones. A failure keeps the state's
    phase and digests, and saves only the counters and the new head. So do a replay, and a promotion that
    finishes an edition from the ledger alone.
    """
    phase = work.__name__

    @wraps(work)
    def run_phase(run: Run, *args: P.args, **kwargs: P.kwargs) -> PhaseResult:
        run.store.require_writer()  # a closed run has no lock, so it must not touch the state file
        if run._commit_pending:
            raise PreconditionError(
                "the candidate commitment has not been reconciled with saved state",
                code="write_failed",
                next_action="Close the run and reopen it to recover the committed candidate.",
            )
        run.ledger.verify(run.state.ledger_head)
        opening = stream_plan.active(run._opened_contract) and phase == "open_correction"
        continuing = not opening and stream_plan.delta_mode(run._opened_contract)
        successor = continuing and phase == "check_population"
        replacement = continuing and phase == "promote_publication"
        followup = continuing and phase in (
            "build_audit_report",
            "qualify_investigation",
            "review_sheets",
            "review_contradictions",
            "build_publication_candidate",
            "attest_publication",
        )
        if not successor and not opening and not followup and phase != "promote_publication":
            native.require(kwargs.get("private_hourly") is None, "native_unsupported")
        if replacement:
            delivery = kwargs.get("private_hourly")
            native.require(
                isinstance(delivery, stream_replacement.Request) and kwargs.get("allow_private") is True,
                "native_unsupported",
            )
            assert isinstance(delivery, stream_replacement.Request)
            stream_replacement.preflight(run, delivery)
        elif followup:
            receipt = kwargs.get("private_hourly")
            native.require(isinstance(receipt, stream_followup.Request), "native_unsupported")
            assert isinstance(receipt, stream_followup.Request)
            stream_followup.require(run, receipt, phase)
            if phase == "attest_publication":
                _corrected_subject(run, kwargs.get("trusted_claim"), kwargs.get("trusted_head"))
            native.require(run.state.counters == run.usage.to_dict())
        elif successor:
            request = kwargs.get("private_hourly")
            native.require(isinstance(request, stream_correction.Request), "native_unsupported")
            assert isinstance(request, stream_correction.Request)
            stream_successor.preflight(run, request)
            native.require(run.state.counters == run.usage.to_dict())
        elif continuing:
            stream_correction.require_opening(run, phase)
            native.require(run.state.counters == run.usage.to_dict())
        elif opening:
            request = kwargs.get("private_hourly")
            native.require(isinstance(request, stream_correction.Request), "native_unsupported")
            assert isinstance(request, stream_correction.Request)
            stream_correction.preflight(run, request)
        elif stream_plan.active(run._opened_contract) and _current(run) is not None:
            raise PreconditionError(
                "A private hourly edition has already been committed.",
                code="edition_committed",
                next_action="Check the delivery or resume it against the trusted promotion event.",
            )
        run._action = f"run {run._opened_contract['mode']}"  # exploratory findings are tagged in the ledger
        run._kept, run._judged_on, run._then, run._aside, run._program = {}, None, None, False, None
        run._stream_lean = {}
        inputs = {"contract": run.state.contract_content_sha256}
        bind_early = (
            replacement or followup and phase in ("build_publication_candidate", "attest_publication")
        )
        if bind_early:
            # Even an interruption during the first example check must leave
            # a retry bound to the same qualified inputs.
            inputs.update(_established(run, phase))
        if phase in (
            "review_contradictions",
            "record_finding",
            "review_sheets",
            "build_publication_candidate",
            "attest_publication",
            "export_summary",
            "promote_publication",
        ):
            run._judged_on = run.ledger.head() or {}
        run._attempt = None
        run._stream_marker = None
        committed: RunState | None = None
        prepared: dict[str, str] | None = None
        run._started = time.monotonic()

        def append(outputs: Mapping[str, str], error: BettongError | None = None) -> dict[str, Any]:
            # Bind the operator-supplied inventory even on an early failure. It
            # belongs to the attempt, not the verifier's saved predecessor state.
            event_inputs = inputs
            if replacement:
                assert isinstance(delivery, stream_replacement.Request)
                event_inputs = {**inputs, "paired_inventory": delivery.inventory}
            if run._stream_marker is not None:
                inputs["results_started"] = run._stream_marker
                if error is not None:
                    # No subprocess failure can prove a zero-decision attempt.
                    outputs = {**outputs, "decided": run.store.put_asset({"decided": None})}
            if run._attempt is not None:
                inputs["results_started"] = run._attempt.marker
                if error is not None:
                    decided = None if run._attempt.outstanding else run._attempt.decided
                    outputs = {**outputs, "decided": run.store.put_asset({"decided": decided})}
            return _append(
                run.ledger,
                run._opened_contract,
                run.actor,
                phase,
                run._action,
                inputs=event_inputs,
                outputs=outputs,
                error=error,
                expected_head=run._judged_on if error is None or continuing else None,
            )

        def attempt() -> PhaseResult:
            nonlocal committed, prepared
            try:
                _require_contract_identity(run)
                if _has_example(run.contract):
                    if phase in ("compare_readers", "qualify_investigation"):
                        inputs["example_file"] = run.contract["example"]["sha256"]
                    if run.contract["mode"] != "exploratory":
                        events = _events_of(run.ledger, run.contract["investigation"])
                        pinned = _pinned_example(run, events)
                        if pinned and pinned[1]["actor"]["session_id"] == run.actor.session_id:
                            raise _separate_session()
                _require_role(phase, run.actor)
                if stream_plan.active(run.contract):
                    # Never pass a streaming edition to the small-frame evidence or promotion paths.
                    native.require(
                        phase
                        in (
                            "open_correction",
                            "register_sources",
                            "acquire_sources",
                            *stream_lifecycle.PHASES,
                            "check_population",
                            "build_audit_report",
                            "qualify_investigation",
                            "review_sheets",
                            "review_contradictions",
                            "build_publication_candidate",
                            "attest_publication",
                            "promote_publication",
                        ),
                        "native_unsupported",
                    )
                    run._judged_on = run.ledger.head() or {}
                if stream_plan.active(run.contract) and phase == "review_sheets":
                    inputs.update(_established(run, "review_contradictions"))
                elif not bind_early:
                    inputs.update(_established(run, phase))
                reviewing = stream_plan.active(run.contract) and phase in (
                    "review_sheets",
                    "review_contradictions",
                    "build_publication_candidate",
                    "attest_publication",
                )
                if (
                    reviewing
                    and phase in ("build_publication_candidate", "attest_publication")
                    and run.adapters.formatter is not None
                ):
                    run._action = "check hourly formatter"
                    raise ValidationError(
                        "The streaming profile requires the built-in CSV projection.",
                        code="stream_formatter_unsupported",
                        next_action="Reopen the investigation without a custom formatter.",
                    )
                if phase in ("build_audit_report", "qualify_investigation") or reviewing:
                    _check_second_identity(run)
                _time_left(run)
                pins = (
                    phase in ("check_population", "qualify_investigation", "attest_publication") or reviewing
                )
                if pins:
                    check_checker(run.contract, run.adapters.checker)
                try:
                    result = work(run, *args, **kwargs)
                finally:
                    if pins:
                        check_checker(run.contract, run.adapters.checker)
                if run._program is not None:  # still the program that was started, before anything has passed
                    check_program((run._program,), run.contract["solver"]["independent"]["command_sha256"])
                _time_left(run)
            finally:
                _charge_runtime(run)
            _require_contract_identity(run)
            if replacement:
                assert isinstance(delivery, stream_replacement.Request)
                native.require(
                    run.ledger.head() == run._judged_on == run.state.ledger_head
                    and run.store.get_pointer("stream_latest") == delivery.paired.previous.edition
                    and time.monotonic() < delivery.deadline
                )
            elif followup:
                assert isinstance(receipt, stream_followup.Request)
                stream_followup.require(run, receipt, phase)
            elif continuing and not successor:
                stream_correction.require_opening(run, phase)
            if successor:
                native.require(
                    run._stream_marker is not None
                    and run.ledger.head() == run._judged_on
                    and run.store.get_pointer("stream_latest") == run.state.digests["supersedes"]
                )
            checkpoint = phase + "_charge" if continuing else None
            if (
                not continuing
                and phase == "build_publication_candidate"
                and "stream_candidate" in result.outputs
            ):
                checkpoint = "stream_checkpoint"
            elif not continuing and phase == "attest_publication" and "stream_verification" in result.outputs:
                checkpoint = "verification_checkpoint"
            elif phase == "open_correction" and "stream_history" in result.outputs:
                checkpoint = "correction_checkpoint"
            elif phase == "promote_publication" and "destination" in result.outputs:
                checkpoint = "delivery_checkpoint"
                # Delivery rereads the committed files after the durable decision. Count it
                # separately, including the checkpoint, append and lock wait.
                run._started = time.monotonic()
                _time_left(run)
            if checkpoint:
                # Persist the charged predecessor before the single durable commitment.
                run.state = replace(run.state, counters=run.usage.to_dict(), ledger_head=run._judged_on)
                run.state.save(run.state_path)
                result.outputs[checkpoint] = digest_of(asdict(run.state))
                if continuing or checkpoint in ("delivery_checkpoint", "correction_checkpoint"):
                    native.require(run.store.put_asset(asdict(run.state)) == result.outputs[checkpoint])
                prepared = dict(result.outputs)
                run._commit_pending = True
            if checkpoint == "delivery_checkpoint":
                try:
                    _time_left(run)
                    head = append(result.outputs)
                    assert run._then is not None
                    with run.ledger.unchanged(head):
                        run._then()
                        _time_left(run)
                finally:
                    _charge_runtime(run)
            else:
                head = append(result.outputs)
            if checkpoint != "delivery_checkpoint" and run._then is not None:
                if phase in ("promote_publication", "export_summary", "review_sheets"):
                    with run.ledger.unchanged(head):
                        run._then()
                else:
                    run._then()
            state = replace(run.state, counters=run.usage.to_dict(), ledger_head=head)
            if not run._aside:
                digests = {**inputs, **result.outputs}
                del digests["contract"]
                state = replace(state, phase=phase, digests=digests)
            if run._stream_marker is not None or prepared is not None:
                committed = state
            state.save(run.state_path)
            run.state = state
            run._commit_pending = False
            return result

        def record(error: BettongError) -> None:
            if committed is not None:
                # The durable terminal already exists. Retry only the state write
                # under its exact head and report the original persistence error.
                with run.ledger.unchanged(committed.ledger_head or {}):
                    committed.save(run.state_path)
                    run.state = committed
                    run._commit_pending = False
                return
            if prepared is not None and run._judged_on is not None:
                # An interrupt may land after fsync but before append returns.
                # Leave the charged checkpoint in place for verified recovery.
                later = run.ledger.events()[run._judged_on["seq"] :]
                if any(
                    e["phase"] == phase and e["status"] == "ok" and e["outputs"] == prepared for e in later
                ):
                    if "delivery_checkpoint" in prepared:
                        # Retain time spent after the append. Recovery checks the
                        # same predecessor and allows only the runtime to advance.
                        run.state = replace(run.state, counters=run.usage.to_dict())
                        run.state.save(run.state_path)
                    return
            if run._stream_marker is not None:
                # A terminal append may have failed after writing the event.
                # Never add a contradictory second terminal to the same start.
                if any(
                    e["phase"] == "check_population"
                    and e["inputs"].get("results_started") == run._stream_marker
                    for e in run.ledger.events()
                ):
                    return
            if continuing and run._commit_pending and prepared is None:
                # The reservation append may have reached disk. Resume it
                # against the trusted event instead of appending again.
                return
            if continuing:
                # A failed attempt must also survive a crash after its ledger append.
                if successor and run._stream_marker is not None:
                    native.require(run.ledger.head() == run._judged_on)
                    run.state = replace(run.state, ledger_head=run._judged_on)
                run._judged_on = run.state.ledger_head
                run.state = replace(run.state, counters=run.usage.to_dict())
                run.state.save(run.state_path)
                charge = run.store.put_asset(asdict(run.state))
                kept = (
                    run._kept
                    if phase == "qualify_investigation"
                    and isinstance(error, BlockedError)
                    and error.code == "not_qualified"
                    else {}
                )
                run._kept = {**kept, phase + "_charge": charge}
                run._commit_pending = True
            try:
                run.state = replace(run.state, ledger_head=append(run._kept, error))
            finally:  # what was spent stays spent, even when the ledger refuses the event
                run.state = replace(run.state, counters=run.usage.to_dict())
                run.state.save(run.state_path)
            run._commit_pending = False

        try:
            return _guarded(phase, attempt, record, sensitive=lambda: _sensitive_phase(run, phase))
        finally:
            run._attempt = None
            run._stream_marker = None
            run.workers.close()  # once the event is recorded: a Ctrl-C while they stop changes nothing in it

    return run_phase


def _established(run: Run, phase: str) -> dict[str, str]:
    """Return the digests in the state that phase builds on, proven by the event of the phase before it.

    An exploratory candidate follows the audit, without qualification. The first phase builds on nothing, or
    on the edition that open_correction named. A promotion that was cut short needs only the ledger. Raises
    PreconditionError (phase_out_of_order).
    """
    if phase in SIDE_PATHS:
        return {}
    order = list(PHASES)
    previous = order[order.index(phase) - 1]
    exploratory = run.contract["mode"] == "exploratory"
    if phase == "build_publication_candidate":
        # A review may be empty or split among sessions. Rebuild its proof from all findings.
        previous = "build_audit_report" if exploratory else "qualify_investigation"
    ready = True
    if previous == "freeze_contract":
        events = _events_of(run.ledger, run.contract["investigation"])
        pinned = frozen_as(events, run.contract["version"])
        ready = exploratory or pinned == run.state.contract_content_sha256
        if ready and "supersedes" not in run.state.digests:
            return {}
    proof = next(_proofs(run, "open_correction" if previous == "freeze_contract" else previous), None)
    if proof is None and phase == "promote_publication" and _cut_short(run):
        return {}
    if not ready or proof is None:
        raise PreconditionError(
            f"{phase} needs a recorded result of {previous} under this contract",
            code="phase_out_of_order",
            next_action=f"Run {previous} first. The order is: {', '.join(order)}.",
        )
    used = {**proof["inputs"], **proof["outputs"]}
    del used["contract"]
    return used


def _proofs(run: Run, phase: str) -> Iterator[dict[str, Any]]:
    """Yield the events, newest first, that prove the state's result of phase.

    Such an event is "ok", under this contract, and every digest it read or wrote is still the one in the
    state. What it read was proven the same way, so one event covers the whole chain.
    """
    known = {"contract": run.state.contract_content_sha256, **run.state.digests}
    for event in reversed(_events_of(run.ledger, run.contract["investigation"])):
        used = {**event["inputs"], **event["outputs"]}
        if (
            (event["phase"], event["status"]) == (phase, "ok")
            and "contract" in used
            and used.items() <= known.items()
        ):
            yield event


def _check_second_identity(run: Run) -> None:
    """Require the comparison and state to identify the current unlisted executable."""
    settings = run.contract["second_reader"]
    if "none_because" in settings:
        return
    if settings["command"][0] in {item["path"] for item in settings["files"]}:
        program_sha256(run.folder, settings["files"])
        return
    pinned = run.state.digests.get("second_reader_program")
    proof = next(_proofs(run, "compare_readers"), None)
    if pinned is None or proof is None or proof["outputs"].get("second_reader_program") != pinned:
        raise ValidationError(
            "the comparison does not identify the second reader's program",
            code="command_changed",
            next_action="Run every phase again from compare_readers.",
        )
    check_started_program(settings["command"], pinned)


def _time_left(run: Run) -> float:
    """Return the runtime seconds the phase may still use. Raises PolicyDeniedError (budget_exceeded)."""
    elapsed = time.monotonic() - run._started
    replace(run.usage).charge(run.policy, runtime_seconds=int(elapsed) + 1)  # on a copy: charged at the end
    return run.policy.max_runtime_seconds - run.usage.runtime_seconds - elapsed


def _charge_runtime(run: Run) -> None:
    # Not Usage.charge, which records nothing when the cap is passed.
    spent = int(time.monotonic() - run._started) + 1
    left = run.policy.max_runtime_seconds - run.usage.runtime_seconds
    run.usage.runtime_seconds += max(0, min(spent, left))


def _load(run: Run, name: str) -> Any:
    return run.store.get_asset(run.state.digests[name])


def freeze_contract(contract_path: Path, *, ledger: Ledger, actor: Actor) -> PhaseResult:
    """Freeze a contract file in place, and pin its version and content hash in the ledger.

    The files of the second reader, beside the contract, must have the hashes it lists. A version that the ledger
    has not pinned is first held against its documents and quotes and, unless it has none, its worked example
    (_check_before_freezing gives the order); data then holds example_event, the number of the record_example event
    relied on. No file of a pinned version is read for this.

    An exploratory contract becomes frozen. A prospective one stays prospective, and needs a freeze event for
    the version before it. The result has the output "contract", the content hash. The event is written
    before the file, so after a crash in between the same call writes the file. A contract that is already
    frozen in the file and the ledger is left alone, and one frozen only in the file gets its event. This call
    sees no run state, so it cannot notice that a ledger lost its last events; the next Run.open does.

    Raises PolicyDeniedError: role_not_allowed, and contract_version_frozen when the ledger pins other content
    for this version. Raises PreconditionError: previous_version_not_frozen, and ledger_moved
    (retryable) when another event was added since the ledger was read. Raises ValidationError
    (investigation_mismatch, second_reader_changed, document_changed, citation_not_found, example_changed,
    example_missing, worked_example_mismatch, example_objection, example_incomplete, reading_not_supported),
    PolicyDeniedError (same_session, for the example's author), and the errors of load_json, validate_contract,
    Ledger and write_atomic.
    Side effects: appends one event, also for a failure, and replaces the file. A draft that would not be a
    valid contract once frozen, or a ledger of another investigation, is refused before either is touched.
    """
    draft = load_json(contract_path)
    validate_instance("contract", draft)
    head = ledger.head() or {}  # read before anything is judged
    events = _events_of(ledger, draft["investigation"])
    version = draft["version"]
    action = _freeze_action(version)
    inputs = {"draft": contract_content_sha256(draft)}
    sealed = _sealed(draft)
    sha256 = sealed["content_sha256"]
    validate_contract(sealed)
    if stream_plan.active(sealed):
        stream_plan.configuration(sealed, contract_path.absolute().parent)
    elif native.active(sealed):
        native.binding(sealed)
        native.plan_for(sealed)
        native.configuration(sealed, contract_path.absolute().parent)

    def freeze() -> PhaseResult:
        _require_role("freeze_contract", actor)
        if "content_sha256" in draft:
            validate_contract(draft)
        program_sha256(contract_path.parent, sealed["second_reader"]["files"])
        if sealed["mode"] == "prospective":
            before = frozen_as(events, version - 1)
            if before is None:
                raise PreconditionError(
                    f"prospective version {version} needs version {version - 1} to be frozen in the ledger",
                    code="previous_version_not_frozen",
                    next_action="Freeze the version before it, or correct the version number.",
                )
            inputs["previous"] = before
        pinned = frozen_as(events, version)
        if pinned not in (None, sha256):
            raise PolicyDeniedError(
                f"the ledger pins other content for version {version} of this contract",
                code="contract_version_frozen",
                next_action="Restore the frozen text, or raise the version to make a new contract.",
            )
        outputs = {"contract": sha256}
        for index, policy in enumerate(privacy.document_restrictions(sealed["documents"])):
            outputs[f"restricted/{policy['sha256']}/{index}"] = digest_of(policy)
        data = {"version": version, "mode": sealed["mode"]}
        if pinned is None:  # a pinned version is left alone, and no document or example of it is read
            _check_sources_on_disk(contract_path.parent, sealed)
            if _has_example(sealed):
                data["example_event"] = _check_before_freezing(
                    contract_path.parent, sealed, events, actor, inputs
                )
            _append(
                ledger,
                draft,
                actor,
                "freeze_contract",
                action,
                inputs=inputs,
                outputs=outputs,
                expected_head=head,
            )
        if draft != sealed:
            write_atomic(contract_path, canonical_json_bytes(sealed) + b"\n")
        return PhaseResult("freeze_contract", outputs, data)

    def record(error: BettongError) -> None:
        _append(ledger, draft, actor, "freeze_contract", action, inputs=inputs, error=error)

    return _guarded(
        "freeze_contract",
        freeze,
        record,
        sensitive=lambda: any(d.get("restricted") for d in sealed["documents"]),
    )


def _freeze_action(version: int) -> str:
    return f"freeze version {version}"


def frozen_as(events: Iterable[Mapping[str, Any]], version: int) -> str | None:
    """Return the content hash that the first freeze of version pinned, or None when none was recorded.

    events are ledger events of one investigation, in order, as Ledger.events returns them. Only an ok
    freeze_contract event for this version counts. Pure: it reads its arguments and changes nothing.
    """
    wanted = ("freeze_contract", _freeze_action(version), "ok")
    return next(
        (
            event["outputs"].get("contract")
            for event in events
            if (event["phase"], event["action"], event["status"]) == wanted
        ),
        None,
    )


def draft_contract(path: Path) -> dict[str, Any]:
    """Read a draft for the example author, checking only the tables, claims and document list.

    The rest may be incomplete. Raises the errors of load_json, validate_author_draft, rules_of and
    check_listed. No side effects.
    """
    draft: dict[str, Any] = load_json(path)
    validate_author_draft(draft)
    rules_of(draft["tables"], draft["claims"])
    check_listed(draft["documents"])
    return draft


def _sealed(draft: Mapping[str, Any]) -> dict[str, Any]:
    """Return a contract as freeze_contract stamps it: an exploratory one becomes frozen."""
    sealed = {**draft, "mode": "frozen" if draft["mode"] == "exploratory" else draft["mode"]}
    return {**sealed, "content_sha256": contract_content_sha256(sealed)}


# The worked example. Messages and ledger events hold places only, never data or a number of the contract.

_PLACES = 50  # places that a message lists
_AFTER_MISMATCH = ("worked_example_mismatch", "example_objection")


def _has_example(contract: Mapping[str, Any]) -> bool:
    return "file" in contract["example"]


def _listed_places(found: Sequence[str]) -> str:
    more = f"; and {len(found) - _PLACES} more" if len(found) > _PLACES else ""
    return "; ".join(found[:_PLACES]) + more


def _mismatch(found: Sequence[str]) -> ValidationError:
    return ValidationError(
        f"the worked example does not agree, at {len(found)} place(s): {_listed_places(found)}",
        code="worked_example_mismatch",
        next_action="Read the documents at these places and find out which side is wrong. Do not edit either to "
        "match the other.",
    )


def _incomplete(found: Sequence[str]) -> ValidationError:
    return ValidationError(
        f"the worked example lacks something, at {len(found)} place(s): {_listed_places(found)}",
        code="example_incomplete",
        next_action="Have the author add what is listed, working it out from the documents.",
    )


def _changed_example() -> ValidationError:
    return ValidationError(
        "the worked example or one of its files is missing or changed",
        code="example_changed",
        next_action="Restore the files beside the contract, or list the new hash in a new contract version.",
    )


def _check_sources_on_disk(folder: Path, contract: Mapping[str, Any]) -> None:
    """Check the documents of a contract and their copies beside it, and that each quote stands in its copy.

    Raises the errors of documents.check_documents and documents.check_citations. No side effects.
    """
    if contract["documents"]:
        check_citations(contract["claims"], check_documents(folder, contract["documents"]))


def _beside(listed: str, name: str) -> str:
    return str(PurePosixPath(listed).parent / name)  # a raw file of an example lies beside it


def _read_example(folder: Path, contract: Mapping[str, Any]) -> dict[str, Any]:
    """Return the contract's worked example, after checking its hash and those of the raw files it names.

    Raises ValidationError (example_changed, invalid_json, schema_invalid). No side effects.
    """
    listed = contract["example"]["file"]
    data = read_listed(folder, listed, contract["example"]["sha256"], keep=True)
    if data is None:
        raise _changed_example()
    example: dict[str, Any] = expand_example(loads_strict(data))
    for name, sha256 in example_files(example).items():
        if read_listed(folder, _beside(listed, name), sha256) is None:
            raise _changed_example()
    return example


def _other_work(events: Iterable[Mapping[str, Any]], session: str) -> Iterator[Mapping[str, Any]]:
    """Yield the session's other work. An attempt refused before work began cannot taint an example."""
    for event in events:
        if event["actor"]["session_id"] != session or event["phase"] == "record_example":
            continue
        if event["status"] == "failed" and event["error"]["code"] in ("role_not_allowed", "same_session"):
            continue
        yield event


def _missing_record() -> ValidationError:
    return ValidationError(
        "the ledger has no matching record of this example by its author for these tables, claims and documents",
        code="example_missing",
        next_action="Have the author record the example. After a contract correction the original session "
        "must record the unchanged example again.",
    )


def _recorded(events: Iterable[Mapping[str, Any]], sha256: str, digest: str) -> Mapping[str, Any]:
    """Find a successful record of this example for this rule. Raises ValidationError (example_missing)."""
    wanted = {"example": sha256, "rules_digest": digest}
    for event in reversed(list(events)):
        if (event["phase"], event["status"], event["outputs"]) == ("record_example", "ok", wanted):
            if event["actor"]["role"] == "scaffolder":
                return event
    raise _missing_record()


def _pinned_example(
    run: Run, events: Sequence[Mapping[str, Any]]
) -> tuple[Mapping[str, Any], Mapping[str, Any]] | None:
    """Resolve the record by the hash in the first freeze of this version. Later records cannot replace it."""
    wanted = ("freeze_contract", _freeze_action(run.contract["version"]), "ok")
    for at, freeze in enumerate(events):
        if (freeze["phase"], freeze["action"], freeze["status"]) != wanted:
            continue
        if freeze["outputs"].get("contract") != run.state.contract_content_sha256:
            return None
        sha256, digest = run.contract["example"]["sha256"], rules_digest(run.contract)
        inputs = freeze["inputs"]
        if inputs.get("example") != sha256 or inputs.get("rules_digest") != digest:
            raise _missing_record()
        matches = (entry for entry in events[:at] if entry["hash"] == inputs.get("example_event"))
        return freeze, _recorded(matches, sha256, digest)
    return None


def _separate_session() -> PolicyDeniedError:
    return PolicyDeniedError(
        "the session that authored the worked example cannot run another phase",
        code="same_session",
        next_action="Run this phase in a session other than the example author's.",
    )


def _check_author(
    events: Sequence[Mapping[str, Any]],
    record: Mapping[str, Any],
    actor: Actor,
    example: Mapping[str, Any] | None = None,
) -> None:
    """Check the accepted author against the full history, including exploratory runs and earlier drafts."""
    author = record["actor"]["session_id"]
    if author == actor.session_id:
        raise _separate_session()
    if any(_other_work(events, author)):
        raise PolicyDeniedError(
            "the example's author did other work in this investigation",
            code="same_session",
            next_action="Have a fresh session work and record an example from the documents.",
        )
    if example is not None and record["actor"] != {"role": "scaffolder", **example["author"]}:
        raise PolicyDeniedError(
            "the recording session does not match the author named in the file",
            code="same_session",
            next_action="Have the author named in the file record it in the ledger.",
        )
    # A mismatch matters only between the author's first attempt and the first success for this exact file.
    attempted = False
    for event in events:
        if event["phase"] == "record_example":
            if event["status"] == "ok" and event["outputs"].get("example") == record["outputs"]["example"]:
                break
            attempted |= event["actor"]["session_id"] == author
        elif (
            attempted and event["status"] == "failed" and event["error"]["code"] == "worked_example_mismatch"
        ):
            raise PolicyDeniedError(
                "the author changed the example after a mismatch was reported",
                code="same_session",
                next_action="Have a fresh session work an example, or after correcting the contract "
                "have the original session record the unchanged example again.",
            )


def _check_before_freezing(
    folder: Path,
    contract: Mapping[str, Any],
    events: Sequence[Mapping[str, Any]],
    actor: Actor,
    inputs: dict[str, str],
) -> int:
    """Hold a contract's worked example against it before its version is pinned, and return the number of the
    record_example event relied on. inputs receives what the freeze event names, also when a check fails.

    Raises ValidationError (example_changed, example_missing, worked_example_mismatch, example_objection,
    example_incomplete, reading_not_supported) and PolicyDeniedError (same_session). No side effects.
    """
    digest = rules_digest(contract)
    sha256 = contract["example"]["sha256"]
    inputs |= {"rules_digest": digest, "example": sha256}
    example = _read_example(folder, contract)
    event = _recorded(events, sha256, digest)
    inputs["example_event"] = event["hash"]
    _check_author(events, event, actor, example)
    _check_example_rule(contract, example)
    seq: int = event["seq"]
    return seq


def _check_example_rule(contract: Mapping[str, Any], example: Mapping[str, Any]) -> None:
    """Check the rules, cases, objections and required coverage at both freeze and attestation."""
    # The author's rule first: its places hold the contract's names only, those of the cases are then the same.
    if found := places(compare_rules(contract, {**example, "objections": []})):
        raise _mismatch(found)
    wrong, lacking, _ = own_problems(example)
    rules = compile_contract(contract)
    cases = places(check_example(rules, example, contract, numbers=False))
    if found := list(dict.fromkeys([*wrong, *cases])):
        raise _mismatch(found)
    compare_rules(contract, example)  # the objections
    if found := list(dict.fromkeys([*lacking, *missing_cases(rules, example, contract, numbers=False)])):
        raise _incomplete(found)


def record_example(contract_path: Path, example_path: Path, *, ledger: Ledger, actor: Actor) -> PhaseResult:
    """Record in the ledger that a session worked an example for a contract's tables, claims and documents.

    Params: the example and its raw files lie below the folder of the contract, and the documents beside the
    contract. actor is the example's author, in the role "scaffolder", in a session that never operated in this
    investigation. The documents and copies are hashed. Only the example's own rule, dates and cases are checked:
    nothing is compared with the contract's rule, which freeze_contract does. The contract need not list the
    example yet. The result has the outputs "example" and "rules_digest"; data holds dropped, the author's tables
    that no claim uses.

    Raises PolicyDeniedError: same_session (an operator, or an author that is not this session) and
    role_not_allowed. Raises ValidationError: example_outside, example_changed (a raw file), invalid_json,
    schema_invalid, reading_not_supported, document_changed, worked_example_mismatch (the cases, against the
    author's own rule), example_incomplete, investigation_mismatch, and the errors of load_json and
    draft_contract. Raises PreconditionError (file_missing, file_unreadable), and the errors of Ledger.
    Side effects: appends one event "record_example", also for a failure, whose error gives no detail of the
    example. It is no phase of the order and moves no state.
    """
    contract = draft_contract(contract_path)
    validate_author_draft(contract, recording=True)
    events = _events_of(ledger, contract["investigation"])
    digest = rules_digest(contract)
    action = "record example"
    inputs = {"contract": contract_content_sha256(contract), "rules_digest": digest}

    def work() -> PhaseResult:
        operator = actor.role == "operator" or any(
            event["actor"]["role"] == "operator" for event in _other_work(events, actor.session_id)
        )
        if operator or actor.role != "scaffolder":
            raise _not_the_author(operator)
        folder = contract_path.parent.resolve()
        try:
            listed = (example_path.parent.resolve() / example_path.name).relative_to(folder).as_posix()
        except ValueError:
            listed = ".."
        if path_problem(listed, set()):
            raise ValidationError(
                "the example does not lie below the folder of the contract",
                code="example_outside",
                next_action="Put the example and its files in a folder beside the contract.",
            )
        try:
            with open_listed(folder, listed) as handle:
                data = handle.read()
        except OSError as error:
            raise read_failure(example_path, error) from error
        inputs["example"] = sha256 = sha256_hex(data)
        example = expand_example(loads_strict(data))
        files = example_files(example)  # the shape first
        if example["author"] != {"agent_id": actor.agent_id, "session_id": actor.session_id}:
            raise _not_the_author(operator)
        for name, file_sha256_ in files.items():
            if read_listed(folder, _beside(listed, name), file_sha256_) is None:
                raise _changed_example()
        check_documents(folder, contract["documents"])
        wrong, lacking, dropped = own_problems(example)
        if wrong:
            raise _mismatch(wrong)
        if lacking:
            raise _incomplete(lacking)
        outputs = {"example": sha256, "rules_digest": digest}
        _append(ledger, contract, actor, "record_example", action, inputs=inputs, outputs=outputs)
        return PhaseResult("record_example", outputs, {"dropped": dropped})

    def record(error: BettongError) -> None:
        # The author's mistakes are told to the author alone: the ledger is read by others.
        told = type(error)(
            f"the example was not recorded: {error.code}",
            code=error.code,
            next_action=error.next_action,
            retryable=error.retryable,
        )
        _append(ledger, contract, actor, "record_example", action, inputs=inputs, error=told)

    return _guarded(
        "record_example",
        work,
        record,
        sensitive=lambda: any(d.get("restricted") for d in contract["documents"]),
    )


def _not_the_author(operator: bool) -> PolicyDeniedError:
    return PolicyDeniedError(
        "an example is recorded by its author, in the role scaffolder and a session that never operated",
        code="same_session" if operator else "role_not_allowed",
        next_action="Have the session named under author run it with --role scaffolder.",
    )


def _example_sources(
    store: Store, folder: Path, contract: Mapping[str, Any], example: Mapping[str, Any]
) -> list[str]:
    """Store every listed file and return the unique digests in the order readers receive them."""
    listed = contract["example"]["file"]
    files = example_files(example)
    for name, sha256 in files.items():
        if store.ingest_file(folder / _beside(listed, name)) != sha256:
            raise _changed_example()
    return sorted(set(files.values()))


def _ingest_example(run: Run) -> tuple[dict[str, Any], dict[str, list[dict[str, Any]]]]:
    """Return the worked example, and the rows the reader decodes from each of its raw files, by their SHA-256.

    Raises the errors of _read_example, the store and the reader. Side effects: the files are stored.
    """
    example = _read_example(run.folder, run.contract)
    digests = _example_sources(run.store, run.folder, run.contract, example)
    rules = _rules(run)
    read = {
        sha256: _unpacked(rules, (loads_strict(line) for _, line in _decode_file(run, rules, sha256)))
        for sha256 in digests
    }
    return example, read


def _example_differences(
    rules: Rules,
    example: Mapping[str, Any],
    read: Mapping[str, Iterable[tuple[str, str, Sequence[str]]]],
    side: str,
) -> list[str]:
    """Return where the rows of the raw files are not the cases' rows, as exact stored text.

    read gives (unit_ref, table, the texts of the table's fields in order) of each row of each file. A row of a
    unit that no case of its file names differs too.
    """
    found: list[str] = []
    named: defaultdict[str, set[str]] = defaultdict(set)
    for case in example["cases"]:
        for file in case["files"]:
            named[file["sha256"]].add(case["unit_ref"])
    extra = {sha256 for sha256, rows in read.items() if any(unit not in named[sha256] for unit, _, _ in rows)}
    for at, case in enumerate(example["cases"]):
        tables = set(rules.claim_tables(case["claim"]))
        wanted = Counter(
            (table, tuple(row.get(name) or "" for name in rules.tables[table].fields))
            for table in tables & case["rows"].keys()
            for row in case["rows"][table]
        )
        files = {file["sha256"] for file in case["files"]}
        got = Counter(
            (table, tuple(texts))
            for sha256 in files
            for unit, table, texts in read[sha256]
            if unit == case["unit_ref"] and table in tables
        )
        if wanted != got or case["rows"].keys() != tables or files & extra:
            found.append(f"cases[{at}] side {side}: rows")
    return found


def _read_example_twice(run: Run) -> tuple[dict[str, Any], str | None]:
    """Give the example's raw files to both readers, whose rows must be the cases' rows. Return the facts that the
    audit keeps of the example, and the SHA-256 of the program the second reader's command led to, if any.

    Raises ValidationError (worked_example_mismatch) and the errors of _ingest_example and second.run_second.
    """
    if stream_plan.active(run.contract):
        example = _read_example(run.folder, run.contract)
        digests = _example_sources(run.store, run.folder, run.contract, example)
        rules = _rules(run)
        deadline = time.monotonic() + min(
            3600, _time_left(run), run.contract["second_reader"]["timeout_seconds"]
        )
        primary, secondary = (
            stream_readers.example_rows(run.contract, run.folder, run.store, digests, role, deadline)
            for role in ("primary", "second")
        )
        found = _example_differences(rules, example, primary, "reader")
        found += _example_differences(rules, example, secondary, "second_reader")
        if any(
            Counter(map(canonical_json_bytes, primary[sha]))
            != Counter(map(canonical_json_bytes, secondary[sha]))
            for sha in digests
        ):
            found.append("worked example: source attribution")
        if found:
            raise _mismatch(found)
        return _example_facts(run.contract, example), stream_readers.validate(run.contract, run.folder)[
            "second"
        ]["executable"]
    example, read = _ingest_example(run)
    rules = _rules(run)
    mine = {
        sha256: [
            (
                row["unit_ref"],
                row["table"],
                [row["values"][name] for name in rules.tables[row["table"]].fields],
            )
            for row in rows
        ]
        for sha256, rows in read.items()
    }
    found = _example_differences(rules, example, mine, "reader")
    settings, started = run.contract["second_reader"], None
    if "none_because" not in settings:
        # No population credentials or author identity belong in a job for invented files.
        reviewed = {"actor": "bettong", "at": utc_now()}
        sources = [
            {
                "id": f"example-{at}",
                "url": public_url(f"local:example-{at}"),
                "sha256": sha256,
                "owner": "worked example",
                "endpoint_hosts": [],
                "terms_url": f"local:example-{at}",
                "attribution": "worked example",
                "credentials": {"type": "none", "ref": ""},
                "freshness": "static",
                "last_reviewed": reviewed,
            }
            for at, sha256 in enumerate(read)
        ]
        second = _start_second(run, sources, None, verdicts=False)
        started = second.started_sha256
        theirs: dict[str, list[tuple[str, str, Sequence[str]]]] = {sha256: [] for sha256 in read}
        for line in pack_lines(second, second.row_packs):
            unit, table, sha256, texts = json.loads(line)
            theirs[sha256].append((unit, table, texts))
        found += _example_differences(rules, example, theirs, "second_reader")
        for source, original in mine.items():
            if Counter(map(canonical_json_bytes, original)) != Counter(
                map(canonical_json_bytes, theirs[source])
            ):
                found.append("worked example: source attribution")
                break
    if found:
        raise _mismatch(found)
    return _example_facts(run.contract, example), started


def _example_facts(contract: Mapping[str, Any], example: Mapping[str, Any]) -> dict[str, Any]:
    """Summarise the checked example without disclosing its cases or the author's identity."""
    return {
        "sha256": contract["example"]["sha256"],
        "cases": len(example["cases"]),
        "reviewers": remarks(contract, example),
        "no_near_miss": sum(map(len, example.get("no_near_miss", {}).values())),
    }


def _check_example_verdicts(run: Run) -> None:
    """Decide the cases of the worked example as golden units are decided: each verdict must be the case's.

    Raises ValidationError (worked_example_mismatch), and the errors of _ingest_example, deciding and the checker.
    Side effects: those of _decide_here and _check_unit, solver_calls charged.
    """
    example, read = _ingest_example(run)
    rules = _rules(run)
    if stream_plan.active(run.contract):
        actual = {
            sha: [
                (
                    row["unit_ref"],
                    row["table"],
                    [row["values"][name] for name in rules.tables[row["table"]].fields],
                )
                for row in rows
            ]
            for sha, rows in read.items()
        }
        if changed := _example_differences(rules, example, actual, "regression"):
            raise _mismatch(changed)
    under = replayer(run.contract)._replace(second=_second_checker(run))
    declared: list[dict[str, Any]] = []
    found = []
    for at, case in enumerate(example["cases"]):
        claim_id, unit = case["claim"], case["unit_ref"]
        tables = rules.claim_tables(claim_id)
        hashes = sorted({file["sha256"] for file in case["files"]})
        items = sorted(
            (
                row
                for sha256 in hashes
                for row in read[sha256]
                if row["unit_ref"] == unit and row["table"] in tables
            ),
            key=itemgetter("table", "source_sha256", "ref"),
        )
        if not _is_published(rules, claim_id, items):  # nothing to decide
            if case["verdict"] in ("SAT", "UNSAT"):
                found.append(f"cases[{at}]: verdict")
            continue
        sources = {
            sha256: {"id": "example", "url": public_url("local:example"), "sha256": sha256}
            for sha256 in hashes
        }
        if claim_id in under.linear:
            claim_rows = _claim_rows(rules, claim_id, items)
            record = _decide_here(run, under, claim_id, unit, claim_rows, sources)
            declared.append(record)
        else:
            record = _check_unit(run, rules, claim_id, unit, items, sources)
        if record["verdict"] != case["verdict"]:
            found.append(f"cases[{at}]: verdict")
    if found:
        raise _mismatch(found)
    _check_certificates(run, under, declared, "example")


def _worked_facts(run: Run) -> dict[str, Any] | None:
    """Return what the audit says of the contract's example: the facts compare_readers kept and, for a pinned
    version, the freezes refused before it and that another session worked the example. None without an example.
    """
    if not _has_example(run.contract):
        return None
    return _with_history(run, dict(_load(run, "example")))


def _with_history(
    run: Run, facts: dict[str, Any], example: Mapping[str, Any] | None = None
) -> dict[str, Any]:
    """Add independently checked session and refusal facts from this investigation."""
    if run.contract["mode"] == "exploratory":
        return facts
    events = _events_of(run.ledger, run.contract["investigation"])
    resolved = _pinned_example(run, events)
    if resolved is None:
        raise _missing_record()
    pinned, record = resolved
    _check_author(events, record, run.actor, example)
    facts["other_session"] = True
    facts["refused"] = [
        {"code": event["error"]["code"], "detail": event["error"]["message"]}
        for event in events
        if event["phase"] == "freeze_contract"
        and event["status"] == "failed"
        and event["error"]["code"] in _AFTER_MISMATCH
        and event["seq"] < pinned["seq"]
    ]
    return facts


@_phase
def register_sources(run: Run, registry_path: Path) -> PhaseResult:
    """Store the data-sources registry as the asset "registry".

    A frozen or prospective contract needs its freeze event first. The registry may list hosts that this
    contract does not allow, because investigations share it. Raises PreconditionError (correction_not_opened)
    when an edition made under another contract is current and open_correction has not been run on it, unless
    this contract is exploratory, and the errors of load_registry and of every phase.
    """
    current = _current(run)
    foreign = current is not None and current["inputs"]["contract"] != run.state.contract_content_sha256
    if foreign and run.contract["mode"] != "exploratory":
        _require_succession(run)
    registry = load_registry(registry_path)
    outputs = {"registry": run.store.put_asset(registry)}
    if stream_plan.active(run.contract):
        inventory = stream_plan.configuration(run.contract, run.folder)
        registered = {source["id"] for source in registry["sources"]}
        native.require(
            all(
                part[name]["id"] in registered for part in inventory["parts"] for name in ("daily", "hourly")
            ),
            "native_binding_invalid",
        )
        if "x_stream_truth" in run.contract["extensions"]:
            truth = stream_plan.frozen_truth(run.contract, run.folder, inventory)
            outputs["stream_truth"] = run.store.put_asset(truth)
            native.require(outputs["stream_truth"] == run.contract["extensions"]["x_stream_truth"])
        if stream_plan.delta_mode(run.contract):
            selection, delta = stream_plan.delta_files(run.contract, run.folder, inventory)
            outputs["stream_selection"] = run.store.put_asset(selection)
            outputs["stream_delta"] = run.store.put_asset(delta)
            native.require(
                selection["original"]
                == _load(run, "stream_history")["predecessor"]["bindings"]["stream_inventory"]
            )
        outputs["stream_inventory"] = run.store.put_asset(inventory)
        native.require(outputs["stream_inventory"] == run.contract["extensions"]["x_stream_inventory"])
    restricted_docs = [doc for doc in run.contract["documents"] if doc.get("restricted")]
    if restricted_docs:
        outputs["restricted_documents"] = run.store.put_asset(restricted_docs)
    return PhaseResult("register_sources", outputs, {"sources": len(registry["sources"])})


@_phase
def acquire_sources(
    run: Run,
    requests: Sequence[Mapping[str, Any]],
    *,
    credentials: Callable[[str], Mapping[str, str]] | None = None,
    transport: Transport | None = None,
) -> PhaseResult:
    """Fetch or copy every requested file into the store, and store the asset "sources".

    Params: each request has source_id, a registered id, and either url or path, a local file. credentials
    and transport are those of fetch_url. The asset lists id, url and sha256 of each file, sorted. The url
    has no query, and is "local:<source id>" for a local file.

    A download, redirects included, may contact only hosts that both the contract and the
    source's endpoint_hosts allow, and credentials are asked for only for such a host. A local file costs its
    size and one object of the budgets, like a download.

    Raises ValidationError: request_invalid, and duplicate_source when two requests give the same bytes,
    because evidence names its source by hash. Raises PolicyDeniedError (source_not_registered) and the errors
    of fetch_url, public_url, Store.ingest_file and every phase.
    """
    registered = {source["id"]: source for source in _load(run, "registry")["sources"]}
    raise_problems(
        "request list",
        ["$: no requests"] if not requests else _request_problems(requests),
        code="request_invalid",
        next_action='Give each request a "source_id" and either a "url" or a "path".',
    )
    unknown = [
        f"$[{index}]" for index, request in enumerate(requests) if request["source_id"] not in registered
    ]
    if unknown:
        raise PolicyDeniedError(
            f"requests name sources that are not in the registry: {', '.join(unknown)}",
            code="source_not_registered",
            next_action="Add the sources to the registry and run register_sources again.",
        )
    if stream_plan.active(run.contract):
        pin = run.contract["extensions"]["x_stream_inventory"]
        native.require(run.state.digests.get("stream_inventory") == pin, "native_binding_invalid")
        before = stream_plan.configuration(run.contract, run.folder)
        run.store.check_asset(pin)
        if "x_stream_truth" in run.contract["extensions"]:
            truth_pin = run.contract["extensions"]["x_stream_truth"]
            native.require(run.state.digests.get("stream_truth") == truth_pin)
            run.store.check_asset(truth_pin)
        expected = Counter(part[name]["id"] for part in before["parts"] for name in ("daily", "hourly"))
        native.require(expected == Counter(r["source_id"] for r in requests), "native_binding_invalid")
    sparse = (
        stream_lifecycle.source_map(run.contract, run.store, run.state.digests)
        if stream_plan.delta_mode(run.contract)
        else {}
    )
    by_patch = {source.patch: source for source in sparse.values()}
    if sparse:
        native.require(
            credentials is None
            and transport is None
            and all("path" in r for r in requests)
            and Counter(Path(r["path"]).name for r in requests) == Counter(pin + ".json" for pin in by_patch),
            "request_invalid",
        )
        stream_correction.reserve_acquisition(run, len(sparse), sum(s.size for s in sparse.values()))
    sources: list[dict[str, str]] = []
    for request in requests:
        source_id = request["source_id"]
        left = _time_left(run)
        if sparse:
            native.require("path" in request and credentials is None and transport is None, "request_invalid")
            path = Path(request["path"])
            descriptor = by_patch.pop(path.stem, None)
            native.require(descriptor is not None and path.name == path.stem + ".json", "request_invalid")
            assert descriptor is not None
            raw = native._pinned(path.parent, path.name, descriptor.patch)
            native.require(
                len(raw) <= 1_000_000 and run.store.put_asset(loads_strict(raw)) == descriptor.patch
            )
            with tempfile.TemporaryDirectory(dir=run.store.root / "scratch") as scratch:
                descriptor.stage(
                    run.store,
                    Path(scratch) / (descriptor.table + ".parquet"),
                    time.monotonic() + min(left, _time_left(run)),
                    run.store._reserve,
                )
            url, sha256 = public_url(f"local:{source_id}"), descriptor.target
        elif "url" in request:
            # The time this phase has used is not charged yet, so fetch_url must be told.
            limits = replace(run.policy, max_runtime_seconds=run.usage.runtime_seconds + math.ceil(left))
            hosts = tuple(registered[source_id]["endpoint_hosts"])
            policy = _SourcePolicy(**vars(limits), source=replace(limits, allowed_hosts=hosts))
            fetched = fetch_url(
                request["url"],
                policy,
                run.store,
                usage=run.usage,
                credentials=credentials,
                transport=transport,
            )
            url, sha256 = public_url(fetched.final_url), fetched.sha256
        else:
            url, sha256 = public_url(f"local:{source_id}"), _ingest_local(run, Path(request["path"]))
        sources.append({"id": source_id, "url": url, "sha256": sha256})
    _require_contract_identity(run)
    if len({source["sha256"] for source in sources}) < len(sources):
        raise ValidationError(
            "two requests gave the same bytes",
            code="duplicate_source",
            next_action="Request each distinct file once.",
        )
    sources.sort(key=lambda source: (source["id"], source["url"], source["sha256"]))
    outputs = {"sources": run.store.put_asset(sources)}
    if stream_plan.active(run.contract):
        inventory_sha = run.contract["extensions"]["x_stream_inventory"]
        native.require(run.state.digests.get("stream_inventory") == inventory_sha, "native_binding_invalid")
        inventory = _load(run, "stream_inventory")
        native.require(stream_plan.configuration(run.contract, run.folder) == inventory)
        edition = stream_plan.bind_edition(run.contract, inventory, sources, inventory_sha=inventory_sha)
        native.require(not by_patch)
        for source in sources:
            if sparse:
                sparse[source["sha256"]].check(run.store, time.monotonic() + _time_left(run))
            else:
                run.store.raw_path(source["sha256"])
        outputs["stream_edition"] = run.store.put_asset(
            {
                "schema": "bettong.hourly-acquisition/1",
                "edition": edition.digest(),
                "inventory": inventory_sha,
                "plan": edition.plan,
                "sources": outputs["sources"],
                "engine": edition.engine,
            }
        )
        if "x_stream_truth" in run.contract["extensions"]:
            run.store.check_asset(run.contract["extensions"]["x_stream_truth"])
    return PhaseResult("acquire_sources", outputs, {"sources": len(sources)})


@dataclass(frozen=True)
class _SourcePolicy(Policy):
    """The contract's policy for downloads of one source. fetch_url asks it about every host, redirects too."""

    source: Policy

    def allows_host(self, host: str) -> bool:
        """Return whether both the contract and the source allow host. Either may use "*.suffix" entries."""
        return super().allows_host(host) and self.source.allows_host(host)


def _request_problems(requests: Sequence[Any]) -> Iterator[str]:
    for index, request in enumerate(requests):
        keys = set(request) if isinstance(request, Mapping) else set()
        if (
            keys not in ({"source_id", "url"}, {"source_id", "path"})
            or not isinstance(request["source_id"], str)
            or not isinstance(request.get("url", ""), str)
            or not isinstance(request.get("path", ""), str | Path)
        ):
            yield f"$[{index}]: malformed"


def _ingest_local(run: Run, path: Path) -> str:
    try:
        size = path.stat().st_size
    except OSError as error:
        raise read_failure(path, error) from error
    run.usage.charge(run.policy, objects=1, total_bytes=size)
    return run.store.ingest_file(path, max_bytes=size)  # the file may still be growing


def _stream_phase(run: Run, phase: str) -> PhaseResult:
    seconds = min(3600.0, _time_left(run))
    if phase == "compare_readers":
        seconds = min(seconds, run.contract["second_reader"]["timeout_seconds"])
    outputs, counts = stream_lifecycle.run_phase(
        phase,
        run.contract,
        run.folder,
        run.store,
        run.state.digests,
        workers=run.workers.count,
        deadline=time.monotonic() + seconds,
    )
    return PhaseResult(phase, outputs, counts)


@_phase
def decode_population(run: Run) -> PhaseResult:
    """Read every source file with the lab's reader, and store its rows in packs, listed by the asset
    "observations".

    A row is stored as [unit_ref, table, source_sha256, ref, values in the order of the table's fields]. Rows are
    ordered by unit_ref, table, key, source and ref, so the order of the reader changes nothing. A pack holds the
    rows of whole units, and closes at PACK_UNITS units, or after the unit that brings it to PACK_ROWS rows or
    PACK_BYTES bytes of lines, whichever comes first. The asset holds packs, each with sha256, units, rows, and
    names: the sha256 of a pack of [unit_ref, tables that have a row]. Rows are sorted on disk, so only a bounded
    number is in memory.

    Raises ValidationError: observation_invalid (a row of the wrong shape, of an unknown table, or without exactly
    the table's fields as text), duplicate_record (two rows of a unit and table with the same source and ref) and
    unit_too_large (a unit with more than MAX_UNIT_ROWS rows, or whose rows of one claim take over
    MAX_UNIT_BYTES bytes of a record or hold over rules.MAX_CLAIM_CELLS number cells). Raises the errors of the
    reader, Store and every phase.
    """
    if stream_plan.active(run.contract):
        return _stream_phase(run, "decode_population")
    rules = _rules(run)
    merged = run.store.sorted_lines(_population_lines(run, rules))
    with closing(cast(Generator[tuple[bytes, bytes]], merged)):  # removes its scratch files, on failure too
        packs = _write_packs(run, rules, merged)
    outputs = {"observations": run.store.put_asset({"packs": packs})}
    return PhaseResult("decode_population", outputs, {"observations": sum(pack["rows"] for pack in packs)})


def _rules(run: Run) -> Rules:
    """Compile the contract's rules, once per phase. The contract must still be the one the run opened, because
    evidence is built without validating it again. Raises ValidationError (contract_drift).
    """
    _require_contract_identity(run)
    return compile_contract(run.contract)


def _require_contract_identity(run: Run) -> None:
    if contract_content_sha256(run.contract) != run.state.contract_content_sha256:
        raise ValidationError(
            "the contract was changed after the run was opened",
            code="contract_drift",
            next_action="Do not change run.contract. Open the run again from the contract file.",
        )


def _population_lines(run: Run, rules: Rules) -> Iterator[tuple[bytes, bytes]]:
    """Yield every row of every source as its sort key and its line in a pack."""
    for source in _load(run, "sources"):
        _time_left(run)
        for row, line in _decode_file(run, rules, source["sha256"]):
            unit, table, values = row["unit_ref"], row["table"], row["values"]
            key = [values[name] for name in rules.tables[table].key]
            yield sort_key(unit, table, *key, source["sha256"], row["ref"]), line


def _write_packs(run: Run, rules: Rules, merged: Iterable[tuple[bytes, bytes]]) -> list[dict[str, Any]]:
    """Store the sorted rows in packs and return their entries in the asset "observations"."""
    packs: list[dict[str, Any]] = []
    repeats = _Problems()
    units = groupby(merged, key=lambda item: item[0].split(b"\0\0", 1)[0])  # sort_key ends each part so
    while (first := next(units, None)) is not None:  # None only once the sort has ended, and checked its runs
        found: list[tuple[str, list[str], int]] = []  # per unit: its name, its tables and its number of rows
        sha256 = run.store.put_pack(_unit_lines(rules, chain([first], units), len(packs), found, repeats))
        names = run.store.put_pack(canonical_json_bytes([unit, tables]) for unit, tables, _ in found)
        packs.append(
            {
                "sha256": sha256,
                "units": len(found),
                "rows": sum(rows for _, _, rows in found),
                "names": names,
            }
        )
    _refuse("duplicate_record", repeats)
    return packs


def _unit_lines(
    rules: Rules,
    units: Iterable[tuple[bytes, Iterator[tuple[bytes, bytes]]]],
    number: int,
    found: list[tuple[str, list[str], int]],
    repeats: "_Problems",
) -> Iterator[bytes]:
    """Yield the lines of one pack, taking units until it is full. Note each unit in found, and each row that
    repeats a place in repeats. A unit that no record could hold is refused here, before anything is decided.
    """
    # What a row adds to its line's bytes in a record: the keys, and the name of every value.
    named = {
        table.encode(): 48 + sum(len(canonical_json_bytes(name)) + 1 for name in rules.tables[table].fields)
        for table in rules.tables
    }
    before = size = 0  # rows of the pack before this unit, and bytes of its lines
    for unit, items in units:
        places: set[tuple[bytes, ...]] = set()  # (table, source, ref)
        rows = 0
        held: dict[bytes, list[int]] = {}  # by table: rows, and the bytes they take in a record
        for key, line in items:
            if rows == MAX_UNIT_ROWS:
                raise ValidationError(
                    f"population is invalid: pack {number}, unit {len(found)}: more than {MAX_UNIT_ROWS} rows",
                    code="unit_too_large",
                    next_action="Have the reader name smaller units, then run the phase again.",
                )
            parts = key.split(b"\0\0")
            place = (parts[1], parts[-3], parts[-2])
            if place in places:
                repeats.add([f"pack {number}, row {before + rows}: repeats an earlier row of the unit"])
            places.add(place)
            rows += 1
            size += len(line) + 1
            taken = held.setdefault(place[0], [0, 0])
            taken[0] += 1
            taken[1] += len(line) + named[place[0]]
            yield line
        _require_fits(rules, {_part(table): found for table, found in held.items()}, number, len(found))
        before += rows
        found.append((_part(unit), sorted({_part(table) for table, _, _ in places}), rows))
        if len(found) >= PACK_UNITS or before >= PACK_ROWS or size >= PACK_BYTES:
            return  # the next unit is still in units


def _require_fits(rules: Rules, held: Mapping[str, Sequence[int]], pack: int, unit: int) -> None:
    """Refuse a unit (unit_too_large) whose rows of one claim are too much to read or to record. held gives by
    table its rows and their bytes in a record.
    """
    for claim_id in rules.claims:
        tables = [table for table in rules.claim_tables(claim_id) if table in held]
        published = [table for table in tables if rules.tables[table].reported]
        if not published:
            continue  # the pair is missing: no record
        # shortcut: a published row is counted twice, for the reported values. A claim with thousands of published
        # numbers written with large exponents can still be record_too_large later; count their digits then.
        size = sum(held[table][1] for table in tables)
        size += sum(held[table][1] for table in published if held[table][0] == 1)
        cells = claim_cells(rules, claim_id, {table: held[table][0] for table in tables})
        if size > MAX_UNIT_BYTES or cells > MAX_CLAIM_CELLS:
            raise ValidationError(
                f"population is invalid: pack {pack}, unit {unit}: its rows are more than a record can hold",
                code="unit_too_large",
                next_action="Have the reader name smaller units, then run the phase again.",
            )


def _part(encoded: bytes) -> str:
    """Return one text of a sort_key."""
    return encoded.replace(b"\0\1", b"\0").decode()


def _decode_file(run: Run, rules: Rules, sha256: str) -> Iterator[tuple[dict[str, Any], bytes]]:
    """Yield each valid row of one source file with its line in a pack. Refuse the others at the end."""
    try:
        yield from _decoded_rows(run.adapters.reader, run.contract, rules, run.store, sha256)
    except BettongError as error:
        _locate_inputs(run, error, {sha256})
        raise


def _locate_inputs(run: Run, error: BettongError, digests: set[str]) -> None:
    """Attach up to five input digests and one-based registry positions to a lab exception for the CLI."""
    if error.adapter_line is None:
        return
    try:
        registry = {item["id"]: pos for pos, item in enumerate(_load(run, "registry")["sources"], 1)}
        positions = {item["sha256"]: registry[item["id"]] for item in _load(run, "sources")}
        error.input_files = [(digest, positions.get(digest)) for digest in sorted(digests)[:5]]
    except (BettongError, KeyError, TypeError):
        pass  # An unavailable index must not replace the original refusal.


def _decoded_rows(
    reader: ReaderAdapter, contract: dict[str, Any], rules: Rules, store: Store, sha256: str
) -> Iterator[tuple[dict[str, Any], bytes]]:
    """Apply identical validation and bounded error reporting in the pipeline and the CLI."""
    path = store.raw_path(sha256)
    found = call_adapter("reader", lambda: iter(reader.decode(path, deepcopy(contract))))
    problems = _Problems()
    for at in count():
        pulled = call_adapter("reader", partial(_pull, rules, found, sha256))  # a generator runs in here
        if pulled is None:
            break
        if isinstance(pulled, tuple):
            yield pulled
        else:
            problems.add(f"$[{at}]{problem}" for problem in pulled)
    _refuse("observation_invalid", problems)
    store.raw_path(sha256)  # hashed again, in case the reader changed the file


def _pull(rules: Rules, found: Iterator[Any], sha256: str) -> tuple[dict[str, Any], bytes] | list[str] | None:
    """Return the next row of the reader with its line, or what is wrong with it, or None at the end.

    The row is copied, because a reader may yield one dict again and again.
    """
    item: Any = next(found, _END)
    if item is _END:
        return None
    problems = list(_row_problems(rules, item))
    if problems:  # what has no canonical form at all is refused as that first
        item = loads_strict(canonical_json_bytes(item))
        problems = list(_row_problems(rules, item))
        if problems:
            return problems
    row = {**item, "values": dict(item["values"]), "source_sha256": sha256}
    values = [row["values"][name] for name in rules.tables[row["table"]].fields]
    return row, canonical_json_bytes([row["unit_ref"], row["table"], sha256, row["ref"], values])


@_phase
def validate_population(run: Run) -> PhaseResult:
    """Check the units of the packs against the expected pairs, and store the assets "units" and "frame".

    frame holds the expected (claim_id, unit_ref) pairs as judged here, sorted. units holds expected, the number
    of pairs of each claim, and packs: packs of [claim_id, unit_ref, present] in pair order, PACK_UNITS to a
    pack; check_population checks the present ones. A pair is missing, not present, when its unit has no row in
    any reported table of the claim: it gets no evidence but stays in the frame. Only names are read, no rows.

    Raises ValidationError: expected_units_invalid (not a pair of non-empty strings with a claim of the
    contract), duplicate_unit (an expected pair listed twice) and out_of_frame (a row whose table no expected
    claim of its unit uses). Raises the errors of the reader, Store and every phase.
    """
    if stream_plan.active(run.contract):
        return _stream_phase(run, "validate_population")
    rules = _rules(run)
    expected = _expected_units(run)
    shared: dict[frozenset[str], frozenset[str]] = {}  # one set of tables for all the units that have it
    used: dict[str, frozenset[str]] = {}
    for claim_id, unit in expected:
        tables = used.get(unit, frozenset()).union(rules.claim_tables(claim_id))
        used[unit] = shared.setdefault(tables, tables)
    has: dict[str, frozenset[str]] = {}
    outside = _Problems()
    order = list(rules.tables)
    for number, pack in enumerate(_load(run, "observations")["packs"]):
        for at, (unit, names) in enumerate(run.store.get_pack(pack["names"])):
            tables = frozenset(names)
            has[unit] = shared.setdefault(tables, tables)
            outside.add(
                f"pack {number}, unit {at}, table {order.index(table)}: no expected claim of the unit uses it"
                for table in tables - used.get(unit, frozenset())
            )
    _refuse("out_of_frame", outside)
    reported = {
        claim["id"]: {table for table in rules.claim_tables(claim["id"]) if rules.tables[table].reported}
        for claim in run.contract["claims"]
    }
    packs, missing = [], 0
    for batch in batched(expected, PACK_UNITS):
        lines = [
            [claim_id, unit, not reported[claim_id].isdisjoint(has.get(unit, ()))] for claim_id, unit in batch
        ]
        missing += sum(not present for _, _, present in lines)
        packs.append(run.store.put_pack(map(canonical_json_bytes, lines)))
    counts = Counter(claim_id for claim_id, _ in expected)
    units = {"expected": {claim_id: counts[claim_id] for claim_id in reported}, "packs": packs}
    outputs = {
        "units": run.store.put_asset(units),
        "frame": run.store.put_asset(expected),  # pairs are written as arrays
    }
    return PhaseResult("validate_population", outputs, {"expected": len(expected), "missing": missing})


def _is_published(rules: Rules, claim_id: str, rows: Iterable[Mapping[str, Any]]) -> bool:
    """Tell whether one of a unit's rows is of a reported table of the claim."""
    reported = {table for table in rules.claim_tables(claim_id) if rules.tables[table].reported}
    return any(row["table"] in reported for row in rows)


class _Problems(list[str]):
    """Problems found row by row. Only the first in sorted order are kept: a broken reader has one per row."""

    dropped = 0

    def add(self, problems: Iterable[str]) -> None:
        self.extend(problems)
        if len(self) > 1000:
            self.sort()
            self.dropped += len(self) - 100
            del self[100:]


def _refuse(code: str, problems: Iterable[str]) -> None:
    raise_problems(
        "population",
        problems,
        code=code,
        next_action="Correct the reader, then decode and validate the population again.",
        more=problems.dropped if isinstance(problems, _Problems) else 0,
    )


def _expected_units(run: Run) -> list[tuple[str, str]]:
    """Return the (claim_id, unit_ref) pairs the reader expects now, sorted."""
    claim_ids = {claim["id"] for claim in run.contract["claims"]}
    expected = call_adapter(
        "reader", lambda: list(run.adapters.reader.expected_units(deepcopy(run.contract)))
    )
    _refuse(
        "expected_units_invalid",
        (
            f"expected units[{at}]: not a (claim_id, unit_ref) pair of a claim of the contract and a unit"
            for at, pair in enumerate(expected)
            if not (
                isinstance(pair, tuple)
                and len(pair) == 2
                and all(
                    isinstance(part, str) and part.strip() for part in pair
                )  # blank prints as unavailable
                and pair[0] in claim_ids
            )
        ),
    )
    expected.sort()  # in place, and no set of the pairs: either would cost as much again
    _refuse(
        "duplicate_unit",
        (
            f"expected units, sorted, [{at}]: repeats the one before"
            for at, (first, second) in enumerate(pairwise(expected), 1)
            if first == second
        ),
    )
    return expected


def _repeats(keys: Iterable[Any]) -> list[int]:
    """Return the positions of the keys that came up before."""
    seen: set[Any] = set()
    repeats = []
    for at, key in enumerate(keys):
        if key in seen:
            repeats.append(at)
        seen.add(key)
    return repeats


def _population(
    rules: Rules, rows: Sequence[dict[str, Any]], expected: Iterable[tuple[str, str]]
) -> dict[str, list[dict[str, Any]]]:
    """Return the rows by unit, after checking that none is counted twice or serves no expected claim.

    The problems give positions, never unit refs or cell text: errors reach the ledger, those are data.
    """
    repeats = _repeats((row["unit_ref"], row["table"], row["source_sha256"], row["ref"]) for row in rows)
    _refuse("duplicate_record", (f"$[{at}]: repeats an earlier row of the unit" for at in repeats))
    used: dict[str, set[str]] = {}
    for claim_id, unit in expected:
        used.setdefault(unit, set()).update(rules.claim_tables(claim_id))
    _refuse(
        "out_of_frame",
        (
            f"$[{at}]: no expected claim of its unit uses its table"
            for at, row in enumerate(rows)
            if row["table"] not in used.get(row["unit_ref"], ())
        ),
    )
    return _by_unit(rows)


def _by_unit(observations: Iterable[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    units: dict[str, list[dict[str, Any]]] = {}
    for item in observations:
        units.setdefault(item["unit_ref"], []).append(item)
    return units


def _row_problems(rules: Rules, row: Any) -> Iterator[str]:
    """Yield what is wrong with a row of the reader, by field number, without quoting a name or a text."""
    if not isinstance(row, dict) or row.keys() != _ROW_KEYS:
        yield f": needs exactly {', '.join(sorted(_ROW_KEYS))}"
        return
    for name in ("unit_ref", "ref"):
        if not isinstance(row[name], str) or not row[name]:
            yield f".{name}: not a non-empty string"
    table = rules.tables.get(row["table"]) if isinstance(row["table"], str) else None
    if table is None:
        yield ".table: not a table of the contract"
        return
    values = row["values"]
    if not isinstance(values, dict):
        yield ".values: not an object"
        return
    for at, name in enumerate(table.fields):
        if not isinstance(values.get(name), str):
            yield f".values, field {at}: {'not text' if name in values else 'missing'}"
    if values.keys() - table.fields.keys():
        yield ".values: has a field that the table does not declare"


@_phase
def compare_readers(run: Run) -> PhaseResult:
    """Run the contract's second reader over the raw files, compare what it read with the packs of rows and the
    frame, and store the asset "second". No claim is decided before this has passed. A falsifier may run it too:
    a disagreement after attestation blocks promotion.

    The program (second.run_second) gets copies of its files and of the raw files, each with its registry entry,
    and the contract's tables and claims. The rows of each unit must be the same multisets, including exact stored
    text and outer spaces. The pairs must match the frame. No verdict is requested or accepted until build_audit_report.

    The asset holds program_sha256, rows by table and pairs by claim (both of the second reader), rows_sha256 (of
    the rows it wrote), verdict_packs, and differences: for rows and for pairs the counts and the first 100 with
    their data. With none_because, the asset holds that reason, and no program runs. The raw files are hashed again
    after the program ran (object_corrupt). When the command's first word is not a listed file, the SHA-256 of the
    program it led to is in the event's outputs as second_reader_program. Audit, qualification, attestation and
    promotion check that identity (command_changed) before relying on it.

    The documents are checked again. With a worked example, both readers first read its raw files, and their rows
    must be those of the cases; what the audit keeps of the example is the asset, output "example".

    Raises ValidationError: document_changed, citation_not_found, example_changed, worked_example_mismatch,
    readers_disagree (after the asset is stored, and its digest is in the outputs of the
    failed event; the message counts by table and claim, without data), contract_drift, frame_mismatch and the
    errors of second.run_second; BlockedError (second_reader_missing, second_reader_failed,
    second_reader_timeout); PolicyDeniedError (budget_exceeded, also when the time left cut the program's timeout
    short); and the errors of every phase.
    """
    _rules(run)
    _check_sources_on_disk(run.folder, run.contract)
    outputs, pinned = {}, None
    if _has_example(run.contract):  # before the population: the readers meet the author's rows first
        facts, pinned = _read_example_twice(run)
        outputs["example"] = run.store.put_asset(facts)
    if stream_plan.active(run.contract):
        spec = stream_readers.validate(run.contract, run.folder)
        program = spec["second"]["executable"]
        native.require(pinned is None or pinned == program, "native_binding_invalid")
        result = _stream_phase(run, "compare_readers")
        return replace(result, outputs={**outputs, **result.outputs, "second_reader_program": program})
    settings = run.contract["second_reader"]
    if "none_because" in settings:
        outputs["second"] = run.store.put_asset(settings)
        return PhaseResult("compare_readers", outputs, dict(settings))
    second, outputs["second"] = _read_again(run, "second", pinned, verdicts=False)
    if second.started_sha256 is not None:  # later comparisons of these readings start that program or none
        outputs["second_reader_program"] = second.started_sha256
    if native.active(run.contract):
        outputs["native_columns"] = run.store.put_asset(_read_native(run))
    return PhaseResult("compare_readers", outputs, {"rows": second.rows, "pairs": second.pairs})


def _read_again(run: Run, name: str, pinned: str | None, *, verdicts: bool) -> tuple[Second, str]:
    """Run the second reader, compare its rows and pairs with ours, and store the result as an asset, whose digest
    is returned. Raises readers_disagree, with the asset as the output name, when they differ. A budget_exceeded
    from here says that it was at the second reader.
    """
    try:
        return _run_and_compare(run, name, pinned, verdicts=verdicts)
    except PolicyDeniedError as error:
        if error.code != "budget_exceeded":
            raise
        raise PolicyDeniedError(
            "the runtime budget ran out while the second reader was run and compared",
            code="budget_exceeded",
            next_action=error.next_action,
        ) from None


def _start_second(
    run: Run, sources: Sequence[Mapping[str, Any]], pinned: str | None, *, verdicts: bool
) -> Second:
    """Run the contract's second reader over sources, within the time the phase has left."""
    settings = run.contract["second_reader"]
    left, limit = _time_left(run), settings["timeout_seconds"]
    try:
        second = run_second(
            run.folder,
            settings["files"],
            settings["command"],
            min(limit, left),
            sources,
            run.contract["tables"],
            run.contract["claims"],
            run.store,
            partial(_time_left, run),
            pinned,
            private=_private_reader(run),
            verdicts=verdicts,
        )
    except BlockedError as error:
        if error.code == "second_reader_timeout" and left < limit:
            raise out_of_time() from None
        raise
    return second


def _run_and_compare(run: Run, name: str, pinned: str | None, *, verdicts: bool) -> tuple[Second, str]:
    registry = {source["id"]: source for source in _load(run, "registry")["sources"]}
    sources = [{**registry[item["id"]], **item} for item in _load(run, "sources")]
    second = _start_second(run, sources, pinned, verdicts=verdicts)
    _hash_sources(run)  # the program ran as we do: the files must still be those acquired
    units = _load(run, "units")["packs"]
    _check_frame(run, units)
    found = {
        "rows": compare_rows(second, _our_rows(run)),
        "pairs": compare_pairs(second, _our_pairs(run, units)),
    }
    asset = {
        "program_sha256": second.program_sha256,
        "rows": second.rows,
        "pairs": second.pairs,
        "rows_sha256": digest_of(list(second.row_packs)),
        "verdict_packs": list(second.verdict_packs),
        "differences": {what: {"counts": item.counts, "first": item.first} for what, item in found.items()},
    }
    digest = run.store.put_asset(asset)
    if any(found.values()):
        run._kept = {**run._kept, name: digest}
        raise ValidationError(
            f"the second reader disagrees: {_counted(found)}",
            code="readers_disagree",
            next_action=f"The asset {digest} holds the first differences. Find out which reader is wrong, and do "
            "not edit either to match. A corrected second reader needs a new contract version.",
        )
    if verdicts and asset["rows_sha256"] != _load(run, "second")["rows_sha256"]:
        run._kept[name] = digest
        raise ValidationError(
            "the second reader's rows changed after the initial comparison",
            code="readers_disagree",
            next_action="Check the reader and run compare_readers again.",
        )
    return second, digest


def _our_rows(run: Run) -> Iterator[tuple[str, str, str, dict[str, str]]]:
    """Yield the rows of the packs of rows, as compare_rows takes them, holding one pack."""
    fields = {table["id"]: [item["id"] for item in table["fields"]] for table in run.contract["tables"]}
    for pack in _load(run, "observations")["packs"]:
        _time_left(run)
        for unit, table, sha256, _, values in run.store.get_pack(pack["sha256"]):
            yield unit, table, sha256, dict(zip(fields[table], values, strict=True))


def _our_pairs(run: Run, packs: Sequence[str]) -> Iterator[tuple[str, str]]:
    """Yield the pairs of the packs of units, which the caller has held against the frame."""
    for digest in packs:
        _time_left(run)
        for claim_id, unit, _ in run.store.get_pack(digest):
            yield claim_id, unit


def _counted(found: Mapping[str, Differences]) -> str:
    """Say how many differences there are, by table or claim: ids and counts, never data."""
    return "; ".join(
        f"{what} of {name}: {sides['only_ours']} only ours, {sides['only_theirs']} only theirs"
        for what, differences in found.items()
        for name, sides in sorted(differences.counts.items())
    )


def _begin_results(run: Run) -> _Attempt:
    """Sync a fresh marker under the exact prefix used to judge this attempt before exposing any result."""
    events = _events_of(run.ledger, run.contract["investigation"])
    head = {"seq": events[-1]["seq"], "hash": events[-1]["hash"]} if events else {}
    inputs = run.state.digests
    history = History(run.store, events, run.contract, inputs)
    started = run.store.put_asset(
        {"version": bettong.__version__, "contract": run.contract, "sources": inputs["sources"]}
    )
    outputs = marker_outputs(run.contract, inputs, started)
    if native.active(run.contract):
        _check_native_marker(
            run.store,
            events,
            {
                "inputs": {"contract": run.state.contract_content_sha256},
                "outputs": outputs,
                "engine": native.binding(run.contract).sha256,
            },
            run.contract,
        )
    marker = _append(
        run.ledger,
        run.contract,
        run.actor,
        "results_started",
        run._action,
        inputs={"contract": run.state.contract_content_sha256},
        outputs=outputs,
        expected_head=head,
    )
    run._attempt = _Attempt(marker["hash"], history)
    return run._attempt


def _stream_check(run: Run, request: stream_correction.Request | None) -> PhaseResult:
    """Start a first exposure or a fully bound synthetic data correction."""
    pins = dict(run.state.digests)
    native.require(
        "example" in pins and ("supersedes" in pins) == (request is not None), "native_unsupported"
    )
    _check_sources_on_disk(run.folder, run.contract)
    _check_second_identity(run)
    native.require(not _restrictions(run), "native_unsupported")
    run.store.check_asset(pins["example"])
    run.store.check_asset(pins["registry"])
    events = _events_of(run.ledger, run.contract["investigation"])
    deadline = time.monotonic() + min(3600.0, _time_left(run))
    earlier = None
    if request is not None:
        deadline = min(deadline, request.deadline)
        with Store(run.store.root, readonly=True) as reader:
            earlier = stream_successor.predecessor(
                reader,
                events,
                run.contract,
                pins,
                request,
                run.workers.count,
                deadline,
            )
    else:
        native.require(
            not any(e["phase"] in ("results_started", "open_correction") for e in events),
            "native_unsupported",
        )
    comparison = next(
        (
            e
            for e in reversed(events)
            if e["phase"] in ("register_sources", "acquire_sources", *stream_lifecycle.PHASES)
        ),
        None,
    )
    native.require(comparison is not None)
    assert comparison is not None
    native.require(
        comparison["phase"] == "compare_readers"
        and comparison["status"] == "ok"
        and comparison["engine"] == native.binding(run.contract).sha256
        and {**comparison["inputs"], **comparison["outputs"]}
        == {"contract": run.state.contract_content_sha256, **pins}
    )

    def begin() -> str:
        _require_contract_identity(run)
        native.require(run.state.digests == pins and run._judged_on is not None)
        started = run.store.put_asset(
            {"version": bettong.__version__, "contract": run.contract, "sources": pins["sources"]}
        )
        if request is not None:
            stream_successor.preflight(run, request)
        outputs = stream_decisions.marker_outputs(run.contract, pins, started, comparison["hash"])
        head = _append(
            run.ledger,
            run.contract,
            run.actor,
            "results_started",
            run._action,
            inputs={"contract": run.state.contract_content_sha256},
            outputs=outputs,
            expected_head=run._judged_on,
        )
        run._judged_on = head
        run._stream_marker = str(head["hash"])
        return run._stream_marker

    outputs, counts = stream_decisions.decide(
        run.contract,
        run.folder,
        run.store,
        run.state.digests,
        begin,
        workers=run.workers.count,
        deadline=deadline,
    )
    native.require(run._stream_marker is not None and run.state.digests == pins)
    if earlier is not None:
        value = stream_successor.transition(
            run.store,
            earlier,
            {**pins, **outputs, "results_started": run._stream_marker},
            run.contract,
            deadline,
        )
        outputs["stream_transition"] = run.store.put_asset(value)
        native.require(time.monotonic() < deadline)
    return PhaseResult("check_population", outputs, counts)


@_phase
def check_population(run: Run, *, private_hourly: stream_correction.Request | None = None) -> PhaseResult:
    """Check every claim of every unit that is not missing, a pack of units at a time, and store the asset
    "evidence".

    Each expected (claim_id, unit_ref) pair that validate_population did not find missing gets one sealed evidence
    record. For each pack of rows and each claim with pairs in it, the records are stored as one pack, by unit_ref,
    as soon as the pack of rows is done. A pack also closes after the record that brings it to PACK_BYTES, so a
    claim can have several. "evidence" holds made_by (package, version, git_revision and actor),
    observations (the digest of the rows' asset) and packs, each with claim_id, first, last, records and sha256,
    sorted by (claim_id, first).

    A record holds rows: for each table of its claim, the unit's rows as {"ref", "source_sha256", "values"}, with
    every value as the source's text. Its reported holds the published values as Bettong read them.

    A "linear" claim runs no lab code. Bettong decides it with rules.decide, in the run's workers, a pack of rows
    and a claim to a job, and checks its own decision. The record's derivation has kind "declared" and the
    decision as canonical JSON; recomputed, subclaims and assumptions are empty. No second method runs here: with
    engine lean, qualification and attestation give the certificates to the checker (qualify_investigation).
    The verdict is UNAVAILABLE when a
    number that the claim needs is not there (as below, with the cells that its readings use), else that of the
    decision. A unit whose decision says "timeout" is decided once more after all jobs, alone, and that counts.
    Before a job, solver_calls is charged two for each reading and unit, and then settled with the number of
    problems that went to the solver. The records are the same for any number of workers.

    For a "lab" claim Bettong reads the unit's text, gives the checker the values, and writes the record.

    The checker's verdict never stands alone. When it is SAT or UNSAT, a second method decides the same
    derivation: the solver for smtlib, the re-decider for lean-input, the replay adapter for exact. When
    solver.independent.engine is lean, the re-decider decides every such pair too. check_agreement
    combines them, so a disagreement is ERROR. Each method's own verdict is a subclaim "method:<name>", with
    the names checker, solver, lean and replay.

    The verdict then goes through the rules in this order (evidence.after_rules). ERROR stays ERROR. A pair is
    UNAVAILABLE when a number the claim lists is not there: a listed reported number field is not "ok" in every
    row of its table or the table has no row, a listed record number field is "ok" in no row, or a record table
    of the claim has no row. Otherwise it is UNKNOWN, with a subclaim "data:<reason>", for no_row,
    repeated_row, missing_key, not_a_number (a key), repeated_key, or a listed number that is not_whole or
    outside_range for its field. Otherwise differing expected and observed counts make SAT, UNSAT and TIMEOUT
    UNKNOWN, and a SAT or UNSAT without a recomputed value is UNAVAILABLE.

    Solver and re-decider calls are charged to solver_calls before they run.

    Raises ValidationError (frame_mismatch) unless the packs of units are the frame, the records and the missing
    pairs are its pairs, each once, the packs of rows follow each other, and each pack's names are those of its
    rows. contract_drift when run.contract was changed.

    Raises ValidationError (command_changed) and PreconditionError (redecider_missing) when the re-decider's
    program is not the contract's; BlockedError (checker_missing, when a claim's check is "lab" and Adapters has no checker;
    second_method_missing),
    PolicyDeniedError (command_not_allowed when the re-decider's
    command or timeout is not the contract's, budget_exceeded), PreconditionError (solver_missing),
    ValidationError (record_too_large, engine_mismatch when the solver
    is not the contract's, claim_invalid and the other errors of build_evidence), and the errors of the adapters
    and every phase.
    """
    if stream_plan.active(run.contract):
        return _stream_check(run, private_hourly)
    rules = _rules(run)
    # The claims are the contract's: an index of units that names none would leave every pair unchecked.
    claims = sorted(claim["id"] for claim in run.contract["claims"])
    linear = [claim for claim in claims if rules.claims[claim].readings]
    lab = [claim for claim in claims if not rules.claims[claim].readings]
    if lab and run.adapters.checker is None:
        raise checker_missing()
    sources = {source["sha256"]: source for source in _load(run, "sources")}
    missing, holding = _check_frame(run, _load(run, "units")["packs"])
    columns = _load(run, "native_columns") if native.active(run.contract) else None
    if columns is not None:
        native.validate_columns(run.contract, columns)
        native.require(not missing and not lab and not _restrictions(run), "native_unsupported")
    needs_certificates = columns is not None and _native_slow(run)
    attempt = _begin_results(run)
    native_results = []
    if columns is not None and not needs_certificates:
        # A killed or rejected batch cannot certify that it made zero decisions.
        attempt.outstanding += 1
        native_results = native.compute(run.contract, columns)
        attempt.decided += len(native_results)
        attempt.outstanding -= 1
    entries: list[dict[str, Any]] = []
    verdicts: Counter[str] = Counter()
    if lab:
        for pack, turns in _turns(run, holding, lab):
            packed = run.store.get_pack(pack["sha256"])
            units = {unit: list(found) for unit, found in groupby(packed, key=itemgetter(0))}
            names = [[unit, sorted({line[1] for line in found})] for unit, found in units.items()]
            if names != run.store.get_pack(pack["names"]):  # validate_population judged from these
                raise _packs_disagree("the names of a pack are not those of its rows")
            for claim_id, checked in turns:
                records = _records(run, rules, claim_id, checked, units, sources, verdicts, pack["sha256"])
                entries += _put_records(run, claim_id, records)
    if linear:
        token = _local_attempt.set(attempt)
        try:
            entries += _decide_linear(run, holding, linear, sources, verdicts)
        finally:
            _local_attempt.reset(token)
    entries.sort(key=itemgetter("claim_id", "first"))
    made_by = {
        "package": "bettong",
        "version": bettong.__version__,
        "git_revision": run.git_revision,
        "actor": run.actor.to_dict(),
    }
    index = {"made_by": made_by, "observations": run.state.digests["observations"], "packs": entries}
    outputs = {"evidence": run.store.put_asset(index)}
    if columns is not None:
        if needs_certificates:
            # The linear pass has produced the certificates needed by the mixed batch.
            attempt.outstanding += 1
            native_results = native.compute(run.contract, columns, _native_records(run, entries))
            attempt.decided += len(native_results)
            attempt.outstanding -= 1
        native.verify_records(
            run.contract, columns, native_results, _native_records(run, entries), _evidence_only=True
        )
        outputs["native_results"] = run.store.put_asset(native_results)
    data = {"missing": missing, "verdicts": {verdict.value: verdicts[verdict] for verdict in Verdict}}
    if verdicts["lean_errors"] or verdicts["lean_disagreements"]:
        data["lean"] = {"ERROR": verdicts["lean_errors"], "opposite_verdict": verdicts["lean_disagreements"]}
    return PhaseResult("check_population", outputs, data)


def _turns(
    run: Run, holding: Mapping[str, list[str]], claims: Sequence[str]
) -> Iterator[tuple[dict[str, Any], list[tuple[str, list[str]]]]]:
    """Yield each pack of rows with the units with data of each of claims that are in it, after checking by the
    packs' names that the packs follow each other and, at the end, that every unit with data was in one.
    """
    # For each claim, its units with data still to be checked, and the first of them.
    waiting = {claim: _present(run, holding.get(claim, []), claim) for claim in claims}
    ahead = {claim_id: next(units, None) for claim_id, units in waiting.items()}
    previous: str | None = None
    for pack in _load(run, "observations")["packs"]:
        names = [unit for unit, _ in run.store.get_pack(pack["names"])]
        # By their rows, not by what the index says of them: a pack listed twice or out of turn goes unseen below.
        if previous is not None and names[0] <= previous:
            raise _packs_disagree("the packs of rows do not follow each other")
        previous = names[-1]
        units = set(names)
        turns = []
        for claim_id, pending in waiting.items():
            checked: list[str] = []
            while (unit := ahead[claim_id]) is not None and unit <= previous:
                if unit not in units:
                    raise _packs_disagree("a unit with data has no rows in the packs")
                checked.append(unit)
                ahead[claim_id] = next(pending, None)
            if checked:
                turns.append((claim_id, checked))
        yield pack, turns
    if any(unit is not None for unit in ahead.values()):
        raise _packs_disagree("a unit with data has no rows in the packs")


def _put_records(run: Run, claim_id: str, records: Iterator[tuple[str, bytes]]) -> list[dict[str, Any]]:
    """Store the records of one claim and pack of rows, and return the entries of their packs."""
    entries = []
    while (first := next(records, None)) is not None:
        taken: list[str] = []  # the units of this pack
        sha256 = run.store.put_pack(_full_pack(first, records, taken))
        entries.append(
            {
                "claim_id": claim_id,
                "first": taken[0],
                "last": taken[-1],
                "records": len(taken),
                "sha256": sha256,
            }
        )
    return entries


def _decide_linear(
    run: Run,
    holding: Mapping[str, list[str]],
    claims: Sequence[str],
    sources: Mapping[str, dict[str, str]],
    verdicts: Counter[str],
) -> list[dict[str, Any]]:
    """Decide the "linear" claims in the run's workers, store the records in the order of the jobs, and return the
    entries of their packs. The main process alone writes, and charges the solver calls.
    """
    under = replayer(run.contract)
    attempt = run._attempt
    assert attempt is not None
    cap = run.policy.max_solver_calls
    timeout = run.contract["solver"]["timeout_seconds"]

    def jobs() -> Iterator[tuple[dict[str, Any], str | None, list[str]]]:
        for pack, turns in _turns(run, holding, claims):
            # A pack without a unit to decide is still read, to check its names.
            work: Sequence[tuple[str | None, list[str]]] = turns or [(None, [])]
            for claim_id, units in work:
                yield pack, claim_id, units

    def most(claim_id: str | None, units: Sequence[str]) -> int:
        return 0 if claim_id is None else 2 * len(under.rules.claims[claim_id].readings) * len(units)

    pending = jobs()
    job = next(pending, None)
    held: deque[tuple[str | None, list[str]]] = deque()
    entries: list[dict[str, Any]] = []
    # The entries of each job with units whose decision says timeout, as (start, number, claim, units).
    again: list[tuple[int, int, str, set[str]]] = []
    count = len(_load(run, "observations")["packs"]) * len(claims)

    def admitted() -> Iterator[tuple[Any, ...]]:
        nonlocal job
        while job is not None:
            pack, claim_id, units = job
            need = most(claim_id, units)
            # Reserved before the job starts. One that does not fit waits until those under way are settled,
            # so that the number of workers does not decide which run is over budget.
            if held and run.usage.solver_calls + need > cap:
                return
            path = str(run.store.root / "assets" / f"{pack['sha256']}.jsonl")
            # Everything that can fail here fails before the job is charged.
            size = len(
                run.store.get_pack_bytes(pack["sha256"])
            )  # checked by the store; the worker reads it too
            marks = None
            if claim_id is not None and not attempt.history.uniform:
                attempt.history.prepare(units)
                marks = [attempt.history.marks(claim_id, unit) for unit in units]
            seconds = _time_left(run)
            _charge_solver(run, need)
            held.append((claim_id, units))
            attempt.outstanding += 1
            yield (
                (path, pack["sha256"], size, pack["names"]),
                claim_id,
                units,
                under.sent(),
                sources,
                timeout,
                seconds,
                marks,
            )
            job = next(pending, None)

    waiting = True  # for the result of the first job of held, or for what the jobs raise
    try:
        while job is not None:
            waiting = True
            for lines, counts, calls, timed_out in run.workers.run("decide_pack", admitted(), packs=count):
                waiting = False
                if not attempt.local:
                    attempt.decided += len(lines)
                    attempt.outstanding -= 1
                claim_id, units = held.popleft()
                run.usage.solver_calls += calls - most(claim_id, units)
                _time_left(run)
                verdicts.update(counts)
                if claim_id is not None:
                    made = _put_records(run, claim_id, zip(units, lines, strict=True))
                    if timed_out:
                        again.append((len(entries), len(made), claim_id, set(timed_out)))
                    entries += made
                waiting = True
    except Exception:
        # So that a failed run is charged the same for any number of workers: the job that failed keeps all it
        # reserved, since what it solved is not known, and what was reserved for jobs behind it is released. Not
        # after Ctrl-C: jobs behind it may have solved too, so all stays charged, as after a kill.
        if waiting and held:
            held.popleft()
        run.usage.solver_calls -= sum(most(claim_id, units) for claim_id, units in held)
        raise
    shift = 0
    for at, number, claim_id, slow in again:  # alone now: a unit may have run out of time only for the others
        at += shift
        records = _decided_again(run, under, claim_id, entries[at : at + number], slow, sources, verdicts)
        new = _put_records(
            run, claim_id, records
        )  # cut anew, as if the final decisions had been there at once
        entries[at : at + number] = new
        shift += len(new) - number
    return entries


def _decided_again(
    run: Run,
    under: Replayer,
    claim_id: str,
    entries: Sequence[Mapping[str, Any]],
    slow: set[str],
    sources: Mapping[str, dict[str, str]],
    verdicts: Counter[str],
) -> Iterator[tuple[str, bytes]]:
    """Yield each unit of the packs of entries with the line of its record, deciding the units of slow once more."""
    for entry in entries:
        for record in run.store.get_pack(entry["sha256"]):
            unit = record["subject"]["ref"]
            if unit in slow:
                verdicts[record["verdict"]] -= 1
                record = _decide_here(
                    run,
                    under,
                    claim_id,
                    unit,
                    record["rows"],
                    sources,
                    marks=(record["late"], record["dropped"]),
                )
                verdicts[record["verdict"]] += 1
            yield unit, _record_line(record, claim_id)


def _decide_pack_task(state: Any, job: Any) -> tuple[list[bytes], Counter[str], int, list[str]]:
    """The task "decide_pack" of bettong.worker: read one pack of rows, and decide one "linear" claim for units.

    Returns the lines of their records, their verdicts counted, the problems that went to the solver and the units
    whose decision says timeout. Writes nothing.
    """
    (path, sha256, size, names), claim_id, unit_refs, sent, sources, timeout, seconds, marks = job
    progress = _local_attempt.get()
    if progress is not None:
        progress.local = True
        progress.outstanding -= 1
    under = received(sent)
    deadline = time.monotonic() + seconds
    try:
        with open(path, "rb") as handle:
            data = handle.read(size + 1)
    except OSError as failure:
        raise read_failure(Path(path), failure) from failure
    if sha256_hex(data) != sha256:
        raise ValidationError(
            f"{Path(path).name} changed while it was read",
            code="object_corrupt",
            next_action="Keep other processes away from the folder, then run again.",
        )
    packed = pack_values(Path(path), data)
    units = {unit: list(found) for unit, found in groupby(packed, key=itemgetter(0))}
    hasher = hashlib.sha256()
    for unit, found in units.items():
        hasher.update(canonical_json_bytes([unit, sorted({line[1] for line in found})]) + b"\n")
    if hasher.hexdigest() != names:  # validate_population judged from these
        raise _packs_disagree("the names of a pack are not those of its rows")
    lines: list[bytes] = []
    verdicts: Counter[str] = Counter()
    calls, timed_out = 0, []
    _require_effective(
        under.rules, claim_id, unit_refs, units, sha256
    )  # before the first decision of the pack
    for at, unit in enumerate(unit_refs):
        left = deadline - time.monotonic()
        if left <= 0:
            raise out_of_time()
        rows = _claim_rows(under.rules, claim_id, _unpacked(under.rules, units[unit]))
        late, dropped = marks[at] if marks else ((), ())
        record, decision = decide_record(
            under,
            claim_id,
            unit,
            rows,
            sources,
            timeout_seconds=min(timeout, left),
            late=late,
            dropped=dropped,
        )
        if progress is not None:
            progress.decided += 1
        used, slow = solver_work(decision)
        calls += used
        if slow:
            timed_out.append(unit)
        verdicts[record["verdict"]] += 1
        lines.append(_record_line(record, claim_id))
    return lines, verdicts, calls, timed_out


def _decide_here(
    run: Run,
    under: Replayer,
    claim_id: str,
    unit_ref: str,
    rows: Mapping[str, Sequence[Mapping[str, Any]]],
    sources: Mapping[str, dict[str, str]],
    *,
    marks: Marks | None = None,
) -> dict[str, Any]:
    """Decide one "linear" claim for one unit in this process, charging its solver calls, and return its record."""
    most = 2 * len(under.rules.claims[claim_id].readings)
    _charge_solver(run, most)
    timeout = min(run.contract["solver"]["timeout_seconds"], _time_left(run))
    late, dropped = marks or ([], [])
    record, decision = decide_record(
        under, claim_id, unit_ref, rows, sources, timeout_seconds=timeout, late=late, dropped=dropped
    )
    run.usage.solver_calls += solver_work(decision)[0] - most
    return record


def _check_frame(run: Run, packs: Sequence[str]) -> tuple[int, dict[str, list[str]]]:
    """Return the number of missing pairs and, for each claim, the packs of units that hold units with data of
    it, after checking that the packs give each pair of the frame exactly once, in its order. One pack at a time.
    """
    missing = 0
    holding: defaultdict[str, list[str]] = defaultdict(list)

    def pairs() -> Iterator[list[list[str]]]:
        nonlocal missing
        for digest in packs:
            _time_left(run)
            lines = run.store.get_pack(digest)
            missing += sum(not present for _, _, present in lines)
            for claim_id in {claim for claim, _, present in lines if present}:
                holding[claim_id].append(digest)
            yield [line[:2] for line in lines]

    run.store.check_asset(run.state.digests["frame"])  # the file is what names the missing units
    if _pairs_digest(pairs()) != run.state.digests["frame"]:
        raise _packs_disagree("the packs do not give each pair of the frame exactly once")
    return missing, holding


def _pairs_digest(chunks: Iterable[Sequence[Any]]) -> str:
    """Return the digest that the chunks, none empty, have as one list, holding the bytes of one at a time."""
    hasher, separator = hashlib.sha256(b"["), b""
    for chunk in chunks:
        hasher.update(separator + canonical_json_bytes(chunk)[1:-1])
        separator = b","
    hasher.update(b"]")
    return hasher.hexdigest()


def _present(run: Run, packs: Sequence[str], claim_id: str) -> Iterator[str]:
    """Yield the units with data of one claim, in order, holding the names of one pack of units."""
    for digest in packs:
        _time_left(run)
        yield from [unit for claim, unit, found in run.store.get_pack(digest) if found and claim == claim_id]


def _records(
    run: Run,
    rules: Rules,
    claim_id: str,
    unit_refs: Iterable[str],
    units: Mapping[str, list[list[Any]]],
    sources: Mapping[str, dict[str, str]],
    verdicts: Counter[str],
    sha256: str,
) -> Iterator[tuple[str, bytes]]:
    """Yield each unit with the line of its record, checking one unit at a time, and count the verdicts."""
    unit_refs = list(unit_refs)
    _require_effective(rules, claim_id, unit_refs, units, sha256)  # before the first decision of the pack
    if run._attempt is not None:
        run._attempt.history.prepare(unit_refs)
    for unit in unit_refs:
        _time_left(run)
        record = _check_unit(run, rules, claim_id, unit, _unpacked(rules, units[unit]), sources)
        verdicts[record["verdict"]] += 1
        if record["verdict"] == "ERROR":
            methods = {item["id"]: item["verdict"] for item in record["subclaims"]}
            lean = methods.get("method:lean")
            if lean == "ERROR":
                verdicts["lean_errors"] += 1
            elif lean in DECISIVE and lean != methods["method:checker"]:
                verdicts["lean_disagreements"] += 1
        yield unit, _record_line(record, claim_id)


def _require_effective(
    rules: Rules, claim_id: str, unit_refs: Sequence[str], units: Mapping[str, list[list[Any]]], sha256: str
) -> None:
    """Refuse (rule_not_effective) units of a dated claim on whose dates no reading applies, naming the pack and positions.

    units holds the lines of each unit in a pack of rows.
    """
    if claim_id not in rules.dates:
        return
    columns = {
        table: (name, list(rules.tables[table].fields).index(name))
        for table, name in rules.dates[claim_id][0]
    }
    outside = [
        at
        for at, unit in enumerate(unit_refs)
        if applying(
            rules,
            claim_id,
            (
                (line[1], columns[line[1]][0], line[4][columns[line[1]][1]])
                for line in units[unit]
                if line[1] in columns
            ),
        )
        == []
    ]
    if outside:
        listed = ", ".join(map(str, outside[:20]))
        raise not_effective(
            claim_id,
            f"the dates of {len(outside)} of {len(unit_refs)} units of pack {sha256}, at positions {listed}",
        )


def _record_line(record: Mapping[str, Any], claim_id: str) -> bytes:
    line = canonical_json_bytes(record)
    if len(line) > MAX_RECORD_BYTES:
        raise ValidationError(
            f"an evidence record of claim {claim_id} is larger than {MAX_RECORD_BYTES} bytes, which no "
            "replay kit takes",
            code="record_too_large",
            next_action="Keep less text in the tables of the claim and in the checker's result, or have the reader "
            "name smaller units.",
        )
    return line


def _claim_rows(
    rules: Rules, claim_id: str, items: Sequence[Mapping[str, Any]]
) -> dict[str, list[dict[str, Any]]]:
    """Return what a record holds of a unit's rows: each table of the claim, with its rows in the order given."""
    return {
        table: [
            {key: item[key] for key in ("ref", "source_sha256", "values")}
            for item in items
            if item["table"] == table
        ]
        for table in rules.claim_tables(claim_id)
    }


def _full_pack(
    first: tuple[str, bytes], records: Iterator[tuple[str, bytes]], taken: list[str]
) -> Iterator[bytes]:
    """Yield the lines of one pack of records, taking them until it is full, and note their units in taken."""
    size = 0
    for unit, line in chain([first], records):
        taken.append(unit)
        size += len(line) + 1
        yield line
        if size >= PACK_BYTES:
            return  # the next record is still in records


def _packs_disagree(problem: str) -> ValidationError:
    return ValidationError(
        problem, code="frame_mismatch", next_action="Run decode_population and every phase after it again."
    )


def _unpacked(rules: Rules, lines: Iterable[list[Any]]) -> list[dict[str, Any]]:
    """Return the rows of a pack's lines."""
    return [
        {
            "unit_ref": unit,
            "table": table,
            "source_sha256": sha256,
            "ref": ref,
            "values": dict(zip(rules.tables[table].fields, values, strict=True)),
        }
        for unit, table, sha256, ref, values in lines
    ]


def _copy[T](value: T) -> T:
    """Return a fresh copy of plain data for lab code. Much cheaper than deepcopy, which every unit would pay."""
    copy: T = pickle.loads(pickle.dumps(value))  # noqa: S301 (its own bytes)
    return copy


def _check_unit(
    run: Run,
    rules: Rules,
    claim_id: str,
    unit_ref: str,
    items: Sequence[dict[str, Any]],
    sources: Mapping[str, dict[str, str]],
) -> dict[str, Any]:
    """Return the sealed evidence record of one "lab" claim of one unit, given the unit's validated rows."""
    checker = run.adapters.checker
    assert checker is not None  # every phase that comes here has refused that
    rows = _claim_rows(rules, claim_id, items)
    data = read_rows(rules, claim_id, rows)
    out, undated = left_out(rules, claim_id, rows)
    if undated:
        data = replace(data, reason=data.reason or "no_date")
    published = published_row(rules, rows)
    assert published is not None  # a pair is checked only when a reported table has a row
    try:
        result = call_adapter(
            "checker",
            lambda: checker.check(claim_id, unit_ref, _copy(data.rows), _copy(run.contract)),
        )
    except BettongError as error:
        _locate_inputs(run, error, {row["source_sha256"] for group in rows.values() for row in group})
        raise
    if run._attempt is not None:
        run._attempt.decided += 1
    claim: ClaimResult = loads_strict(canonical_json_bytes(result))  # a copy the checker holds no part of

    raise_problems(
        "claim result",
        _claim_problems(claim, data.null_fields),
        code="claim_invalid",
        next_action="Correct the checker. A value that is missing or invalid must stay null, never blank.",
    )

    late, dropped = run._attempt.history.marks(claim_id, unit_ref) if run._attempt else ([], [])

    def build(claim: ClaimResult, *, validate: bool = True) -> dict[str, Any]:
        return build_checked_evidence(
            contract=run.contract,  # validated by Run.open
            content_sha256=run.state.contract_content_sha256,
            claim=claim,
            reported=data.reported,
            source={**sources[published["source_sha256"]], "ref": published["ref"]},
            subject={"ref": unit_ref, "grain": {"claim_id": claim_id}},  # refuses another claim or unit
            rows=rows,
            validate=validate,
            out=out,
            late=late if validate else (),
            dropped=dropped if validate else (),
        )

    draft = build(claim, validate=False)  # refuses a malformed claim; the final record meets the schema
    # What check_claim leaves to the schema, so that no second method sees a claim that the record cannot hold.
    if not (
        claim["derivation"].get("kind") in _METHOD_FOR
        and all(
            isinstance(item, dict)
            and item.keys() == {"id", "verdict", "detail"}
            and item["id"]
            and item["verdict"] in Verdict
            for item in claim["subclaims"]
        )
    ):
        validate_instance("evidence", draft)  # schema_invalid, naming what is wrong
    if any(item["id"].startswith(("data:", "method:")) for item in claim["subclaims"]):
        raise ValidationError(
            'claim result is invalid: subclaim ids that start with "data:" or "method:" are reserved',
            code="claim_invalid",
            next_action="Rename those subclaims in the checker.",
        )
    results = {"checker": SolverResult(Verdict(claim["verdict"]), engine="checker")}
    verdict = after_rules(claim, data)
    notes: list[dict[str, str]] = []
    if data.reason and verdict == Verdict.UNKNOWN:
        notes = [{"id": f"data:{data.reason}", "verdict": verdict.value, "detail": ""}]
    if verdict in DECISIVE:
        results |= _second_methods(run, claim, draft)
        verdict = check_agreement({name: found.verdict for name, found in results.items()})
    methods = [
        {
            "id": f"method:{name}",
            "verdict": found.verdict.value,
            "detail": f"engine {found.engine}" + (f": {found.detail}" if found.detail else ""),
        }
        for name, found in results.items()
    ]
    return build({**claim, "verdict": verdict.value, "subclaims": [*claim["subclaims"], *notes, *methods]})


def _claim_problems(claim: Any, null_fields: frozenset[str]) -> Iterator[str]:
    """Yield where a claim gives a value although the field has none in any record.

    Recomputed fields that only the claim knows are left to the checker. build_evidence checks the rest of
    the claim.
    """
    given = claim.get("recomputed") if isinstance(claim, dict) else None
    for at, (name, value) in enumerate(sorted(given.items()) if isinstance(given, dict) else ()):
        where = f"$.recomputed, field {at} in sorted order"
        if not isinstance(value, str | None):
            yield f"{where}: neither text nor null"
        elif value is not None and not value.strip():
            yield f"{where}: blank, and only null says that there is no value"
        elif value is not None and name in null_fields:
            yield f"{where}: has a value, but the observed value is null"


def _second_methods(run: Run, claim: ClaimResult, draft: Mapping[str, Any]) -> dict[str, SolverResult]:
    """Decide a claim again with every method it needs. draft is its evidence so far."""
    adapters, settings = run.adapters, run.contract["solver"]
    needed = [_METHOD_FOR[claim["derivation"]["kind"]]]
    if settings["independent"]["engine"] == "lean" and "lean" not in needed:
        needed.append("lean")
    lacking = [name for name in needed if getattr(adapters, name) is None]
    if lacking:
        raise _second_method_missing(lacking)
    results: dict[str, Any] = {}
    for name in needed:
        if name == "solver":
            timeout = min(settings["timeout_seconds"], _time_left(run))
            results[name] = _solve(run, claim["derivation"]["payload"], timeout)
            continue
        if name == "lean" and adapters.lean is not None:
            results[name] = _redecide(run, adapters.lean, draft)
        elif adapters.replay is not None:
            found = call_adapter(name, partial(adapters.replay, _copy(draft)))
            results[name] = SolverResult(found, engine=name)
    return {name: _with_verdict(name, found) for name, found in results.items()}


def _second_method_missing(lacking: Sequence[str]) -> BlockedError:
    return BlockedError(
        f"a decisive verdict needs a second method that is not supplied: {', '.join(lacking)}",
        code="second_method_missing",
        next_action="Supply it in Adapters, then run the phase again.",
    )


def _with_verdict(name: str, found: Any) -> SolverResult:
    if isinstance(found, SolverResult) and isinstance(found.verdict, Verdict):
        return found
    return SolverResult(Verdict.ERROR, "the method did not return a verdict", name)


def _charge_solver(run: Run, calls: int) -> None:
    """Charge solver calls and save the counters before any of them is made, so that a process that is killed
    leaves them spent. Raises as Usage.charge and RunState.save.
    """
    run.usage.charge(run.policy, solver_calls=calls)
    replace(run.state, counters=run.usage.to_dict()).save(run.state_path)


def _redecide(run: Run, lean: LeanBridge, record: Mapping[str, Any]) -> Any:
    """Charge and make one call of the contract's re-decider, which gets at most the runtime left. Raises
    command_not_allowed for any other command, and budget_exceeded when a timeout shortened so ran out.

    The audit and every replay give it the same claim, rebuilt from the sealed record: the checker's ClaimResult
    without population, which a record does not hold, and with the published values that Bettong read.
    """
    command = _require_contract_command(run, lean)
    _charge_solver(run, 1)
    claim = {
        "unit_ref": record["subject"]["ref"],
        "claim_id": record["subject"]["grain"]["claim_id"],
        "verdict": record["verdict"],
        "reported": record["reported"],
        "recomputed": record["recomputed"],
        "subclaims": [item for item in record["subclaims"] if not item["id"].startswith("method:")],
        "assumptions": record["assumptions"],
        "derivation": {key: record["derivation"][key] for key in ("kind", "payload")},
    }
    left = _time_left(run)
    shortened = left < lean.timeout_seconds
    lean = copy(lean)
    lean.command = command  # the file that was hashed, not what the name leads to by now
    if shortened:
        lean.timeout_seconds = left
    found = call_adapter("lean", partial(lean.decide, _copy(claim)))
    if shortened and isinstance(found, SolverResult) and found.verdict == Verdict.TIMEOUT:
        raise out_of_time()
    return found


def _solve(run: Run, payload: str, timeout_seconds: float) -> SolverResult:
    """Charge and make one solver call. Every solver verdict the pipeline uses comes from here."""
    _charge_solver(run, 1)
    found = call_adapter("solver", partial(run.adapters.solver, payload, timeout_seconds))
    engine = run.contract["solver"]["engine"]
    if not isinstance(found, SolverResult):
        return SolverResult(Verdict.ERROR, "the solver did not return a SolverResult", engine)
    if found.engine != engine:
        raise ValidationError(
            f"the solver's result is not from {engine}, the engine in the contract",
            code="engine_mismatch",
            next_action=f"Supply a solver that runs {engine} and says so in SolverResult.engine.",
        )
    if found.verdict == Verdict.TIMEOUT and timeout_seconds < run.contract["solver"]["timeout_seconds"]:
        raise out_of_time()
    return found


def _require_contract_command(run: Run, lean: LeanBridge) -> tuple[str, ...]:
    independent = run.contract["solver"]["independent"]
    declared = (tuple(independent["command"]), independent["timeout_seconds"])
    if (tuple(lean.command), lean.timeout_seconds) != declared:
        raise PolicyDeniedError(
            "the re-decider's command or timeout is not the one in the contract",
            code="command_not_allowed",
            next_action="Build the LeanBridge from solver.independent.command and timeout_seconds.",
        )
    return _require_program(run)


def _require_program(run: Run) -> tuple[str, ...]:
    """Return the command of solver.independent as it is to be started: its program resolved to an absolute path
    and hashed, before a phase first uses it (check_program).
    """
    independent = run.contract["solver"]["independent"]
    if run._program is None:
        run._program = check_program(independent["command"], independent["command_sha256"])
    return (run._program, *independent["command"][1:])


def _frame_pairs(run: Run) -> list[tuple[str, str]]:
    """Return the pairs the reader expects now, which must be those that validate_population judged."""
    expected = _expected_units(run)
    run.store.check_asset(run.state.digests["frame"])  # intact, its pairs are what the digest is of
    if _pairs_digest(batched(expected, PACK_UNITS)) != run.state.digests["frame"]:
        raise ValidationError(
            "the reader now expects other claims and units than validate_population judged",
            code="frame_mismatch",
            next_action="Run validate_population and every phase after it again.",
        )
    return expected


def _index(run: Run, digest: str | None = None) -> dict[str, Any]:
    """Return an evidence index, of the state unless digest names one, after checking its shape. Raises
    ValidationError (evidence_mismatch) and the errors of Store.get_asset.
    """
    index = run.store.get_asset(digest or run.state.digests["evidence"])
    packs = index.get("packs") if isinstance(index, dict) else None
    if not (
        isinstance(packs, list)
        and {"made_by", "observations"} <= index.keys()
        and all(isinstance(pack, dict) and isinstance(pack.get("sha256"), str) for pack in packs)
    ):
        raise ValidationError(
            "the evidence asset is not an index of packs",
            code="evidence_mismatch",
            next_action="Run check_population and every phase after it again.",
        )
    return index


def _evidence(run: Run, index: Mapping[str, Any]) -> Packs:
    """The packs of records that an evidence index lists, read one at a time. A record of another source than the
    run acquired is refused (evidence_mismatch).
    """
    acquired = {item["sha256"]: (item["id"], public_url(item["url"])) for item in _load(run, "sources")}

    def read(digest: str) -> bytes:
        _time_left(run)
        return run.store.get_pack_bytes(digest)

    def path(digest: str) -> Path:
        return run.store.root / "assets" / f"{digest}.jsonl"

    return Packs(
        index["packs"],
        read,
        path,
        acquired=acquired,
        tick=partial(_time_left, run),
        workers=run.workers,
        under=replayer(run.contract),
    )


def _replayer(run: Run) -> Replayer:
    """Return what replaying this contract's records needs, after _rules' check that it is still the contract."""
    _rules(run)
    return replayer(run.contract)


def _second_checker(run: Run) -> tuple[tuple[str, ...], float, float] | None:
    """Return the command, the timeout and the end of the runtime for the program that also checks declared
    decisions, when the engine is lean."""
    independent = run.contract["solver"]["independent"]
    if independent["engine"] != "lean":
        return None
    command = _require_program(run)
    ends = time.monotonic() + _time_left(run)
    return command, independent["timeout_seconds"], ends


def _population_of(run: Run, entries: Sequence[Mapping[str, Any]]) -> Iterator[tuple[str, str, int]]:
    """Yield for each entry of an evidence index the pack of rows that its records come from, as (path, sha256,
    bytes), each hashed by the store first. A worker compares the records' rows with it.
    """
    packs = _load(run, "observations")["packs"]
    firsts = [run.store.get_pack(pack["names"])[0][0] for pack in packs]
    for entry in entries:
        first = entry.get("first")  # one that is wrong finds other rows, and is refused
        sha256 = packs[max(0, bisect_right(firsts, first) - 1) if isinstance(first, str) else 0]["sha256"]
        size = len(run.store.get_pack_bytes(sha256))
        yield str(run.store.root / "assets" / f"{sha256}.jsonl"), sha256, size


def _replayed(
    run: Run, under: Replayer, *, against_population: bool = False
) -> Iterator[tuple[str, str, str, str, bool, Callable[[], ReplayResult]]]:
    """Yield (claim_id, unit_ref, digest, recorded verdict, ours, replay) of every record of the state's
    evidence, one checked pack at a time. ours tells a declared record, or one of a "linear" claim, which is to be
    replayed whatever its verdict. When checking against the population, a lab verdict is the one before
    the headline drops late results so every reported decision has to replay. Inconclusive lab records are
    omitted in that mode. Declared records are replayed in the run's workers, and what rests on a solver's word once
    more in this process; replay() returns the result, or raises the error of the replay. With
    against_population, the rows of every record must be the unit's rows in the packs of rows (evidence_mismatch).
    """
    index = _index(run)
    packs = checked_packs(
        replace(_evidence(run, index), under=under),
        contract=run.contract,
        listed=index["packs"],
        need="replay",
        again=True,
        population=_population_of(run, index["packs"]) if against_population else None,
    )
    for entry, items in packs:
        claim_id = entry["claim_id"]
        for item in items:
            found: ReplayResult | BettongError
            try:
                _time_left(run)
                if isinstance(item, dict):
                    ours = claim_id in under.linear
                    raw_lab = against_population and not ours
                    unit, digest = item["subject"]["ref"], item["digest"]
                    recorded = item["with_late"] if raw_lab else item["verdict"]
                    if raw_lab and recorded not in DECISIVE:
                        continue  # Qualification does not ask the lab to replay inconclusive records.
                    try:
                        found = _replay(run, item, under, raw_lab=raw_lab)
                    except BettongError as error:
                        found = error
                else:
                    unit, digest, recorded, found = item
                    ours = True
                if isinstance(found, PolicyDeniedError) and found.code == "budget_exceeded":
                    raise found
            except PolicyDeniedError as expired:
                # A completed finding belongs to its own record. Abort the pack without attributing it
                # to the unit whose replay ran out of time.
                if expired.code == "budget_exceeded":
                    errors = (
                        row[3]
                        for row in items
                        if not isinstance(row, dict) and isinstance(row[3], BettongError)
                    )
                    if failure := preferred_failure(errors):
                        raise failure from expired
                raise
            yield claim_id, unit, digest, recorded, ours, partial(_given, found)


def _given(found: ReplayResult | BettongError) -> ReplayResult:
    if isinstance(found, BettongError):
        raise found
    return found


def _hash_sources(run: Run) -> None:
    for source in _load(run, "sources"):
        run.store.raw_path(source["sha256"])


@_phase
def build_audit_report(
    run: Run, *, window: str, private_hourly: stream_followup.Request | None = None
) -> PhaseResult:
    """Audit the evidence against the pairs of the frame, and store the asset "audit".

    Params: window describes the period covered. The frame kind follows the contract mode. Low coverage is
    recorded here, and stops qualify_investigation.

    Every claim is checked by now, so here the second reader's verdicts of "lab" claims are compared with the
    records: SAT against UNSAT, or a decided record without a verdict of theirs, is a disagreement. The audit's
    second_reader gives the program's digest, its rows and pairs, and for each lab claim the pairs both decided
    alike and those only one side decided; or none_because.

    Raises ValidationError: verdicts_disagree (the counts and the first 100 are in an asset, the output
    "disagreement" of the failed event), frame_mismatch when the reader now expects other pairs than the frame,
    and the errors of build_audit, the reader and every phase.
    """
    if stream_plan.active(run.contract):
        return _stream_report(run, window, private_hourly)
    outputs: dict[str, str] = {}
    if _needs_verdicts(run):
        _, outputs["second_verdicts"] = _read_again(
            run, "second_verdicts", run.state.digests.get("second_reader_program"), verdicts=True
        )
    audit = _audit(run, window, outputs.get("second_verdicts"))
    data = {"counts": audit["counts"], "claims": audit["claims"], "headline": audit["headline"]}
    outputs["audit"] = run.store.put_asset(audit)
    return PhaseResult("build_audit_report", outputs, data)


def _stream_report(run: Run, window: str, request: stream_followup.Request | None) -> PhaseResult:
    """Rebuild the complete private exposure, including prior evidence on correction."""
    report = _stream_projection(run, window, request=request)
    outputs = {"stream_audit": run.store.put_asset(report)}
    return PhaseResult(
        "build_audit_report",
        outputs,
        {name: report[name] for name in ("counts", "claims", "headline", "failures")},
    )


def _stream_projection(
    run: Run,
    window: str,
    *,
    selection: stream_selection.Selection | None = None,
    request: stream_followup.Request | None = None,
    reviewing: bool = False,
    verification: stream_audit.Verification | None = None,
) -> dict[str, Any]:
    terminal = next(_proofs(run, "check_population"), None)
    native.require(terminal is not None and run._judged_on is not None, "native_unsupported")
    assert terminal is not None
    events = run.ledger.events()
    if verification is not None:
        events = verification.before(events)
    suffix = (
        partial(stream_audit.review_suffix, corrected=request is not None)
        if reviewing
        else stream_audit.qualification_suffix
    )
    native.require(
        (stream_audit.audit_suffix if selection is None else suffix)(events, terminal["seq"]),
        "native_unsupported",
    )
    deadline = time.monotonic() + min(3600.0, _time_left(run))
    if request is not None:
        active = verification.events if verification else events
        native.require(request.terminal == terminal["hash"] and request.head == active[-1]["hash"])
        deadline = min(deadline, request.prior.deadline)
    _check_sources_on_disk(run.folder, run.contract)
    spec = stream_readers.validate(run.contract, run.folder)
    example = _worked_facts(run)
    native.require(example is not None and not _needs_verdicts(run), "native_unsupported")
    assert example is not None
    restrictions = _restrictions(run)
    head = {"seq": terminal["seq"], "hash": terminal["hash"]}
    with Store(run.store.root, readonly=True) as reader:
        extra = 0 if selection is None else stream_selection.scratch_bytes(selection.expected)
        workers = stream_audit.admit(
            run.store, run.contract, run.state.digests, run.workers.count, deadline, extra=extra
        )
        with tempfile.TemporaryDirectory(dir=run.store.root.parent) as temp:
            report = stream_audit.build(
                reader,
                run.ledger,
                head,
                Path(temp),
                workers=workers,
                deadline=deadline,
                window=window,
                example=example,
                restrictions=restrictions,
                select=selection.part if selection is not None else None,
                prior=request.prior if request else None,
                reviewing=reviewing,
                verification=verification,
            )
    native.require(
        report["contract_content_sha256"] == run.state.contract_content_sha256
        and report["inputs"].items() <= run.state.digests.items()
        and spec == stream_readers.validate(run.contract, run.folder)
        and time.monotonic() < deadline
    )
    _check_sources_on_disk(run.folder, run.contract)
    return report


def _stream_qualify(
    run: Run, golden_path: Path, request: stream_followup.Request | None = None
) -> PhaseResult:
    """Check an hourly exposure. A passing receipt cannot authorize publication."""
    results, entries, _ = _stream_evaluate(run, golden_path, request=request)
    review_digest = run.store.put_asset(entries)
    native.require(review_digest == results["review"])
    failures = results["failures"]
    run._kept = {"stream_qualification": run.store.put_asset(results), "review": review_digest}
    _stop_on(failures, "not_qualified", "Inspect the streaming qualification and repeat the failed checks.")
    return PhaseResult("qualify_investigation", run._kept, results)


def _stream_evaluate(
    run: Run,
    golden_path: Path,
    *,
    qualified: dict[str, Any] | None = None,
    history: Any = None,
    request: stream_followup.Request | None = None,
    verification: stream_audit.Verification | None = None,
) -> tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, Any]]]:
    native.require("x_stream_truth" in run.contract["extensions"], "native_unsupported")
    prior = next(_proofs(run, "build_audit_report"), None)
    native.require(prior is not None and run._judged_on is not None)
    assert prior is not None
    native.require("stream_audit" in run.state.digests, "audit_mismatch")
    receipt = run.state.digests["stream_audit"]
    latest = next(e for e in reversed(run.ledger.events()) if e["phase"] == "build_audit_report")
    audit_outputs = {"stream_audit": receipt}
    if request is not None:
        audit_outputs["build_audit_report_charge"] = run.state.digests["build_audit_report_charge"]
    native.require(prior == latest and prior["outputs"] == audit_outputs)
    signed = _load(run, "stream_audit")
    native.require(
        signed["schema"]
        == ("bettong.hourly-corrected-audit/1" if request else "bettong.hourly-first-audit/1")
    )
    results, _, _ = _regression_checks(run, golden_path)
    expected = signed["verdict_totals"]["UNSAT"]
    run.store._reserve(stream_selection.scratch_bytes(expected))
    deadline = time.monotonic() + min(3600, _time_left(run))
    try:
        with (
            tempfile.TemporaryDirectory(dir=run.store.root.parent) as temp,
            closing(
                stream_selection.Selection(run.contract, Path(temp) / "review.sqlite", expected, deadline)
            ) as selection,
        ):
            if history is not None:
                native.require(request is not None and qualified is not None)
                selection.history = history
            report = _stream_projection(
                run,
                signed["frame"]["window"],
                selection=selection,
                request=request,
                reviewing=qualified is not None,
                verification=verification,
            )
            native.require(
                digest_of(report) == receipt and canonical_json_bytes(report) == canonical_json_bytes(signed),
                "audit_mismatch",
            )
            entries = selection.entries()
            records = [] if qualified is None else selection.selected_records(entries)
    except sqlite3.Error as error:
        raise BlockedError(
            "Review index unavailable.",
            code="not_qualified",
            next_action="Check scratch capacity and repeat qualification.",
        ) from error
    declared, failures = _publication_policy(run.contract, run.policy)
    failures.extend(report["failures"])
    failures.extend(_regression_failures(results, run.contract if declared else None))
    native.require(run.store.get_asset(receipt) == signed)
    review_digest = digest_of(entries)
    results.update(
        schema="bettong.hourly-corrected-qualification/1"
        if request
        else "bettong.hourly-first-qualification/1",
        contract=run.state.contract_content_sha256,
        audit=receipt,
        results=report["inputs"]["stream_results"],
        review=review_digest,
        head=run._judged_on if qualified is None else qualified,
        replay=report["counts"]["processed"],
        failures=failures,
    )
    return results, entries, records


def _stream_selected(
    run: Run,
    *,
    for_candidate: bool = False,
    history: Any = None,
    verification: stream_audit.Verification | None = None,
    request: stream_followup.Request | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Rebuild a successful qualification under the current independent review session."""
    events = run.ledger.events()
    if not for_candidate:
        findings.independent(events, run.actor.session_id)
    proof = next(_proofs(run, "qualify_investigation"), None)
    native.require(proof is not None and run._judged_on == run.ledger.head(), "findings_missing")
    assert proof is not None
    pins = run.state.digests
    names = {"review", "stream_qualification"}
    if request is not None:
        names.add("qualify_investigation_charge")
    native.require(
        proof["seq"] >= 2 and proof["outputs"].keys() == names and proof["outputs"].items() <= pins.items(),
        "findings_missing",
    )
    prior = events[proof["seq"] - 2]
    bound = {"seq": prior["seq"], "hash": prior["hash"]}
    expected = {**proof["inputs"], **proof["outputs"]}
    prefix = events if verification is None else verification.before(events)
    for event in prefix[proof["seq"] :]:
        if event["phase"] == "build_publication_candidate":
            from bettong.stream_audit import retryable_candidate

            native.require(
                retryable_candidate(event, corrected=request is not None) and event["inputs"] == expected,
                "findings_missing",
            )
            continue
        native.require(event["phase"] in ("review_sheets", "review_contradictions"), "findings_missing")
        if event["status"] == "ok":
            native.require(
                event["inputs"] == expected and event["actor"]["role"] == "falsifier", "findings_missing"
            )
    receipt = _load(run, "stream_qualification")
    entries = _review_list(run, pins)
    native.require(
        receipt["head"] == bound and receipt["review"] == pins["review"] and receipt["failures"] == [],
        "findings_missing",
    )
    _check_sources_on_disk(run.folder, run.contract)
    _check_example_verdicts(run)
    golden = run.store.raw_path(run.contract["regression"]["golden_sha256"])
    rebuilt, current, records = _stream_evaluate(
        run,
        golden,
        qualified=bound,
        verification=verification,
        request=request,
        **({"history": history} if history is not None else {}),
    )
    native.require(
        digest_of(rebuilt) == pins["stream_qualification"]
        and canonical_json_bytes(receipt) == canonical_json_bytes(rebuilt)
        and digest_of(current) == pins["review"]
        and canonical_json_bytes(entries) == canonical_json_bytes(current)
        and run.ledger.events() == events,
        "findings_missing",
    )
    run.store.check_asset(pins["review"])
    run.store.check_asset(pins["stream_qualification"])
    return current, records


def _needs_verdicts(run: Run) -> bool:
    return "none_because" not in run.contract["second_reader"] and any(
        c["check"] == "lab" for c in run.contract["claims"]
    )


def _audit(run: Run, window: str, verdicts: str | None = None, *, verify: bool = False) -> dict[str, Any]:
    used = ("sources", "observations", "units", "frame", "evidence", "second")
    inputs = {name: run.state.digests[name] for name in used}
    if _needs_verdicts(run):
        verdicts = verdicts or run.state.digests["second_verdicts"]
        inputs["second_verdicts"] = verdicts
    index = _index(run)
    if index["observations"] != run.state.digests["observations"]:
        raise _packs_disagree("the evidence was made from other observations")
    history = History.at(
        run.store, _events_of(run.ledger, run.contract["investigation"]), run.contract, run.state.digests
    )
    report = history.report()
    restrictions = _restrictions(run)
    audit = build_audit(
        restrictions=restrictions,
        contract=run.contract,
        history=report,
        inspect_pack=partial(history.inspect_pack, report, verify),
        frame={"kind": FRAME_KIND[run.contract["mode"]], "window": window},
        evidence=_evidence(run, index),
        expected_refs=_frame_pairs(run),
        inputs=inputs,
        made_by=index["made_by"],
        second_reader=partial(
            _second_reader, run, index, verdicts=verdicts
        ),  # compared once the evidence is counted
        example=_worked_facts(run),
    )
    if native.active(run.contract):
        audit["native"] = native.roots(
            run.contract, _load(run, "native_columns"), _load(run, "native_results")
        )
    if audit["packs"] != index["packs"]:
        raise ValidationError(
            "the evidence index does not describe its packs",
            code="evidence_mismatch",
            next_action="Run check_population and every phase after it again.",
        )
    return audit


def _second_reader(
    run: Run, index: Mapping[str, Any], second: Second | None = None, *, verdicts: str | None = None
) -> dict[str, Any]:
    """Return the audit's second_reader, after comparing the verdicts of the "lab" claims with the records that
    index lists. second is what the second reader has just written; None: what the audit stored for the lab claims.
    """
    settings = run.contract["second_reader"]
    if "none_because" in settings:
        return dict(settings)
    if second is None:
        kept = run.store.get_asset(verdicts) if verdicts else _load(run, "second")
        packs = tuple(kept["verdict_packs"])
        second = Second(kept["program_sha256"], kept["rows"], kept["pairs"], (), (), packs, {}, run.store)
        second = replace(second, tick=partial(_time_left, run))
    lab = [claim["id"] for claim in run.contract["claims"] if claim["check"] == "lab"]
    entries = [entry for entry in index["packs"] if entry["claim_id"] in lab]
    found = compare_verdicts(second, _verdicts(run, entries))
    if found:
        asset = run.store.put_asset({"counts": found.counts, "first": found.first})
        run._kept = {**run._kept, "disagreement": asset}
        raise ValidationError(
            f"the second reader decides otherwise: {_counted({'verdicts': found})}",
            code="verdicts_disagree",
            next_action=f"The asset {asset} holds the first of them. Find out which side is wrong, and do not "
            "edit either to match.",
        )
    return {
        "program_sha256": second.program_sha256,
        "rows": second.rows,
        "pairs": second.pairs,
        "verdicts": {
            claim_id: {
                "agreed": found.agreed[claim_id],
                "second_decides": found.second_decides[claim_id],
                "first_decides": found.first_decides[claim_id],
            }
            for claim_id in lab
        },
    }


def _verdicts(run: Run, entries: Sequence[Mapping[str, Any]]) -> Iterator[tuple[str, str, str]]:
    """Yield (claim_id, unit_ref, verdict) of the records of these entries of an evidence index, checked."""
    if not entries:
        return
    packs = _evidence(run, {"packs": entries})
    for entry, records in checked_packs(packs, contract=run.contract, listed=entries, need="counts"):
        for record in records:
            yield entry["claim_id"], record["subject"]["ref"], record["with_late"]


def _checked_audit(run: Run) -> dict[str, Any]:
    """Return the audit after building it again from the evidence and the pairs the reader expects now."""
    audit = _load(run, "audit")
    again = _audit(run, audit["frame"]["window"], verify=True)
    differing = sorted(name for name in audit.keys() | again.keys() if audit.get(name) != again.get(name))
    if differing:
        raise ValidationError(
            f"the audit differs from a rebuild in: {', '.join(differing)}",
            code="audit_mismatch",
            next_action="Run validate_population and every phase after it again.",
        )
    return audit


@_phase
def qualify_investigation(
    run: Run, *, golden_path: Path, private_hourly: stream_followup.Request | None = None
) -> PhaseResult:
    """Run every gate that needs no attestation, and store the asset "qualification".

    The gates are those of can_promote, on an audit rebuilt from the evidence, and a replay of every decisive
    record and every declared one. The rows of every record must be those of the packs of rows. The asset holds
    golden, controls, replay (the number of records replayed), unproven (by "linear" claim, the verified records in
    which deciding again did not come to every word), failures and, when the re-decider ran, command_sha256.

    When solver.independent.engine is lean, every certificate of every declared record, golden unit and
    worked example of a "linear" claim also goes to the program that solver.independent.command names, which speaks as lean/
    (bettong-check) does: one process for a pack of records, within timeout_seconds, and no adapter. solver_calls is
    charged one for each such record before the first call. A certificate it does not accept is verdict_mismatch, a
    program that cannot start redecider_missing, and no answers redecider_failed.

    The golden file must be one the reader can decode. regression.expected gives, by claim id, the verdict of
    each of its units; exactly those pairs are checked, like any other, second methods included, and a unit
    that no claim lists is refused (unexpected_unit). Its units need not be expected units.

    Before the gates, the documents are checked again, and every case of the worked example is decided as a golden
    unit is, with the same charges; its verdict must be the case's (worked_example_mismatch, document_changed,
    example_changed).

    Raises BlockedError (not_qualified) naming every failed code, also when the replay is cut short after a
    failure was found: then the code that stopped it is named too. The asset is kept, and its digest is in the
    outputs of the blocked event. Raises PreconditionError (golden_drift, no_negative_controls),
    ValidationError (audit_mismatch, frame_mismatch, verdict_mismatch, evidence_mismatch, verdicts_disagree,
    command_changed), PreconditionError
    (redecider_missing), BlockedError (redecider_failed), and the errors of check_population and every phase.
    """
    _check_sources_on_disk(run.folder, run.contract)
    if _has_example(run.contract):
        _check_example_verdicts(run)
    if stream_plan.active(run.contract):
        return _stream_qualify(run, golden_path, private_hourly)
    results = _evaluate(run, "qualification", golden_path)
    entries = review.select_entries(run.contract, _review_records(run, _load(run, "audit")))
    run._kept["review"] = run.store.put_asset(entries)
    return PhaseResult("qualify_investigation", run._kept, results)


def _native_slow(run: Run) -> bool:
    return native.active(run.contract) and any(
        c["route"] == "slow" for c in native.plan_for(run.contract)["claims"]
    )


def _regression_checks(
    run: Run, golden_path: Path
) -> tuple[dict[str, Any], list[RegressionCase], dict[str, int]]:
    """Run both regression sets, including the installed engine for native claims."""
    checker = run.adapters.checker
    readings = {claim["id"]: len(claim.get("readings", ())) for claim in run.contract["claims"]}
    if checker is None and not all(readings.values()):
        raise checker_missing()
    golden = check_golden(run.contract, golden_path, partial(_golden_outcomes, run))
    # A control of a "linear" claim is decided by Bettong: its calls are reserved at their most, two a reading,
    # and settled with what was made.
    name_of_set = "set of negative controls"
    most = call_adapter(
        name_of_set, lambda: sum(2 * readings.get(item.claim_id, 0) for item in run.adapters.controls)
    )
    _charge_solver(run, most)
    spent: list[int] = []
    controls = call_adapter(
        name_of_set,
        lambda: run_negative_controls(
            None
            if checker is None
            else lambda claim_id, unit_ref, rows, contract: checker.check(
                claim_id, unit_ref, rows, dict(contract)
            ),
            run.adapters.controls,
            run.contract,
            spent=spent,
        ),
    )
    run.usage.solver_calls += sum(spent) - most  # a set that fails keeps all it reserved
    results: dict[str, Any] = {
        "golden": [asdict(case) for case in golden],
        "controls": controls,
    }
    if native.active(run.contract):
        cases = list(run.adapters.controls)
        goals = {(item.claim_id, item.name): item.expected.value for item in cases}
        native.require(
            len(goals) == len(cases) and len({item.name for item in cases}) == len(cases),
            "native_regression_mismatch",
        )
        control_rows = [
            [item.name, table, digest_of(item.rows), row["ref"], row["values"]]
            for item in cases
            for table, entries in item.rows.items()
            for row in entries
        ]
        if cases:
            certificates: list[dict[str, Any]] = []
            if _native_slow(run):
                under = replayer(run.contract)._replace(second=_second_checker(run))
                for item in sorted(cases, key=lambda case: (case.claim_id, case.name)):
                    sha = digest_of(item.rows)
                    source = {"id": "control", "url": public_url("local:control"), "sha256": sha}
                    rows = {
                        table: [dict(row, source_sha256=sha) for row in entries]
                        for table, entries in item.rows.items()
                    }
                    certificates.append(
                        _decide_here(run, under, item.claim_id, item.name, rows, {sha: source})
                    )
                _check_certificates(run, under, certificates, "controls")
            results["native_controls"] = native.check_regression(
                run.contract, control_rows, goals, certificates
            )
    if stream_plan.active(run.contract):
        native.require(run._stream_lean.keys() == {"example", "golden"})
        results["regression_lean"] = dict(run._stream_lean)
    return results, list(golden), readings


def _evaluate(run: Run, name: str, golden_path: Path) -> dict[str, Any]:
    """Compute every result that can be computed again, store them as the output name, and stop on a failure."""
    audit = _checked_audit(run)
    results, golden, readings = _regression_checks(run, golden_path)
    controls = results["controls"]
    packs = _evidence(run, audit)
    failures: list[dict[str, str]] | None = None
    replayed = 0
    unproven = {claim_id: 0 for claim_id, count in sorted(readings.items()) if count}
    try:
        gate = can_promote(run.contract, audit, results, None, run.policy, evidence=packs).failures
        failures = [failure for failure in gate if failure["code"] != "attestation_missing"]
        under = _replayer(run)._replace(second=_second_checker(run))
        if under.second is not None:  # one call for each declared record, charged before any is made
            _charge_solver(run, sum(e["records"] for e in audit["packs"] if e["claim_id"] in under.linear))
        for claim_id, _, digest, recorded, ours, replay in _replayed(run, under, against_population=True):
            # Every declared record: a stored UNKNOWN or UNAVAILABLE must follow from its rows too.
            if ours or recorded in DECISIVE:
                found = replay()
                replayed += 1
                # As a replay kit counts it: decided again, but not something anybody can check from the record.
                if claim_id in unproven and found.unproven:
                    unproven[claim_id] += 1
                if recorded in DECISIVE and found.status != "verified":
                    action = f"Make {digest} replay: {found.detail}"
                    failures.append({"code": "replay_inconclusive", "next_action": action})
    except (BettongError, KeyboardInterrupt) as error:
        code = error.code if isinstance(error, BettongError) else "interrupted"
        # Without what the gate had collected: what needs no pack is judged again.
        if failures is None:
            failures = [
                *gate_failures(audit, run.contract, audit["claims"], readers_checked=False),
                *qualify(golden=golden, controls=controls).failures,
            ]
        if code not in NOT_JUDGED or not failures:
            raise
        # The error alone would look harmless, and hide the failures already found.
        failures.append(
            {
                "code": code,
                "next_action": "Not every record was replayed. Fix the other failures, then run it again.",
            }
        )
    results |= {"replay": replayed, "unproven": unproven, "failures": failures}
    if run._program is not None:
        results["command_sha256"] = run.contract["solver"]["independent"]["command_sha256"]
    run._kept = {name: run.store.put_asset(results)}
    _stop_on(failures, "not_qualified", f"The asset {run._kept[name]} lists what to do for each.")
    return results


def _stop_on(failures: Sequence[Mapping[str, str]], code: str, next_action: str) -> None:
    if failures:
        codes = ", ".join(sorted({failure["code"] for failure in failures}))
        raise BlockedError(f"gates failed: {codes}", code=code, next_action=next_action)


def _golden_outcomes(run: Run, path: Path) -> dict[str, dict[str, str]]:
    """Return the verdict of every pair of regression.expected that has a row in a reported table."""
    run.store.ingest_file(path)  # the reader is given files by hash
    sha256 = run.contract["regression"]["golden_sha256"]
    source = {"id": "golden", "url": public_url("local:golden"), "sha256": sha256}
    rules = _rules(run)
    # From the lines, as the population's are: the checker gets copies, never the reader's own objects.
    rows = _unpacked(rules, (loads_strict(line) for _, line in _decode_file(run, rules, sha256)))
    expected = run.contract["regression"]["expected"]
    pairs = [(claim_id, unit) for claim_id, outcomes in sorted(expected.items()) for unit in sorted(outcomes)]
    listed = {unit for _, unit in pairs}
    raise_problems(
        "golden file",
        (f"$[{at}]: a unit no claim lists" for at, row in enumerate(rows) if row["unit_ref"] not in listed),
        code="unexpected_unit",
        next_action="Remove the unit from the golden file, or list it in regression.expected.",
    )
    units = _population(rules, rows, pairs)
    under = replayer(run.contract)._replace(second=_second_checker(run))
    verdicts: dict[str, dict[str, str]] = {}
    declared: list[dict[str, Any]] = []
    for claim_id, unit in pairs:
        # Ordered by place, so that the reader's order changes nothing.
        items = sorted(units.get(unit, []), key=itemgetter("table", "source_sha256", "ref"))
        if _is_published(rules, claim_id, items):
            if claim_id in under.linear:
                claim_rows = _claim_rows(rules, claim_id, items)
                record = _decide_here(run, under, claim_id, unit, claim_rows, {sha256: source})
                declared.append(record)
            else:
                record = _check_unit(run, rules, claim_id, unit, items, {sha256: source})
            verdicts.setdefault(claim_id, {})[unit] = record["verdict"]
    _check_certificates(run, under, declared, "golden")
    if native.active(run.contract):
        native.check_regression(
            run.contract,
            [[row["unit_ref"], row["table"], sha256, row["ref"], row["values"]] for row in rows],
            {(name, unit): expected[name][unit] for name, unit in pairs},
            declared,
        )
    return verdicts


def _check_certificates(run: Run, under: Replayer, declared: list[dict[str, Any]], kind: str) -> None:
    """Check example and golden certificates with the same independent program and solver budget."""
    calls = len(declared)
    coverage = None
    if stream_plan.active(run.contract):
        from bettong.stream_lean import regression_coverage

        coverage = regression_coverage(declared)
        calls = coverage["ordinary"] + coverage["wider"]
    elif _native_slow(run):
        calls = sum(
            part["certificate"] is not None
            for record in declared
            for entry in loads_strict(record["derivation"]["payload"])["readings"]
            for part in (entry, entry["wider"])
            if part is not None
        )
    if coverage is not None or _native_slow(run):
        engine = native.binding(run.contract)
        command = (str(engine.path.with_name("bettong-check")),)
        checker = run.contract["extensions"]["x_native"]["checker"]
        check_program(command, checker)
        _charge_solver(run, calls)
        pinned = under._replace(
            second=(command, run.contract["solver"]["timeout_seconds"], time.monotonic() + _time_left(run))
        )
        for refused in ask_second(dict(enumerate(declared)), pinned).values():
            raise refused
        check_program(command, checker)
        native.require(native.binding(run.contract) == engine)
        if coverage is not None:
            run._stream_lean[kind] = coverage
    if under.second is not None and declared:
        _charge_solver(run, calls)
        for refused in ask_second(dict(enumerate(declared)), under).values():
            raise refused


def _replay(run: Run, record: Mapping[str, Any], under: Replayer, *, raw_lab: bool = False) -> ReplayResult:
    """Replay a record that has passed check_evidence, and run the re-decider too when it decided the record or
    the contract's engine is lean. A declared record is replayed against its rows alone, and decided once
    more, charged to solver_calls, when something in it rests on a solver's word. The checker that qualification and
    attestation ask about declared records runs in the replay of their packs (_evaluate), not here.

    The record is verified only when both derive its verdict again. Raises BlockedError (second_method_missing)
    without a re-decider in Adapters, PreconditionError (redecider_missing) without its binary, ValidationError
    (verdict_mismatch) when it decides otherwise, and the errors of replay_checked and the adapters.
    """
    replay, lean = run.adapters.replay, run.adapters.lean
    timeout = min(run.contract["solver"]["timeout_seconds"], _time_left(run))
    judge = partial(
        replay_checked,
        record,
        solver=partial(_solve, run),
        adapter=replay and (lambda copy: call_adapter("replay", partial(replay, copy))),
        timeout_seconds=timeout,
        under=under,
        raw_lab=raw_lab,
    )
    result = judge()
    claim_id = record["subject"]["grain"]["claim_id"]
    if claim_id in under.linear:
        if not result.unproven:
            return result
        most = 2 * len(under.rules.claims[claim_id].readings)
        spent: list[int] = []
        _charge_solver(run, most)  # reserved, then settled with what deciding again took
        try:
            return judge(again=True, spent=spent)
        finally:
            run.usage.solver_calls += sum(spent) - most if spent else 0
    needs_lean = run.contract["solver"]["independent"]["engine"] == "lean" or any(
        item["id"] == "method:lean" for item in record["subclaims"]
    )
    if result.status != "verified" or not needs_lean:
        return result
    if lean is None:
        raise _second_method_missing(["lean"])
    found = _with_verdict("lean", _redecide(run, lean, record))
    if found.verdict not in DECISIVE:
        return ReplayResult(
            "inconclusive", found.verdict, f"re-decider: {found.verdict.value} {found.detail or 'no verdict'}"
        )
    if found.verdict != result.verdict:
        raise ValidationError(
            f"record says {result.verdict}, but the re-decider derived {found.verdict}",
            code="verdict_mismatch",
            next_action="Do not use this record. Rebuild the evidence from its source.",
        )
    return result


@_phase
def build_publication_candidate(
    run: Run, *, private_hourly: stream_followup.Request | None = None
) -> PhaseResult:
    """Build the manifest and its files from the evidence, which must be that of the audit, and store the asset
    "manifest". The CSV is written in pieces.

    A frozen or prospective contract needs qualification, and gives a candidate. An exploratory one needs only
    the audit, and gives a preliminary manifest, which can never be attested. The outputs also bind "claim",
    the claim digest, and "audit". Once the event is recorded, the store's candidate pointer names the
    manifest, preliminary ones too. Nothing is written outside the store: a preliminary manifest leaves it only
    in a replay kit.

    Raises PolicyDeniedError (preliminary_not_allowed), PreconditionError (correction_not_opened, when another
    edition is promoted and this one does not supersede it), and the errors of derive_publication,
    build_manifest, Store and every phase.
    """
    if stream_plan.active(run.contract):
        if private_hourly is not None:
            return _corrected_candidate(run, private_hourly)
        return _stream_candidate(run)
    preliminary = run.contract["mode"] == "exploratory"
    if preliminary and not run.contract["publication"]["allow_preliminary"]:
        raise PolicyDeniedError(
            "the contract does not allow a preliminary manifest",
            code="preliminary_not_allowed",
            next_action="Freeze the contract, or set publication.allow_preliminary in a new version.",
        )
    columns = run.contract["publication"]["csv_columns"]
    audit, index = _load(run, "audit"), _index(run)
    # Validate the listed packs and their source bindings before using them for review.
    rows = evidence_rows(_evidence(run, index), contract=run.contract, listed=audit["packs"])
    reviews = _reviews(run, audit)
    if audit["restricted"]:
        fields: dict[str, str | None] = dict.fromkeys(FIELDS)
        stored: dict[str, str] = {}
    else:
        fields, stored = derive_publication(
            rows, columns, run.adapters.formatter, write=run.store.put_asset_bytes
        )
    manifest = _manifest(run, "preliminary" if preliminary else "candidate", fields, stored, reviews)
    if not preliminary:
        _require_succession(run, manifest["claim_digest"])
    outputs = {
        "manifest": run.store.put_asset(manifest),
        "claim": manifest["claim_digest"],
        "audit": run.state.digests["audit"],
    }
    check = partial(validate_manifest, contract=run.contract)
    run._then = partial(run.store.set_pointer, "candidate", outputs["manifest"], check)
    return PhaseResult("build_publication_candidate", outputs, {"manifest": manifest})


def _corrected_candidate(run: Run, request: stream_followup.Request) -> PhaseResult:
    """Build a new claim after fresh review, including changed historical row relevance."""
    manifest = _corrected_manifest(run, stream_followup.with_capacity(request))
    outputs = {"stream_candidate": run.store.put_asset(manifest), "claim": manifest["claim_digest"]}
    return PhaseResult("build_publication_candidate", outputs, {"manifest": manifest})


def _corrected_manifest(
    run: Run,
    request: stream_followup.Request,
    verification: stream_audit.Verification | None = None,
) -> dict[str, Any]:
    """Rebuild the same logical claim at its original review head for both sessions."""
    from bettong import stream_corrected, stream_review

    events = run.ledger.events()
    head = run._judged_on
    native.require(head == run.ledger.head() and head is not None and head["hash"] == request.head)
    assert head is not None
    terminal = next(_proofs(run, "check_population"), None)
    native.require(terminal is not None and terminal["hash"] == request.terminal)
    assert terminal is not None
    if verification:
        before = verification.before(events)
        head = {"seq": len(before), "hash": before[-1]["hash"]}
    history = stream_review.HistoricalRows(
        {
            ruling.item["target"]["unit"]
            for ruling in findings.rulings(run.store, events[: terminal["seq"]]).values()
            if ruling.item["target"]["unit"] is not None
        }
    )
    entries, records = _stream_selected(
        run, for_candidate=True, request=request, history=history, verification=verification
    )
    reviews = findings.judge_corrected_hourly(
        run.store,
        events,
        run.contract,
        records,
        entries,
        actor=run.actor.session_id,
        terminal={"hash": request.terminal, "seq": terminal["seq"]},
        historical_rows=history.complete(),
    )
    native.require(not _restrictions(run) and run.adapters.formatter is None, "native_unsupported")
    pins = _established(run, "build_publication_candidate")
    deadline = min(request.prior.deadline, time.monotonic() + _time_left(run))
    with tempfile.TemporaryDirectory(dir=run.store.root.parent) as temp:
        manifest = stream_corrected.build(
            run.store,
            run.contract,
            pins,
            reviews,
            head,
            deadline,
            work=Path(temp),
            reserve=request.prior.reserve,
        )
    native.require(run.ledger.events() == events and time.monotonic() < deadline)
    return manifest


def _stream_candidate(run: Run) -> PhaseResult:
    """Commit a private, reviewed subject for independent verification, without promotion."""
    from bettong import stream_candidate

    native.require(
        run._judged_on is not None and _current(run) is None and run.store.get_pointer("latest") is None,
        "native_unsupported",
    )
    assert run._judged_on is not None
    entries, records = _stream_selected(run, for_candidate=True)
    reviews = findings.judge_first_hourly(
        run.store, run.ledger.events(), run.contract, records, entries, actor=run.actor.session_id
    )
    native.require(not _restrictions(run) and run.adapters.formatter is None, "native_unsupported")
    manifest = stream_candidate.build(
        run.store,
        run.contract,
        run.state.digests,
        reviews,
        run._judged_on,
        time.monotonic() + _time_left(run),
    )
    outputs = {"stream_candidate": run.store.put_asset(manifest), "claim": manifest["claim_digest"]}
    return PhaseResult("build_publication_candidate", outputs, {"manifest": manifest})


def _manifest(
    run: Run,
    status: str,
    fields: Mapping[str, str | None],
    files: Mapping[str, str],
    reviews: Mapping[str, Any],
) -> dict[str, Any]:
    superseded = _load(run, "supersedes")["claim_digest"] if "supersedes" in run.state.digests else None
    return build_manifest(
        reviews=reviews,
        contract=run.contract,
        status=status,
        fields=fields,
        sources=_load(run, "sources"),
        files=files,
        audit=_load(run, "audit"),
        supersedes=superseded,
    )


def _promotions(run: Run) -> list[dict[str, Any]]:
    """Return the event of every promotion, under any contract version. The last names the current edition."""
    return [
        event
        for event in _events_of(run.ledger, run.contract["investigation"])
        if (event["phase"], event["status"]) == ("promote_publication", "ok")
    ]


def _current(run: Run) -> dict[str, Any] | None:
    return next(reversed(_promotions(run)), None)


def _cut_short(run: Run) -> bool:
    """Tell whether the current edition was made under this contract, and is not known to be complete."""
    current = _current(run)
    return (
        current is not None
        and current["inputs"]["contract"] == run.state.contract_content_sha256
        and run.store.get_pointer("latest") != current["outputs"]["edition"]
    )


def _edition(run: Run, event: Mapping[str, Any]) -> dict[str, Any]:
    """Return the edition of a promotion event, after checking that a verifier's event attested just that."""
    digest, contract = event["outputs"]["edition"], event["inputs"]["contract"]
    try:
        edition: dict[str, Any] = run.store.get_asset(digest)
    except PreconditionError as error:
        if error.code != "object_missing":
            raise
        raise PreconditionError(
            "the edition recorded in the ledger is not in this data root",
            code="edition_elsewhere",
            next_action="Work in the data root that promoted it. An investigation has one data root.",
        ) from None
    validate_manifest(edition)
    signed = {
        "attested": digest_of({**edition, "status": "attested"}),
        "attestation": edition["attestation"],
    }
    attested = any(
        (other["phase"], other["status"]) == ("attest_publication", "ok")
        and other["seq"] < event["seq"]
        and other["inputs"].get("contract") == contract
        and signed.items() <= other["outputs"].items()
        for other in _events_of(run.ledger, run.contract["investigation"])
    )
    made = (edition["status"], edition["claim_digest"], edition["contract_content_sha256"])
    if not attested or made != ("promoted", event["outputs"]["claim"], contract):
        raise ValidationError(
            f"event {event['seq']} records an edition that no attestation in the ledger is about",
            code="attestation_not_recorded",
            next_action="promote_publication did not write that event. Publish nothing. Find out what did, then "
            "restore the ledger and the data root from a copy made before it.",
        )
    return edition


def _require_succession(run: Run, claim: str | None = None) -> None:
    """Refuse unless no edition is current, a correction of the current one is open, or it makes this claim."""
    current = _current(run)
    if (
        current
        and current["outputs"]["edition"] != run.state.digests.get("supersedes")
        and current["outputs"]["claim"] != claim
    ):
        raise PreconditionError(
            "an edition is promoted, and no correction of it was opened under this contract",
            code="correction_not_opened",
            next_action="Run open_correction, then every phase from register_sources. An edition whose files were "
            "not all written is completed by running promote_publication again, or by the next promotion.",
        )


def _corrected_subject(run: Run, trusted_claim: object, trusted_head: object) -> dict[str, Any]:
    from bettong import stream_corrected_subject

    if not isinstance(trusted_claim, str) or not isinstance(trusted_head, dict):
        raise ValidationError("Corrected candidate trust is missing.", code="candidate_mismatch")
    return stream_corrected_subject.validate(
        run.ledger.events(),
        run.state.digests,
        run.contract,
        _load(run, "stream_candidate"),
        trusted_claim,
        trusted_head,
        run.actor.session_id,
    )


def _attest_correction(
    run: Run,
    golden: Path,
    trusted_claim: str | None,
    trusted_head: Mapping[str, Any] | None,
    request: stream_followup.Request,
) -> PhaseResult:
    """Independently reread, recompute and attest an already committed correction."""
    from bettong import stream_candidate, stream_corrected

    request = stream_followup.with_capacity(request)
    event = _corrected_subject(run, trusted_claim, trusted_head)
    events = run.ledger.events()
    pins = run.state.digests
    saved = _load(run, "stream_candidate")
    head = run._judged_on
    deadline = min(request.prior.deadline, time.monotonic() + _time_left(run))
    native.require(
        head is not None
        and head == run.state.ledger_head == run.ledger.head()
        and head["hash"] == request.head
        and run.adapters.formatter is None
        and not _restrictions(run)
        and file_sha256(golden) == run.contract["regression"]["golden_sha256"],
        "candidate_mismatch",
    )
    assert head is not None
    run._action = "verify corrected hourly evidence"
    verification = stream_audit.Verification(events, event, partial(_charge_solver, run))
    sources = stream_lifecycle.source_map(run.contract, run.store, pins)
    native.require(sources and set(sources) == {source["sha256"] for source in _load(run, "sources")})
    for source in sources.values():
        source.check(run.store, deadline)
    _check_sources_on_disk(run.folder, run.contract)
    facts, program = _read_example_twice(run)
    native.require(digest_of(facts) == pins["example"] and program == pins["second_reader_program"])
    outputs, reread = stream_lifecycle.run_phase(
        "compare_readers",
        run.contract,
        run.folder,
        run.store,
        pins,
        workers=run.workers.count,
        deadline=min(deadline, time.monotonic() + run.contract["second_reader"]["timeout_seconds"]),
    )
    native.require(outputs == {"stream_agreements": pins["stream_agreements"]}, "readers_disagree")
    rebuilt = _corrected_manifest(run, request, verification)
    native.require(
        canonical_json_bytes(saved) == canonical_json_bytes(rebuilt)
        and digest_of(rebuilt) == pins["stream_candidate"]
        and not _restrictions(run)
        and events == run.ledger.events()
        and sources == stream_lifecycle.source_map(run.contract, run.store, pins)
    )
    for source in sources.values():
        source.check(run.store, deadline)
    _check_sources_on_disk(run.folder, run.contract)
    run.store.check_asset(pins["stream_candidate"])
    receipt = stream_corrected.verification_receipt(
        rebuilt,
        event,
        verification.sample,
        reread,
        run.actor.session_id,
        head,
        run.contract["extensions"]["x_native"]["checker"],
    )
    receipt = stream_candidate.attest(receipt, rebuilt, run.actor)
    native.require(time.monotonic() < deadline)
    return PhaseResult("attest_publication", {"stream_verification": run.store.put_asset(receipt)}, receipt)


def _stream_attest(
    run: Run, golden: Path, trusted_claim: str | None, trusted_head: Mapping[str, Any] | None
) -> PhaseResult:
    """Verify the exact private hourly commitment in a fresh verifier session."""
    from bettong import stream_candidate, stream_subject

    run._action = "check hourly commitment"
    native.require(trusted_claim is not None and trusted_head is not None, "candidate_mismatch")
    assert trusted_claim is not None and trusted_head is not None
    events = run.ledger.events()
    pins = run.state.digests
    saved = _load(run, "stream_candidate")
    native.require(
        trusted_claim == pins["claim"]
        and type(saved["head"]["seq"]) is int
        and 0 < saved["head"]["seq"] < len(events)
        and trusted_head == {"seq": saved["head"]["seq"] + 1, "hash": events[saved["head"]["seq"]]["hash"]},
        "candidate_mismatch",
    )
    event = stream_subject.validate(
        events, pins, run.contract, saved, trusted_claim, trusted_head, run.actor.session_id
    )
    run._action = "verify hourly evidence"
    verification = stream_audit.Verification(events, event, partial(_charge_solver, run))
    native.require(
        run._judged_on == run.state.ledger_head == run.ledger.head()
        and _current(run) is None
        and "evidence_csv" in saved["claim"]
        and run.adapters.formatter is None
        and run.store.get_pointer("latest") is None
        and run.store.get_pointer("candidate") is None
        and not _restrictions(run)
        and file_sha256(golden) == run.contract["regression"]["golden_sha256"],
        "candidate_mismatch",
    )
    _hash_sources(run)
    _check_sources_on_disk(run.folder, run.contract)
    facts, program = _read_example_twice(run)
    native.require(digest_of(facts) == pins["example"] and program == pins["second_reader_program"])
    reread = _stream_phase(run, "compare_readers")
    native.require(reread.outputs == {"stream_agreements": pins["stream_agreements"]}, "readers_disagree")
    entries, records = _stream_selected(run, for_candidate=True, verification=verification)
    reviews = findings.judge_first_hourly(
        run.store, events, run.contract, records, entries, actor=run.actor.session_id
    )
    rebuilt = stream_candidate.build(
        run.store, run.contract, pins, reviews, saved["head"], time.monotonic() + _time_left(run)
    )
    native.require(
        canonical_json_bytes(saved) == canonical_json_bytes(rebuilt)
        and digest_of(rebuilt) == pins["stream_candidate"]
        and not _restrictions(run)
        and events == run.ledger.events(),
        "stream_mismatch",
    )
    _hash_sources(run)
    _check_sources_on_disk(run.folder, run.contract)
    run.store.check_asset(pins["stream_candidate"])
    receipt = stream_candidate.verification_receipt(
        rebuilt,
        event,
        verification.sample,
        reread.data,
        run.actor.session_id,
        run._judged_on,
        run.contract["extensions"]["x_native"]["checker"],
    )
    receipt = stream_candidate.attest(receipt, rebuilt, run.actor)
    return PhaseResult("attest_publication", {"stream_verification": run.store.put_asset(receipt)}, receipt)


@_phase
def attest_publication(
    run: Run,
    *,
    golden_path: Path,
    trusted_claim: str | None = None,
    trusted_head: Mapping[str, Any] | None = None,
    private_hourly: stream_followup.Request | None = None,
) -> PhaseResult:
    """Run every check again in the verifier's session, then sign the candidate's claim digest.

    Computed again, with this session's adapters: the audit from the evidence and the pairs the reader expects
    now, the replay of every decisive record, the golden regression, the negative controls, and the manifest with
    its text, files, sources and predecessor. The second reader runs again over the raw files, and its rows, pairs
    and lab verdicts are compared with the packs in the store; what the audit says of it must still hold. The
    operator's qualification is not used. Every raw file is hashed again. Stores the assets
    "verification" (as qualify_investigation's), "attestation", whose ledger_ref is the hash of the candidate's
    event, and "attested", the manifest with that status and attestation. Not computed again: the observations and
    the checker's results, which rest on the operator. The documents, the example and its files must still have
    their hashes, and unless the contract is exploratory the ledger must hold the record of the example
    (document_changed, citation_not_found, example_changed, example_missing); its cases are not run again.

    Raises PolicyDeniedError: same_session (this session acted in another role, ran another phase, or is the
    one that the audit says made the evidence) and exploratory_not_promotable. Raises BlockedError (not_qualified, with the asset kept,
    second_reader_missing when this machine lacks the program, and formatter_missing when the manifest has text
    or a figure), ValidationError (candidate_mismatch, readers_disagree with the asset "reread" kept,
    verdicts_disagree, audit_mismatch when the program now leaves other pairs undecided), and the errors of
    compare_readers, qualify_investigation, validate_manifest and every phase.
    """
    if stream_plan.active(run.contract):
        if private_hourly is not None:
            return _attest_correction(run, golden_path, trusted_claim, trusted_head, private_hourly)
        return _stream_attest(run, golden_path, trusted_claim, trusted_head)
    native.require(trusted_claim is None and trusted_head is None, "native_unsupported")
    if run.actor.session_id in _operating_sessions(run) | {_maker_session(run)}:
        raise PolicyDeniedError(
            "this session also took part in another role, or ran another phase",
            code="same_session",
            next_action="Have a verifier run attest_publication in a fresh session, one that does nothing else "
            "in this investigation.",
        )
    manifest = _load(run, "manifest")
    if manifest["status"] == "preliminary":
        raise PolicyDeniedError(
            "a preliminary manifest cannot be attested",
            code="exploratory_not_promotable",
            next_action="Freeze the contract and run the investigation under it.",
        )
    _hash_sources(run)
    _require_second_reader(run)  # before the long part
    _check_second_identity(run)
    _check_sources_on_disk(run.folder, run.contract)
    if _has_example(run.contract):
        example = _read_example(run.folder, run.contract)
        _check_example_rule(run.contract, example)
        facts = _with_history(run, _example_facts(run.contract, example), example)
        if facts != _load(run, "audit")["example"]:
            raise ValidationError(
                "the audit gives different facts about the worked example",
                code="audit_mismatch",
                next_action="Run the readers and rebuild the audit from the checked files.",
            )
    _evaluate(run, "verification", golden_path)
    _compare_again(run)
    _check_manifest(run, manifest)
    _fresh(run, manifest)
    attestation = build_attestation(
        subject_digest=manifest["claim_digest"],
        actor=run.actor,
        statements=STATEMENTS,
        finding_counts=manifest["reviews"]["counts"],
        ledger_ref=next(_proofs(run, "build_publication_candidate"))["hash"],
    )
    if native.active(run.contract):
        attestation["native"] = _native_attest(run)
        validate_instance("attestation", attestation)
    attested = {**manifest, "status": "attested", "attestation": digest_of(attestation)}
    validate_manifest(attested, contract=run.contract)
    outputs = {
        **run._kept,
        "attestation": run.store.put_asset(attestation),
        "attested": run.store.put_asset(attested),
    }
    return PhaseResult("attest_publication", outputs, {"attestation": attestation})


def _require_second_reader(run: Run) -> None:
    """Refuse (second_reader_missing) to attest where the second reader's files are not beside the contract."""
    paths = [entry["path"] for entry in run.contract["second_reader"]["files"]]
    if absent := [path for path in paths if not os.path.lexists(run.folder / path)]:
        raise BlockedError(
            f"the second reader is not here: {', '.join(absent)}",
            code="second_reader_missing",
            next_action="Put these files beside the contract file, at these paths, and install the program that "
            "second_reader.command starts, then attest again.",
        )


def _compare_again(run: Run) -> None:
    """Run the second reader in this session, and compare its rows, pairs and verdicts with the packs."""
    second, _ = _read_again(
        run, "reread", run.state.digests.get("second_reader_program"), verdicts=_needs_verdicts(run)
    )
    audit = _load(run, "audit")
    if _second_reader(run, audit, second) != audit["second_reader"]:
        raise ValidationError(
            "the second reader no longer writes what the audit says of it",
            code="audit_mismatch",
            next_action="Make the second reader write the same on every run, then run every phase from "
            "compare_readers.",
        )


def _maker_session(run: Run) -> str:
    """Return the session that the audit says made the evidence. It may not attest, whatever the ledger says."""
    session: str = _load(run, "audit")["made_by"]["actor"]["session_id"]
    return session


def _operating_sessions(run: Run, attested_at: float = math.inf) -> set[str]:
    """Return the sessions that may not attest: every one that acted in another role, at any time, and every
    verifier's that ran a phase other than attestation before the event number attested_at.
    """
    return {
        event["actor"]["session_id"]
        for event in _events_of(run.ledger, run.contract["investigation"])
        if event["actor"]["role"] != "verifier"
        or (event["phase"] in PHASES.keys() - {"attest_publication"} and event["seq"] < attested_at)
    }


def _check_manifest(run: Run, manifest: Mapping[str, Any]) -> None:
    """Derive a candidate again from the evidence, the sources, the stored files and its predecessor."""
    audit = _load(run, "audit")
    fields = {name: manifest[name] for name in FIELDS}
    fields["result"] = lab_result(fields["result"], audit)
    text = any(value is not None for value in fields.values())
    if run.adapters.formatter is None and (text or len(manifest["files"]) > 1):  # evidence.csv needs none
        raise BlockedError(
            "the manifest has text or a figure, but no formatter is supplied to derive them again",
            code="formatter_missing",
            next_action="Supply Adapters.formatter, the one the candidate was built with, then run again.",
        )
    validate_manifest(
        manifest,
        contract=run.contract,
        evidence=_evidence(run, _index(run)),
        audit=audit,
        formatter=run.adapters.formatter,
        read_file=lambda name: run.store.get_asset_bytes(manifest["files"][name]),
    )
    again = _manifest(run, "candidate", fields, manifest["files"], manifest["reviews"])
    if manifest != again or manifest["claim_digest"] != run.state.digests["claim"]:
        raise ValidationError(
            "the candidate differs from a rebuild in its status, sources, predecessor or claim digest",
            code="candidate_mismatch",
            next_action="Run build_publication_candidate again, then have it attested.",
        )


@_phase
def promote_publication(
    run: Run,
    *,
    publication_dir: Path,
    allow_private: bool = False,
    private_hourly: stream_edition.Request | stream_replacement.Request | None = None,
) -> PhaseResult:
    """Record the attested candidate as the current edition and write it to publication_dir.

    Private hourly delivery needs allow_private, a trusted private_hourly request and a NEW absolute
    child of an existing private directory outside the store. Delivery includes edition.json and, unless
    the frozen synthetic contract commits to on-demand CSV delivery, evidence.csv.
    After a ledger commit interruption, reopen with the trusted promotion event. Use
    stream_edition.resume_delivery for originals and stream_replacement.resume_delivery for corrections. The private stream_latest pointer does not activate public distribution.

    For the small-frame format publication_dir must already exist.

    The edition is <slug>-<claim16>.json, the attested manifest with status promoted, and its files
    <slug>-<claim16>-<name>; claim16 starts its claim digest. An edition it supersedes also gets
    <slug>-<old16>-retired.json, and its own files are not touched.

    The ledger event comes first and makes the edition current. It is added only if no other event was added
    since the gates were judged. Then come the files, the manifest, the retirement, the store's latest pointer
    and the state. When that was cut short, running this again writes what is missing of the recorded edition,
    whatever ran since; so does the promotion of an edition that supersedes it. The ledger is enough for that:
    if the state is no longer that of an attestation, it keeps its phase and digests. An edition that is complete
    is not written to another directory.

    Gates: the attestation must be the one its verifier's ledger event recorded, be about this claim, name the
    candidate's event and come from a session of its own, with no doubtful event after it; can_promote must
    pass with the regression results that the verifier computed, so every claim must be covered; the audit and
    the manifest are built again; the edition must supersede the current one, if any; and a file already there must hold the same bytes.

    Raises BlockedError: not_promotable (naming every failed gate), attestation_outdated (since the attestation,
    a phase ran again, or a check or replay failed), formatter_missing. Raises ValidationError
    (attestation_not_recorded), PolicyDeniedError (same_session), and PreconditionError: ledger_moved
    (retryable), correction_not_opened, edition_elsewhere, edition_missing and superseded_edition_missing (not in
    publication_dir), publication_conflict, write_failed. Raises the errors of verify_attestation,
    attest_publication's checks and every phase.
    """
    if stream_plan.active(run.contract):
        run._action = "check private hourly delivery"
        if not allow_private or private_hourly is None:
            raise PreconditionError(
                "Private hourly delivery requires the trusted verifier event and joint reservation.",
                code="stream_delivery_preflight",
                next_action="Provide the independent trust anchor, deadline and reservation.",
            )
        if isinstance(private_hourly, stream_replacement.Request):
            native.require(stream_plan.delta_mode(run.contract), "native_unsupported")
            return stream_replacement.stage(run, publication_dir, private_hourly)
        return stream_edition.stage(run, publication_dir, private_hourly)
    native.require(private_hourly is None, "native_unsupported")
    run._judged_on = run.ledger.head()  # read before anything is judged
    if _has_example(run.contract):
        # Recovery may have only the edition and the ledger, with no phase assets in the state.
        _with_history(run, {})
    current = _current(run)
    run._aside = next(_proofs(run, "attest_publication"), None) is None
    if current and (run._aside or current["outputs"]["claim"] == run.state.digests["claim"]):
        edition = _edition(run, current)
        _fresh(run, edition, event=current)
    else:
        # An unfinished predecessor can coexist with a newly attested correction.
        _check_second_identity(run)
        edition = _judged_edition(run)
    if edition["restricted"]:
        if not allow_private:
            raise _private()
        privacy.private_directory(publication_dir)
    if not (publication_dir.is_dir() and os.access(publication_dir, os.W_OK)):
        raise PreconditionError(
            f"not a directory that can be written: {publication_dir}",
            code="write_failed",
            next_action="Create the publication directory, or correct its path or permissions.",
        )
    digest, targets = digest_of(edition), _targets(run, edition, publication_dir)
    for path, data in targets.items():
        _check_target(path, data)

    def publish() -> None:
        for path, data in targets.items():
            if not os.path.lexists(path):
                write_atomic(path, data)
            _check_target(path, data)
        run.store.set_pointer("latest", digest, partial(validate_manifest, contract=run.contract))

    run._then = publish
    outputs = {"edition": digest, "claim": edition["claim_digest"]}
    summary = {"manifest": edition, "files": [path.name for path in targets]}
    return PhaseResult("promote_publication", outputs, summary)


def _judged_edition(run: Run) -> dict[str, Any]:
    """Pass the attested candidate through every gate, and return its edition, which is stored too."""
    manifest, attestation = _load(run, "manifest"), _load(run, "attestation")
    _require_succession(run)
    event = next(_proofs(run, "attest_publication"))
    candidates = [candidate["hash"] for candidate in _proofs(run, "build_publication_candidate")]
    if native.active(run.contract):
        native.validate_attestation(
            run.contract, _load(run, "native_columns"), _load(run, "native_results"), attestation
        )
    attested = {**manifest, "status": "attested", "attestation": digest_of(attestation)}
    if (
        event["actor"] != attestation["actor"]
        or attestation["ledger_ref"] not in candidates
        or run.state.digests.get("attested") != digest_of(attested)
    ):
        raise ValidationError(
            "the attestation does not match the ledger events of its verifier and of the candidate",
            code="attestation_not_recorded",
            next_action="Have a verifier run attest_publication again, in a fresh session.",
        )
    verify_attestation(
        attestation,
        subject_digest=manifest["claim_digest"],
        operator_session_ids=_operating_sessions(run, event["seq"]) | {_maker_session(run)},
    )
    if run.actor.role != "verifier" and run.actor.session_id == attestation["actor"]["session_id"]:
        raise PolicyDeniedError(
            "this session attested, and takes part in another role by promoting",
            code="same_session",
            next_action="Have a verifier run attest_publication again in a fresh session, one that does nothing "
            "else. This session took part in another role, so its attestation no longer counts.",
        )
    _fresh(run, manifest)
    if attestation["finding_counts"] != manifest["reviews"]["counts"]:
        raise ValidationError(
            "attestation review counts differ",
            code="attestation_not_recorded",
            next_action="Rebuild the candidate and attest it again.",
        )
    _require_no_doubt(run, event["seq"])
    audit, verification = _checked_audit(run), _load(run, "verification")
    packs = _evidence(run, audit)
    failures = can_promote(
        run.contract, audit, verification, attestation, run.policy, evidence=packs
    ).failures
    _stop_on(failures, "not_promotable", "Fix the failed gates, then qualify and attest again.")
    _check_manifest(run, manifest)
    edition = {**attested, "status": "promoted"}
    validate_manifest(edition, contract=run.contract)
    run.store.put_asset(edition)
    return edition


def _require_no_doubt(run: Run, attested_at: int) -> None:
    """Refuse when an event after the attestation shows that a phase ran again, or that a check failed.

    Under another contract, only a replay that contradicts its record counts.
    """
    for event in _events_of(run.ledger, run.contract["investigation"]):
        phase, code = event["phase"], event["error"] and event["error"]["code"]
        if event["seq"] <= attested_at:
            continue
        if phase in ("replay_evidence_record", "replay_evidence_records"):
            doubtful = code == "verdict_mismatch"
        elif event["inputs"].get("contract") != run.state.contract_content_sha256:
            doubtful = False
        elif phase == "attest_publication":
            doubtful = code is not None and code not in NOT_JUDGED
        else:
            doubtful = phase in PHASES and phase != "promote_publication" and code not in NOT_JUDGED
        if doubtful:
            raise BlockedError(
                f"event {event['seq']} came after the attestation: {phase}, {code or 'ok'}",
                code="attestation_outdated",
                next_action="Look into that event, then have a verifier run attest_publication again, in a fresh "
                "session.",
            )


def _targets(run: Run, edition: Mapping[str, Any], folder: Path) -> dict[Path, bytes]:
    """Return what folder must hold once an edition is out, in the order of writing.

    The latest pointer moves when everything of an edition is written. So an edition that it names must be in
    folder already, and so must the superseded one, unless the pointer never reached it: then it was cut short,
    and is completed here.
    """

    def path(claim: str, ending: str) -> Path:
        return folder / f"{edition['investigation']}-{claim[:16]}{ending}"

    digest, latest = digest_of(edition), run.store.get_pointer("latest")
    claim, old_claim = edition["claim_digest"], edition["supersedes"]
    if latest == digest:
        _require_out(path(claim, ".json"), digest, "edition_missing")
    targets = {
        path(claim, f"-{name}"): run.store.get_asset_bytes(sha256)
        for name, sha256 in sorted(edition["files"].items())
    }
    targets[path(claim, ".json")] = canonical_json_bytes(edition)
    if old_claim is None:
        return targets
    event = next(event for event in _promotions(run) if event["outputs"]["claim"] == old_claim)
    old = _edition(run, event)
    if old["restricted"] and not edition["restricted"]:
        raise _private()
    old_digest, old_path = digest_of(old), path(old_claim, ".json")
    if latest in (digest, old_digest):
        if latest == old_digest and edition["restricted"] and not old["restricted"]:
            # The old public destination can never hold this correction. Retire its exact stored
            # edition in the private destination and leave the public directory untouched.
            for name, sha256 in sorted(old["files"].items()):
                targets[path(old_claim, f"-{name}")] = run.store.get_asset_bytes(sha256)
        else:
            _require_out(old_path, old_digest, "superseded_edition_missing")
        targets[old_path] = canonical_json_bytes(old)
    else:
        # This also publishes a cut-short predecessor. Rejudge its own rules and evidence,
        # including new challenges. Findings about only the successor need not match its snapshot.
        pins = _signed_inputs(run, old)
        earlier = run.store.get_asset(pins["audit"])
        marker = next((e for e in run.ledger.events() if e["hash"] == pins.get("results_started")), None)
        if marker is None or marker["inputs"].get("contract") != old["contract_content_sha256"]:
            raise BlockedError(
                "the earlier edition has no result marker",
                code="earlier_results_missing",
                next_action="Restore the original ledger and store.",
            )
        contract = run.store.get_asset(marker["outputs"]["started"])["contract"]
        _reviews(replace(run, contract=contract), earlier, pins)
        targets = _targets(run, old, folder) | targets
    retired = {**old, "status": "retired"}
    validate_manifest(retired)
    targets[path(old_claim, "-retired.json")] = canonical_json_bytes(retired)
    return targets


def _require_out(path: Path, digest: str, code: str) -> None:
    if not os.path.lexists(path):
        raise PreconditionError(
            f"an edition that was published is not in the publication directory: {path.name}",
            code=code,
            next_action="Pass the directory that holds it, or restore it there from the data root, where it is "
            f"assets/{digest}.json.",
        )


def _check_target(path: Path, data: bytes) -> None:
    if os.path.lexists(path) and (path.is_symlink() or file_sha256(path) != sha256_hex(data)):
        raise PreconditionError(
            f"a published file holds other bytes: {path}",
            code="publication_conflict",
            next_action="Run promote_publication again, which notices an edition that another session promoted in "
            "the meantime. Only if this comes back, find out what wrote the file and move it out of the directory. "
            "Published files are never overwritten.",
        )


@_phase
def replay_evidence_record(run: Run, digest: str) -> PhaseResult:
    """Replay one evidence record, at any time and in any role, and leave the state's phase and digests alone.

    digest is the record's own digest. It is looked for in the packs of every evidence index that an ok
    check_population event of this investigation names, newest first, so records of earlier editions are found too.
    data holds status, verdict and detail as in ReplayResult; an inconclusive replay is not an error, and the
    action of the event names the status. The event's output "replayed" is the digest, also when the replay
    fails. When the re-decider decided the record, or the contract's engine is lean, it must derive the
    verdict again too; a declared record is checked against its rows alone.
    Raises ValidationError (invalid_digest), PreconditionError (object_missing: no pack holds the record), BlockedError
    (second_method_missing), and the errors of Store.get_pack_bytes, replay_evidence, the solver, the re-decider,
    the replay adapter and every phase.
    """
    record = _find_record(run, digest)
    check_evidence(record)
    run._aside, run._kept = True, {"replayed": digest}
    under = _replayer(run)
    # One of an earlier contract version is decided again as before: its rows were held against that version.
    claim_id = record["subject"]["grain"]["claim_id"]
    if (
        made_under(record) == under.made_under and claim_id not in under.linear
    ):  # a declared one does it itself
        check_lab(record, under.rules)
    result = _replay(run, record, under)
    run._action = f"replay {result.status}"
    data = {"status": result.status, "verdict": result.verdict.value, "detail": result.detail}
    return PhaseResult("replay_evidence_record", {"replayed": digest}, data)


@_phase
def replay_evidence_records(run: Run) -> PhaseResult:
    """Replay every record of the state's evidence, once each and in the order of the packs, as
    replay_evidence_record does, with one event for all of them. The state's phase and digests stay.

    data holds the counts verified, inconclusive and failed; unverified, the first 20 records not verified, as
    claim_id, unit_ref, digest, recorded, status, verdict and detail; and blocking, the first record with a
    recorded SAT or UNSAT that was not verified, or None; and stopped, None or the code of what cut the batch
    short, as the event of a phase would name it. A record whose replay raises is "failed", with the error code as
    its detail, and the next one is replayed; then, unless something cut the batch short, the first such error is
    raised. A verdict_mismatch ends the batch at once, and is the error raised. The event's outputs "replayed" and "replay" are the evidence and data,
    also on a failure; "replay" is absent when data could not be stored.
    Raises PreconditionError (evidence_missing), the errors of replay_evidence_record on a record and of the
    state's packs, and every phase.
    """
    if "evidence" not in run.state.digests:
        raise PreconditionError(
            "this investigation's state has no evidence to replay",
            code="evidence_missing",
            next_action="Run check_population first.",
        )
    run._aside = True
    if native.active(run.contract):
        event = next(_proofs(run, "check_population"), None)
        if event is None:
            raise _packs_disagree("no current native evidence")
        _replay_native_attempt(run, event)
    report: dict[str, Any] = {
        "verified": 0,
        "inconclusive": 0,
        "failed": 0,
        "unverified": [],
        "blocking": None,
        "stopped": None,
    }
    failure: BettongError | None = None  # of the first record whose replay raised
    contradiction: BettongError | None = None
    try:
        for claim_id, unit, digest, recorded, _, replay in _replayed(run, _replayer(run)):
            status: str
            try:
                result = replay()
                status, verdict, detail = result.status, result.verdict.value, result.detail
            except BettongError as error:
                if error.code in NOT_JUDGED:  # about the run, not this record: budget_exceeded
                    raise
                status, verdict, detail = "failed", recorded, error.code
                failure = failure or error
                if error.code == "verdict_mismatch":
                    contradiction = error
            report[status] += 1
            if status == "verified":
                continue
            item = {
                "claim_id": claim_id,
                "unit_ref": unit,
                "digest": digest,
                "recorded": recorded,
                "status": status,
                "verdict": verdict,
                "detail": detail,
            }
            if len(report["unverified"]) < _UNVERIFIED:
                report["unverified"].append(item)
            if report["blocking"] is None and Verdict(recorded) in DECISIVE:
                report["blocking"] = item
            if contradiction is not None:  # now: an event written later could be lost with the process
                raise contradiction
    except BaseException as error:
        stop = "internal" if isinstance(error, Exception) else "interrupted"  # as _guarded names them
        report["stopped"] = error.code if isinstance(error, BettongError) else stop
        raise
    finally:
        try:
            run._kept = {"replayed": run.state.digests["evidence"]}
            run._kept["replay"] = run.store.put_asset(report)
        finally:
            # Whatever else fails: a contradiction that was found must reach the ledger (_require_no_doubt).
            if contradiction is not None:
                raise contradiction from None
    if failure is not None:
        raise failure
    run._action = f"replay {'verified' if report['verified'] and not report['blocking'] else 'inconclusive'}"
    return PhaseResult("replay_evidence_records", dict(run._kept), report)


def _find_record(run: Run, digest: str) -> dict[str, Any]:
    """Return the record with this digest from the newest evidence that has it. Each pack is hashed once."""
    if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
        raise ValidationError(
            "digest is not a lowercase hex SHA-256",
            code="invalid_digest",
            next_action="Pass the digest that the evidence record holds.",
        )
    needle, searched = digest.encode(), set()
    damage: BettongError | None = None  # the first pack or index that could not be read
    for event in reversed(_events_of(run.ledger, run.contract["investigation"])):
        if (event["phase"], event["status"]) != ("check_population", "ok"):
            continue
        try:
            packs = _index(run, event["outputs"]["evidence"])["packs"]
        except BettongError as error:
            damage = damage or error
            continue
        for pack in packs:
            if pack["sha256"] in searched:
                continue
            searched.add(pack["sha256"])
            _time_left(run)
            try:
                data = run.store.get_pack_bytes(pack["sha256"])
            except BettongError as error:
                damage = damage or error
                continue
            at = data.find(needle)
            while at >= 0:  # the digest may also be a value inside another record
                end = data.find(b"\n", at)
                record: dict[str, Any] = loads_strict(data[data.rfind(b"\n", 0, at) + 1 : end])
                if record.get("digest") == digest:
                    if native.active(run.contract):
                        _replay_native_attempt(run, event)
                    return record
                at = data.find(needle, end)
    if damage is not None:  # the record may be in what could not be read
        raise damage
    raise PreconditionError(
        "no evidence of this investigation holds a record with this digest",
        code="object_missing",
        next_action="Correct the digest, or work in the data root that made the record.",
    )


@_phase
def open_correction(
    run: Run, *, reason: str, private_hourly: stream_correction.Request | None = None
) -> PhaseResult:
    """Start a new edition that supersedes the promoted one, under this contract or a newer version of it.

    Private hourly opening requires a trusted predecessor and a higher frozen version. It keeps
    its history and checkpoint alongside supersedes. No downstream hourly phase is enabled by this.
    For other contracts the state holds only "supersedes", the asset of the edition to replace, and what was spent.
    Run every phase from register_sources again. The edition stays as it is until promote_publication retires
    it, which also writes what is missing of it when its own promotion was cut short. reason goes to the ledger for a
    public correction, so it must hold no data. Private corrections omit the reason.

    Raises ValidationError: reason_missing, and attestation_not_recorded when nothing in the ledger attests that
    edition. Raises PreconditionError: no_promoted_edition, edition_elsewhere, and
    contract_version_older when the edition was made under a newer version, and the errors of Store.get_asset,
    validate_manifest and every phase.
    """
    if not isinstance(reason, str) or not reason.strip():
        raise ValidationError(
            "a correction needs a reason",
            code="reason_missing",
            next_action="Say in one sentence what is wrong with the promoted edition.",
        )
    if stream_plan.active(run.contract):
        native.require(isinstance(private_hourly, stream_correction.Request), "native_unsupported")
        assert private_hourly is not None
        return stream_correction.stage(run, private_hourly)
    native.require(private_hourly is None, "native_unsupported")
    current = _current(run)
    if current is None:
        raise PreconditionError(
            "the ledger holds no promoted edition to correct",
            code="no_promoted_edition",
            next_action="Promote an edition first. An unpublished result is corrected by running phases again.",
        )
    edition = _edition(run, current)
    version = _version_of(run, current["inputs"]["contract"])
    if version > run.contract["version"]:
        raise PreconditionError(
            f"the promoted edition was made under version {version} of the contract, which is newer than this one",
            code="contract_version_older",
            next_action=f"Open the correction under version {version}, or under a newer one.",
        )
    private = edition["restricted"] or _sensitive_phase(run, "open_correction")
    run._action = "correct restricted edition" if private else f"correct: {reason}"
    outputs = {"supersedes": current["outputs"]["edition"]}
    return PhaseResult("open_correction", outputs, {"claim_digest": edition["claim_digest"]})


def _version_of(run: Run, contract_sha256: str) -> int:
    """Return the contract version that the ledger froze with this content hash."""
    return next(
        int(event["action"].rpartition(" ")[2])  # as _freeze_action wrote it
        for event in _events_of(run.ledger, run.contract["investigation"])
        if (event["phase"], event["status"]) == ("freeze_contract", "ok")
        and event["outputs"].get("contract") == contract_sha256
    )


def _private() -> PolicyDeniedError:
    return PolicyDeniedError(
        "this edition requires a private destination",
        code="restricted_source",
        next_action="Rebuild stale audits. Declare invented fixtures and use an explicit private export.",
    )


def _sensitive_phase(run: Run, phase: str) -> bool:
    """Suppress free text from adapters and correction authors before it can enter the ledger."""
    if phase in {"review_sheets", "review_contradictions", "record_finding"}:
        return True
    try:
        pins: Mapping[str, str] = run.state.digests
        if "registry" in pins and any(
            source.get("restricted") for source in _load(run, "registry")["sources"]
        ):
            return True
        if phase == "open_correction" and (current := _current(run)):
            pins = _signed_inputs(run, _edition(run, current))
        sources = run.store.get_asset(pins["sources"]) if "sources" in pins else []
        return bool(_restrictions(run, sources))
    except (BettongError, KeyError, TypeError, ValueError, OSError):
        return True


def _private_reader(run: Run) -> bool:
    """Withhold subprocess output on incomplete history. Its proper gate reports the missing asset."""
    try:
        return bool(_restrictions(run))
    except BettongError:
        return True


def _restrictions(run: Run, sources: Sequence[Mapping[str, Any]] | None = None) -> list[dict[str, Any]]:
    events = _events_of(run.ledger, run.contract["investigation"])
    # Do not let an unavailable reviewer document degrade to an unrestricted audit.
    findings.rulings(run.store, events)
    active = privacy.restrictions(
        run.store, events, run.contract, _load(run, "sources") if sources is None else sources
    )
    if active and not run.contract.get("invented_fixtures"):
        raise _private()
    return active


def _review_records(run: Run, audit: Mapping[str, Any]) -> Iterator[dict[str, Any]]:
    for pack in audit["packs"]:
        yield from run.store.get_pack(pack["sha256"])


def _review_list(run: Run, inputs: Mapping[str, str]) -> list[dict[str, Any]]:
    try:
        record: list[dict[str, Any]] = run.store.get_asset(inputs["review"])
        return record
    except (KeyError, BettongError):
        raise BlockedError(
            "the signed list of reviews is missing",
            code="findings_missing",
            next_action="Restore the qualification assets.",
        ) from None


def _reviews(run: Run, audit: Mapping[str, Any], inputs: Mapping[str, str] | None = None) -> dict[str, Any]:
    pins = run.state.digests if inputs is None else inputs
    events = _events_of(run.ledger, run.contract["investigation"])
    if run.contract.get("replaces"):
        from bettong.corrections import validate_replacements

        validate_replacements(run.store, events, run.contract)
    if _restrictions(run, run.store.get_asset(pins["sources"])) != audit["restrictions"]:
        raise _private()
    entries = None if run.contract["mode"] == "exploratory" else _review_list(run, pins)
    return findings.judge(
        run.store,
        events,
        run.contract,
        _review_records(run, audit),
        entries,
        restricted=audit["restricted"],
        actor=run.actor.session_id,
    )


def _signed_inputs(run: Run, manifest: Mapping[str, Any]) -> Mapping[str, str]:
    for event in reversed(_events_of(run.ledger, run.contract["investigation"])):
        if (
            event["phase"] == "attest_publication"
            and event["status"] == "ok"
            and (
                event["outputs"].get("attestation") == manifest["attestation"]
                and event["inputs"]["contract"] == manifest["contract_content_sha256"]
                and event["inputs"].get("claim") == manifest["claim_digest"]
            )
        ):
            return cast(Mapping[str, str], event["inputs"])
    raise ValidationError(
        "the edition has no matching attestation",
        code="attestation_not_recorded",
        next_action="Restore the matching ledger and data root.",
    )


def _fresh(run: Run, manifest: Mapping[str, Any], *, event: Mapping[str, Any] | None = None) -> None:
    pins = run.state.digests if event is None else _signed_inputs(run, manifest)
    audit = run.store.get_asset(pins["audit"])
    if _reviews(run, audit, pins) != manifest["reviews"]:
        raise ValidationError(
            "the findings have changed since this candidate was made",
            code="candidate_mismatch",
            next_action="Rebuild the candidate and have it attested again.",
        )


def _selected(run: Run, request: stream_followup.Request | None = None) -> list[dict[str, Any]]:
    if stream_plan.active(run.contract):
        return _stream_selected(run, request=request)[0]
    if not next(_proofs(run, "qualify_investigation"), None):
        raise PreconditionError(
            "contradiction review requires qualification",
            code="phase_out_of_order",
            next_action="Qualify the investigation.",
        )
    entries = _review_list(run, run.state.digests)
    if entries != review.select_entries(run.contract, _review_records(run, _load(run, "audit"))):
        raise BlockedError(
            "the requested entries differ from a rebuild",
            code="findings_missing",
            next_action="Restore the original review assets.",
        )
    return entries


def _submit(
    run: Run, path: Path, *, rule: bool, request: stream_followup.Request | None = None
) -> PhaseResult:
    events = _events_of(run.ledger, run.contract["investigation"])
    submitted = findings.submitted(
        run.store,
        events,
        run.contract,
        run.folder,
        path,
        run.actor.session_id,
        None if rule else _selected(run, request),
    )
    run._aside = rule or "manifest" in run.state.digests
    return PhaseResult(
        "record_finding" if rule else "review_contradictions",
        {"findings": run.store.put_asset(submitted)},
        {"recorded": len(submitted)},
    )


@_phase
def review_contradictions(
    run: Run, findings_path: Path, *, private_hourly: stream_followup.Request | None = None
) -> PhaseResult:
    """Record one falsifier session's JSON list of findings for a qualified run.

    Partial lists count only for their entries. Raises finding_invalid, citation_not_found, same_session,
    findings_missing and the errors of every phase. Stores the complete findings privately and logs their digest.
    """
    return _submit(run, findings_path, rule=False, request=private_hourly)


@_phase
def record_finding(run: Run, finding_path: Path) -> PhaseResult:
    """Record a JSON finding about a rule after results, including exploratory work, without advancing the run.

    Raises finding_invalid, citation_not_found, same_session, findings_missing and the errors of every phase.
    The finding and any new documents are stored privately. The ledger holds the finding file's digest.
    """
    return _submit(run, finding_path, rule=True)


@_phase
def review_sheets(
    run: Run, directory: Path, *, private_hourly: stream_followup.Request | None = None
) -> PhaseResult:
    """Write private JSON review sheets for a qualified run outside Git, in a new or empty directory.

    The session must be an independent falsifier. Raises same_session, restricted_source, phase_out_of_order,
    findings_missing, write_failed and the errors of every phase. The ledger records no rows or quotations.
    """
    run._aside = True
    events = _events_of(run.ledger, run.contract["investigation"])
    findings.independent(events, run.actor.session_id)
    selected_rows = None
    if stream_plan.active(run.contract):
        entries, selected_rows = _stream_selected(run, request=private_hourly)
    else:
        entries = _selected(run)
    prior = findings.rulings(run.store, events)
    by_key: defaultdict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for entry in entries:
        by_key[entry["claim"], entry["unit"]].append(entry)

    def empty_destination() -> None:
        try:
            directory.mkdir(mode=0o700, exist_ok=True)
            privacy.private_directory(directory)
            if any(directory.iterdir()):
                raise _private()
        except OSError:
            raise _private() from None

    def populate(target: Path) -> None:
        allocated = 0

        def one(entry: Mapping[str, Any], record: Mapping[str, Any] | None) -> None:
            nonlocal allocated
            out = review.sheet(run.contract, entry, record)
            out["prior"] = [
                {
                    "digest": key,
                    "finding": r.item["finding"],
                    "because": r.item["because"],
                    "cites": r.item.get("cites", []),
                }
                for key, r in prior.items()
                if r.item["target"]["entry"] == entry["entry"]
            ]
            data = canonical_json_bytes(out)
            if selected_rows is not None:
                allocated += len(data) + 4096
                run.store._reserve(allocated + 65536)
            write_atomic(target / (entry["entry"] + ".json"), data)

        for item in entries:
            if item["unit"] is None:
                one(item, None)
        records = selected_rows if selected_rows is not None else _review_records(run, _load(run, "audit"))
        for record in records:
            subject = record["subject"]
            for entry in by_key.get((subject["grain"]["claim_id"], subject["ref"]), ()):
                one(entry, record)

    def write() -> None:
        empty_destination()
        if selected_rows is None:
            populate(directory)
            return
        # A failed export must not expose a partial set as the review directory.
        try:
            with tempfile.TemporaryDirectory(dir=directory.parent) as temp:
                target = Path(temp) / "sheets"
                target.mkdir(mode=0o700)
                privacy.private_directory(target)
                populate(target)
                native.require(
                    {item.name for item in target.iterdir()}
                    == {entry["entry"] + ".json" for entry in entries},
                    "findings_missing",
                )
                native.require(run._judged_on is not None, "findings_missing")
                assert run._judged_on is not None
                _time_left(run)
                _require_contract_identity(run)
                with run.ledger.unchanged(run._judged_on):
                    empty_destination()
                    os.replace(target, directory)
                    sync_directory(directory.parent)
        except OSError:
            raise PreconditionError(
                "Cannot commit review sheets.",
                code="write_failed",
                next_action="Check the private destination and retry.",
            ) from None

    if selected_rows is None:
        run._then = write
    else:
        # Finish and sync before recording success. A crash after the rename
        # leaves a complete private copy, never a false successful ledger event.
        write()
    return PhaseResult("review_sheets", {"review": digest_of(entries)}, {"entries": len(entries)})


@_phase
def export_summary(run: Run, path: Path) -> PhaseResult:
    """Write only a cleared aggregate of a current, complete private edition to a new path.

    Raises disclosure_denied for missing policy, small cells or overlapping results, restricted_source for
    changed restrictions and the errors of promotion. Binds the exact output to its inputs in the ledger.
    """
    run._aside = True
    current = _current(run)
    if (
        current is None
        or current["inputs"]["contract"] != run.state.contract_content_sha256
        or run.store.get_pointer("latest") != current["outputs"]["edition"]
        or os.path.lexists(path)
    ):
        raise PolicyDeniedError(
            "only the current completed edition may be summarized at a new path",
            code="disclosure_denied",
            next_action="Check the edition and destination.",
        )
    edition = _edition(run, current)
    _fresh(run, edition, event=current)
    inputs = _signed_inputs(run, edition)
    audit = run.store.get_asset(inputs["audit"])
    summary = privacy.summary(audit, _events_of(run.ledger, run.contract["investigation"]))
    run._then = partial(write_atomic, path, canonical_json_bytes(summary))
    return PhaseResult(
        "export_summary",
        {"summary": digest_of(summary), "audit": inputs["audit"], "edition": current["outputs"]["edition"]},
        summary,
    )


def export_kit(
    run: Run, out_dir: Path, *, allow_private: bool = False, workers: int | None = None
) -> dict[str, str]:
    """Export the run's audited evidence and latest matching manifest to a new replay kit.

    Check the ledger before staging and hold its verified head during the write. A restricted edition needs
    allow_private and a private parent directory. Raises restricted_source, phase_out_of_order, ledger_moved,
    attestation_outdated and the review and replay-kit errors. Returns the file digests.
    """
    from bettong.replaykit import _build_replay_kit

    run.store.require_writer()
    native.require(not stream_plan.active(run.contract), "native_unsupported")
    head = run.ledger.head() or {}
    run.ledger.verify(run.state.ledger_head)
    pins = run.state.digests
    current = _current(run)
    if not next(_proofs(run, "build_audit_report"), None):
        raise PreconditionError(
            "no audit for this run", code="phase_out_of_order", next_action="Build the audit first."
        )
    audit = _load(run, "audit")
    if (audit["restricted"] and not allow_private) or _restrictions(run) != audit["restrictions"]:
        raise _private()
    manifest = attestation = None
    if "edition" in pins:
        if (
            not current
            or current["outputs"]["edition"] != pins["edition"]
            or run.store.get_pointer("latest") != pins["edition"]
        ):
            raise BlockedError(
                "the edition is incomplete or retired",
                code="attestation_outdated",
                next_action="Finish promotion and use the current edition.",
            )
        manifest = _edition(run, current)
        _fresh(run, manifest, event=current)
        attestation = _load(run, "attestation")
    elif "manifest" in pins:
        if not next(_proofs(run, "build_publication_candidate"), None):
            raise PreconditionError(
                "the candidate is unrecorded", code="phase_out_of_order", next_action="Rebuild the candidate."
            )
        manifest = _load(run, "attested" if "attested" in pins else "manifest")
        _fresh(run, manifest)
        if "attested" in pins:
            attestation = _load(run, "attestation")
    elif any(
        event["phase"] in ("review_contradictions", "record_finding") and event["status"] == "ok"
        for event in run.ledger.events()
    ):
        _reviews(run, audit)
    if _cut_short(run):
        raise BlockedError(
            "the latest promotion is incomplete",
            code="attestation_outdated",
            next_action="Finish promotion before exporting its kit.",
        )
    return _build_replay_kit(
        out_dir,
        contract=run.contract,
        audit=audit,
        evidence=Packs(audit["packs"], run.store.get_pack),
        manifest=manifest,
        attestation=attestation,
        workers=run.workers.count if workers is None else workers,
        allow_private=allow_private,
        guard=partial(run.ledger.unchanged, head),
        native_files=(
            {n: run.store.get_asset_bytes(d) for n, d in _load(run, "native_columns")["files"].items()}
            if native.active(run.contract)
            else None
        ),
    )


def _native_records(run: Run, entries: Sequence[Mapping[str, Any]]) -> Iterator[dict[str, Any]]:
    for entry in entries:
        yield from run.store.get_pack(entry["sha256"])


def _read_native(run: Run) -> dict[str, Any]:
    """Fresh ordered column reads, checked against the acquired files and population."""
    from bettong.columns import agree, read_columns

    sources = _load(run, "sources")
    spec, edition = native.input_set(run.contract, run.folder, sources)
    with tempfile.TemporaryDirectory(dir=run.store.root / "scratch") as temp:
        source = Path(temp) / "inputs"
        source.mkdir(mode=0o700)
        for entry in edition["sources"]:
            name = entry["file"]
            native.require(
                re.fullmatch(r"[A-Za-z0-9_-]+[.]csv", name) and name != spec["frame"]["file"],
                "native_binding_invalid",
            )
            raw = run.store.raw_path(entry["sha256"])
            with raw.open("rb") as f:
                data = f.read(native.MAX_BYTES + 1)
            native.require(
                len(data) <= native.MAX_BYTES and sha256_hex(data) == entry["sha256"], "native_limit"
            )
            with (source / name).open("xb") as f:
                f.write(data)
        frame_name = spec["frame"]["file"]
        native.require(re.fullmatch(r"[A-Za-z0-9_-]+[.]csv", frame_name), "native_binding_invalid")
        frame = native._pinned(run.folder, frame_name, spec["frame"]["sha256"])
        (source / frame_name).write_bytes(frame)
        staging = Path(temp) / "stage"
        try:
            columns = agree(
                source,
                staging,
                spec["programs"],
                timeout=min(120, max(1, int(_time_left(run)))),
                keys={t["id"]: t["key"] for t in run.contract["tables"]},
            )
        except (OSError, ValueError, KeyError, TypeError):
            raise ValidationError(
                "Pinned column readers failed or disagreed.",
                code="readers_disagree",
                next_action="Inspect the private reader inputs and outputs.",
            ) from None
        native.validate_columns(run.contract, columns)
        native.require([list(p) for p in _frame_pairs(run)] == columns["frame"], "frame_mismatch")
        rules = _rules(run)
        rows = Counter(map(canonical_json_bytes, columns["rows"]))
        for part in _load(run, "observations")["packs"]:
            for row in _unpacked(rules, run.store.get_pack(part["sha256"])):
                key = canonical_json_bytes(
                    [row["unit_ref"], row["table"], row["source_sha256"], row["ref"], row["values"]]
                )
                native.require(rows[key] > 0, "readers_disagree")
                rows[key] -= 1
        native.require(not any(rows.values()), "readers_disagree")
        _hash_sources(run)
        # Physical Parquet layouts may differ. Check the canonical bytes of the actual
        # stored files, including the exact text, references and source hashes.
        committed = Path(temp) / "committed"
        committed.mkdir(mode=0o700)
        assets = {}
        for name in ("frame.parquet", "rows.parquet"):
            assets[name] = run.store.put_asset_bytes((staging / "reader-0" / name).read_bytes())
            (committed / name).write_bytes(run.store.get_asset_bytes(assets[name]))
        stored = read_columns(committed, keys={t["id"]: t["key"] for t in run.contract["tables"]})
        native.require(canonical_json_bytes(stored) == canonical_json_bytes(columns), "readers_disagree")
        columns["files"] = assets
        return columns


def _native_attest(run: Run) -> dict[str, Any]:
    """Reread the entire frame, regenerate witnesses and recompute every native result."""
    salt = native.verifier_salt()
    fresh = _read_native(run)
    original = _load(run, "native_columns")
    native.require(
        canonical_json_bytes({k: v for k, v in fresh.items() if k != "files"})
        == canonical_json_bytes({k: v for k, v in original.items() if k != "files"}),
        "readers_disagree",
    )
    for digest in original["files"].values():
        run.store.get_asset_bytes(digest)
    results = native.compute(run.contract, fresh, _native_records(run, _load(run, "evidence")["packs"]))
    native.require(results == _load(run, "native_results"))
    spec, edition = native.input_set(run.contract, run.folder, _load(run, "sources"))
    truth = native.check_truth(results, run.folder, edition, salt=salt)
    # Each reading may need a solve and a Lean certificate check at both radii.
    readings = {c["id"]: len(c["readings"]) for c in run.contract["claims"]}
    reserved = sum(4 * readings[c] for c, _ in fresh["frame"])
    _charge_solver(run, reserved)
    spent: list[int] = []
    checked = native.verify_records(
        run.contract,
        fresh,
        results,
        _native_records(run, _load(run, "evidence")["packs"]),
        checker=Path(spec["checker"]),
        spent=spent,
        remaining=lambda: _time_left(run),
    )
    native.require(sum(spent) <= reserved, "native_limit")
    run.usage.solver_calls += sum(spent) - reserved
    summary = native.roots(run.contract, fresh, results)
    native.require(summary == _load(run, "audit")["native"])
    pin = run.contract["extensions"]["x_native"]
    sample = native.sample(fresh, checked, truth, salt=salt)
    native.sample_valid(fresh, sample, results)
    return {
        "engine": native.binding(run.contract).sha256,
        "proof": pin["proof"],
        "checker": pin["checker"],
        "roots": digest_of(summary),
        "sample": sample,
    }


def _replay_native_attempt(run: Run, event: Mapping[str, Any]) -> None:
    """Recompute the complete bounded attempt that supplied the requested evidence."""
    from bettong.columns import read_columns

    events = _events_of(run.ledger, run.contract["investigation"])
    inputs = event["inputs"]
    native.require(inputs["contract"] == run.state.contract_content_sha256, "native_unsupported")
    History.at(run.store, events, run.contract, inputs)
    held = run.store.get_asset(inputs["native_columns"])
    with tempfile.TemporaryDirectory(dir=run.store.root / "scratch") as tmp:
        for name in ("frame.parquet", "rows.parquet"):
            (Path(tmp) / name).write_bytes(run.store.get_asset_bytes(held["files"][name]))
        columns = read_columns(Path(tmp), keys={t["id"]: t["key"] for t in run.contract["tables"]})
    native.require(columns == {k: v for k, v in held.items() if k != "files"})
    index = _index(run, event["outputs"]["evidence"])
    results = native.compute(run.contract, columns, _native_records(run, index["packs"]))
    native.require(results == run.store.get_asset(event["outputs"]["native_results"]))
    native.verify_records(
        run.contract, columns, results, _native_records(run, index["packs"]), _evidence_only=True
    )
