"""The investigation pipeline: lab adapters, resumable runs and the phase functions.

A phase stores its assets, appends one ledger event, then saves the run state. The state decides what counts:
a result whose state was never saved is not used, and running the phase again replaces it.
"""

import math
import os
import time
from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from copy import deepcopy
from dataclasses import asdict, dataclass, field, replace
from functools import partial, wraps
from pathlib import Path
from types import TracebackType
from typing import Any, Concatenate, Protocol, Self

from bettong.audit import FRAME_KIND, build_audit, check_headline, claim_tallies
from bettong.canonical import (
    canonical_json_bytes,
    digest_of,
    file_sha256,
    load_json,
    loads_strict,
    read_failure,
    sha256_hex,
    sync_directory,
    write_atomic,
)
from bettong.contracts import (
    contract_content_sha256,
    load_contract,
    load_registry,
    replication_required,
    validate_contract,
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
    ClaimResult,
    ReplayAdapter,
    ReplayResult,
    build_evidence,
    check_evidence,
    public_url,
    replay_evidence,
)
from bettong.exact import format_rational, parse_rational
from bettong.fetch import Transport, fetch_url
from bettong.leanbridge import LeanBridge, check_agreement
from bettong.ledger import (
    ROLES,
    STATEMENTS,
    Actor,
    Ledger,
    RunState,
    build_attestation,
    required_statements,
    verify_attestation,
)
from bettong.policy import Policy, Usage, can_promote
from bettong.publication import (
    FIELDS,
    FormatterAdapter,
    build_manifest,
    derive_publication,
    evidence_rows,
    validate_manifest,
)
from bettong.regression import NegativeControl, check_golden, run_negative_controls
from bettong.schemas import raise_problems, validate_instance
from bettong.solver import DECISIVE, Solver, SolverResult, Verdict, run_solver
from bettong.store import Store

# The canonical order, and the roles that may run each phase.
PHASES: dict[str, tuple[str, ...]] = {
    "freeze_contract": ("operator",),
    "register_sources": ("operator",),
    "acquire_sources": ("operator",),
    "decode_population": ("operator",),
    "validate_population": ("operator",),
    "check_population": ("operator",),
    "replicate_independent": ("operator", "falsifier"),
    "build_audit_report": ("operator",),
    "qualify_investigation": ("operator", "falsifier"),
    "build_publication_candidate": ("operator",),
    "attest_publication": ("verifier",),
    "promote_publication": ("operator", "verifier"),
}
# Outside the order: an earlier record can be replayed at any time, and a promoted edition can be corrected.
SIDE_PATHS: dict[str, tuple[str, ...]] = {
    "replay_evidence_record": ROLES,
    "open_correction": ("operator",),
}

_OBSERVATION_KEYS = {"unit_ref", "kind", "source_sha256", "ref", "values"}
_VALUE_KEYS = {"raw", "value", "status", "reason"}
_VALUE_STATUSES = ("ok", "missing", "invalid", "clipped", "qualified")
_METHOD_FOR = {"smtlib": "solver", "lean-input": "lean", "exact": "replay"}  # names of Adapters fields


class ReaderAdapter(Protocol):
    """Lab code that knows the units of a population and reads them out of a source file."""

    def expected_units(self, contract: dict[str, Any]) -> Iterable[tuple[str, str]]:
        """Return a (claim_id, unit_ref) pair for every unit each claim covers, each pair once, whether or not
        the unit has data. A claim may cover only some units.
        """
        ...

    def decode(self, raw_path: Path, contract: dict[str, Any]) -> Iterable[dict[str, Any]]:
        """Yield the observations in one source file, which must not be changed.

        An observation has unit_ref, kind ("reported" or "record"), source_sha256, ref and values. The
        observations of a unit serve every claim expected for it. ref locates it in the file, and differs between the records of one unit. values maps each field to
        raw, value, status ("ok", "missing", "invalid", "clipped" or "qualified") and reason. A value is a
        rational in lowest terms ("5/2", never "2.5"): use format_rational(parse_rational(raw)). A missing or
        invalid value is null, never zero, and so is one whose raw text is blank.
        """
        ...


class CheckerAdapter(Protocol):
    """Lab code that compares one unit's published values with its records."""

    def check(
        self,
        claim_id: str,
        observations: list[dict[str, Any]],
        reported: dict[str, Any],
        contract: dict[str, Any],
    ) -> ClaimResult:
        """Return the result of one claim for one unit: observations are the unit's records, reported is its
        reported observation. The result names this claim_id and the unit of reported.
        """
        ...


class IndependentAdapter(Protocol):
    """A second implementation that reads the source files without the production reader."""

    def recompute(self, source_refs: list[dict[str, Any]], contract: dict[str, Any]) -> dict[str, Any]:
        """Return {claim_id: counts} for every claim of the contract, comparable to the audit's claims. Each
        source ref has id, url, sha256 and path. counts holds at least expected, compatible and contradictory.

        Only the totals of each claim are compared, not units, so two opposite errors cancel out.
        """
        ...


@dataclass(frozen=True)
class Adapters:
    """The lab code, and the second methods, that a run uses.

    reader decodes source files. checker checks each claim of each unit. independent recounts the totals of
    each claim; it is needed when
    the contract requires replication. lean is the LeanBridge for lean-input payloads, and for engine lean or
    both. formatter derives publication text and the figure. solver decides smtlib payloads, by run_solver
    unless replaced. replay re-derives lean-input and exact payloads. controls are the negative controls of
    qualification.

    The solver's results must name the contract's solver.engine. A control holds what the checker is given for
    one claim and unit: claim_id, observations (the unit's records), and reported, a whole reported
    observation, not only its values.
    """

    reader: ReaderAdapter
    checker: CheckerAdapter
    independent: IndependentAdapter | None = None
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
    # Reset by the wrapper for each phase: when it began, its ledger action, the outputs to keep if it fails,
    # the ledger head its result depends on (None: any), what to do once its event is in the ledger, and whether
    # the state keeps its phase and digests.
    _started: float = field(default=0.0, init=False, repr=False)
    _action: str = field(default="", init=False, repr=False)
    _kept: dict[str, str] = field(default_factory=dict, init=False, repr=False)
    _judged_on: dict[str, Any] | None = field(default=None, init=False, repr=False)
    _then: Callable[[], None] | None = field(default=None, init=False, repr=False)
    _aside: bool = field(default=False, init=False, repr=False)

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
    ) -> Self:
        """Open the store and resume from the saved state, or start clean when this contract has none.

        The state lives in data_root/state/<contract content sha256>.json, so an edited contract starts
        clean, budgets included. git_revision is the lab's revision, recorded in evidence. data_root must be
        absolute. An investigation has one data root, which it shares with no other.

        The next phase is the one after state.phase in PHASES; register_sources when state.phase is empty or
        "open_correction". An exploratory run goes from build_audit_report to build_publication_candidate, and
        ends there. A failed phase leaves state.phase as it was, so the same rule applies. An edition whose
        promotion was cut short is finished by running promote_publication again, while the contract has runtime
        left; after that, promoting a correction under a newer version finishes it too.

        Raises ValidationError: investigation_mismatch (the ledger holds another investigation's events),
        state_mismatch (the state file is not for this contract), store_path_unsafe, and ledger_tampered, also
        when the event that any saved state of this investigation was saved after is gone. Raises
        PolicyDeniedError (contract_version_frozen: an exploratory contract whose version the ledger pins),
        PreconditionError: write_failed, and data_root_shared when the root holds the state of another
        investigation. Also raises the errors of load_contract, Store, Ledger and RunState.load.
        Side effects: creates the data root and its state folder when missing, and holds the store's writer
        lock until the run is closed.
        """
        contract = load_contract(contract_path)
        policy = Policy.from_contract(contract)
        investigation, sha256 = contract["investigation"], contract_content_sha256(contract)
        ledger = Ledger(ledger_path)
        store = Store(data_root)
        try:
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
        except BaseException:
            store.close()
            raise
        return cls(contract, policy, store, ledger, state, state_path, actor, adapters, git_revision, usage)

    def __enter__(self) -> Self:
        """Return the open run."""
        return self

    def __exit__(
        self, kind: type[BaseException] | None, error: BaseException | None, trace: TracebackType | None
    ) -> None:
        """Close the store."""
        self.store.close()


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


def _guarded[T](phase: str, work: Callable[[], T], record: Callable[[BettongError], None]) -> T:
    """Return work(). When it fails, pass the error to record, then raise it.

    An unexpected exception is replaced by an "internal" error that names only its type. An interrupt is
    recorded as "interrupted" and raised as it is. If recording fails too, the raised error carries a note.
    """
    try:
        return work()
    except BaseException as error:
        raised = error
    # Outside the handler, so that a replaced exception, whose text can hold data, is not chained.
    failure = raised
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
    event = ledger.append(
        {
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
        run.ledger.verify(run.state.ledger_head)
        run._action = f"run {run.contract['mode']}"  # exploratory findings are tagged in the ledger
        run._kept, run._judged_on, run._then, run._aside = {}, None, None, False
        inputs = {"contract": run.state.contract_content_sha256}
        run._started = time.monotonic()

        def append(outputs: Mapping[str, str], error: BettongError | None = None) -> dict[str, Any]:
            return _append(
                run.ledger,
                run.contract,
                run.actor,
                phase,
                run._action,
                inputs=inputs,
                outputs=outputs,
                error=error,
                expected_head=run._judged_on if error is None else None,
            )

        def attempt() -> PhaseResult:
            try:
                _require_role(phase, run.actor)
                inputs.update(_established(run, phase))
                _time_left(run)
                result = work(run, *args, **kwargs)
                _time_left(run)
            finally:
                _charge_runtime(run)
            head = append(result.outputs)
            if run._then is not None:
                run._then()
            state = replace(run.state, counters=run.usage.to_dict(), ledger_head=head)
            if not run._aside:
                digests = {**inputs, **result.outputs}
                del digests["contract"]
                state = replace(state, phase=phase, digests=digests)
            state.save(run.state_path)
            run.state = state
            return result

        def record(error: BettongError) -> None:
            try:
                run.state = replace(run.state, ledger_head=append(run._kept, error))
            finally:  # what was spent stays spent, even when the ledger refuses the event
                run.state = replace(run.state, counters=run.usage.to_dict())
                run.state.save(run.state_path)

        return _guarded(phase, attempt, record)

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
    if exploratory and phase == "build_publication_candidate":
        previous = "build_audit_report"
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

    An exploratory contract becomes frozen. A prospective one stays prospective, and needs a freeze event for
    the version before it. The result has the output "contract", the content hash. The event is written
    before the file, so after a crash in between the same call writes the file. A contract that is already
    frozen in the file and the ledger is left alone, and one frozen only in the file gets its event. This call
    sees no run state, so it cannot notice that a ledger lost its last events; the next Run.open does.

    Raises PolicyDeniedError: role_not_allowed, and contract_version_frozen when the ledger pins other content
    for this version. Raises PreconditionError: previous_version_not_frozen, and ledger_moved
    (retryable) when another event was added since the ledger was read. Raises ValidationError
    (investigation_mismatch), and the errors of load_json, validate_contract, Ledger and write_atomic.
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
    sealed = {**draft, "mode": "frozen" if draft["mode"] == "exploratory" else draft["mode"]}
    sealed["content_sha256"] = sha256 = contract_content_sha256(sealed)
    validate_contract(sealed)

    def freeze() -> PhaseResult:
        _require_role("freeze_contract", actor)
        if "content_sha256" in draft:
            validate_contract(draft)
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
        if pinned is None:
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
        return PhaseResult("freeze_contract", outputs, {"version": version, "mode": sealed["mode"]})

    def record(error: BettongError) -> None:
        _append(ledger, draft, actor, "freeze_contract", action, inputs=inputs, error=error)

    return _guarded("freeze_contract", freeze, record)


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
    sources: list[dict[str, str]] = []
    for request in requests:
        source_id = request["source_id"]
        left = _time_left(run)
        if "url" in request:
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
    if len({source["sha256"] for source in sources}) < len(sources):
        raise ValidationError(
            "two requests gave the same bytes",
            code="duplicate_source",
            next_action="Request each distinct file once.",
        )
    sources.sort(key=lambda source: (source["id"], source["url"], source["sha256"]))
    outputs = {"sources": run.store.put_asset(sources)}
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


@_phase
def decode_population(run: Run) -> PhaseResult:
    """Read every source file with the lab's reader, and store the asset "observations".

    Observations keep the reader's order, file by file. Raises ValidationError (source_mismatch) unless each
    one names the file it was read from, and the errors of the reader, Store and every phase.
    """
    observations: list[dict[str, Any]] = []
    for source in _load(run, "sources"):
        _time_left(run)
        observations += _decode_file(run, source["sha256"])
    outputs = {"observations": run.store.put_asset(observations)}
    return PhaseResult("decode_population", outputs, {"observations": len(observations)})


def _decode_file(run: Run, sha256: str) -> list[dict[str, Any]]:
    path = run.store.raw_path(sha256)
    found = call_adapter("reader", partial(_decoded, run, path))
    if any(not isinstance(item, dict) or item.get("source_sha256") != sha256 for item in found):
        raise ValidationError(
            f"the reader returned an observation that does not name its file: {sha256}",
            code="source_mismatch",
            next_action="Have the reader set source_sha256 to the name of the file it was given.",
        )
    run.store.raw_path(sha256)  # hashed again, in case the reader changed the file
    return found


def _decoded(run: Run, path: Path) -> list[dict[str, Any]]:
    # Copied one by one, because a reader may yield one dict again and again. A generator runs in here.
    found = run.adapters.reader.decode(path, deepcopy(run.contract))
    return [loads_strict(canonical_json_bytes(item)) for item in found]


@_phase
def validate_population(run: Run) -> PhaseResult:
    """Check the observations against the expected pairs, and store the assets "units" and "frame".

    frame holds the expected (claim_id, unit_ref) pairs as judged here, sorted; check_population checks
    those. units holds missing: the pairs without a reported observation, which get no evidence but stay in
    the frame.

    Raises ValidationError: expected_units_invalid (not a pair of non-empty strings with a claim of the
    contract), observation_invalid (a malformed or misclassified value), out_of_frame (a unit in no expected
    pair), duplicate_unit (an expected pair listed twice, or a unit with several reported observations) and
    duplicate_record (two records of a unit with the same source and ref). Raises the errors of the reader and
    every phase.
    """
    expected = _expected_units(run)
    observations = _load(run, "observations")
    units = _population(run, observations)
    outside = units.keys() - {unit for _, unit in expected}
    _refuse(
        "out_of_frame",
        (
            f"$[{at}]: unit not expected"
            for at, item in enumerate(observations)
            if item["unit_ref"] in outside
        ),
    )
    reported = {item["unit_ref"] for item in observations if item["kind"] == "reported"}
    missing = [pair for pair in expected if pair[1] not in reported]
    outputs = {
        "units": run.store.put_asset({"missing": [list(pair) for pair in missing]}),
        "frame": run.store.put_asset([list(pair) for pair in expected]),
    }
    return PhaseResult("validate_population", outputs, {"expected": len(expected), "missing": len(missing)})


def _refuse(code: str, problems: Iterable[str]) -> None:
    raise_problems(
        "population",
        problems,
        code=code,
        next_action="Correct the reader, then decode and validate the population again.",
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
    _refuse("duplicate_unit", (f"expected units[{at}]: repeats an earlier one" for at in _repeats(expected)))
    return sorted(expected)


def _repeats(keys: Iterable[Any]) -> list[int]:
    """Return the positions of the keys that came up before."""
    seen: set[Any] = set()
    repeats = []
    for at, key in enumerate(keys):
        if key in seen:
            repeats.append(at)
        seen.add(key)
    return repeats


def _population(run: Run, observations: Sequence[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    """Return the observations by unit, after checking each one and that none is counted twice.

    The problems give positions, never unit refs or field names: errors reach the ledger, those are data.
    """
    _refuse(
        "observation_invalid",
        (
            f"$[{at}]{problem}"
            for at, item in enumerate(observations)
            for problem in _observation_problems(item)
        ),
    )
    repeats = _repeats(
        (item["unit_ref"], *((item["source_sha256"], item["ref"]) if item["kind"] == "record" else ()))
        for item in observations
    )
    for kind, code in (("reported", "duplicate_unit"), ("record", "duplicate_record")):
        found = (at for at in repeats if observations[at]["kind"] == kind)
        _refuse(code, (f"$[{at}]: repeats an earlier {kind} observation of the unit" for at in found))
    return _by_unit(observations)


def _by_unit(observations: Iterable[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    units: dict[str, list[dict[str, Any]]] = {}
    for item in observations:
        units.setdefault(item["unit_ref"], []).append(item)
    return units


def _observation_problems(item: dict[str, Any]) -> Iterator[str]:
    """Yield what is wrong with an observation, without quoting its values."""
    if item.keys() != _OBSERVATION_KEYS:
        yield f": needs exactly {', '.join(sorted(_OBSERVATION_KEYS))}"
        return
    for name in ("unit_ref", "ref"):
        if not isinstance(item[name], str) or not item[name]:
            yield f".{name}: not a non-empty string"
    if item["kind"] not in ("reported", "record"):
        yield ".kind: neither reported nor record"
    if not isinstance(item["values"], dict) or not item["values"]:
        yield ".values: not a non-empty object"
        return
    for at, (_, value) in enumerate(sorted(item["values"].items())):
        if problem := _value_problem(value):
            yield f".values, field {at} in sorted order: {problem}"


def _value_problem(entry: Any) -> str:
    if not isinstance(entry, dict) or entry.keys() != _VALUE_KEYS:
        return f"needs exactly {', '.join(sorted(_VALUE_KEYS))}"
    raw, value, status, reason = entry["raw"], entry["value"], entry["status"], entry["reason"]
    if status not in _VALUE_STATUSES:
        return f"status is none of {', '.join(_VALUE_STATUSES)}"
    if not isinstance(raw, str | None) or not isinstance(reason, str):
        return "raw is not a string or null, or reason is not a string"
    if value is not None and not _is_rational(value):
        return "value is not a rational in lowest terms"
    if status == "ok" and value is None:
        return "an ok value is null"
    if status in ("missing", "invalid") and value is not None:
        return f"a value that is {status} must be null"
    if value is not None and not (raw and raw.strip()):
        return "a value was made from a blank raw text"
    if status != "missing" and raw is None:
        return "raw is null, but only a missing value has no raw text"
    if status != "ok" and not reason:
        return f"a value that is {status} needs a reason"
    return ""


def _is_rational(value: Any) -> bool:
    try:
        return isinstance(value, str) and format_rational(parse_rational(value)) == value
    except ValidationError:
        return False


@_phase
def check_population(run: Run) -> PhaseResult:
    """Check every claim of every unit that has a reported observation, and store the asset "evidence".

    Each expected (claim_id, unit_ref) pair of a unit with a reported observation gets one sealed evidence
    record, stored as an asset of its own. "evidence" lists claim_id, unit_ref, evidence_digest (the record's
    seal) and asset (its address in the store), sorted by (claim_id, unit_ref).

    The checker's verdict never stands alone. When it is SAT or UNSAT, a second method decides the same
    derivation: the solver for smtlib, the re-decider for lean-input, the replay adapter for exact. When
    solver.independent.engine is lean or both, the re-decider decides every such pair too. check_agreement
    combines them, so a disagreement is ERROR. Each method's own verdict is a subclaim "method:<name>", with
    the names checker, solver, lean and replay. A claim is UNAVAILABLE whatever the checker says, except that
    ERROR stays ERROR, when a reported field it names has no value in the reported observation, or no record has a
    usable value. SAT and UNSAT are UNAVAILABLE too unless the claim gives a value for at least one reported
    field, for every reported field it names, and for one recomputed field. Last, build_evidence turns any verdict
    but ERROR into UNKNOWN when the expected and observed counts differ.

    Solver and re-decider calls are charged to solver_calls before they run.

    Raises BlockedError (second_method_missing), PolicyDeniedError (command_not_allowed when the re-decider's
    command or timeout is not the contract's, budget_exceeded), ValidationError (engine_mismatch when the solver
    is not the contract's, claim_invalid and the other errors of build_evidence), and the errors of the adapters
    and every phase.
    """
    sources = {source["sha256"]: source for source in _load(run, "sources")}
    units = _by_unit(_load(run, "observations"))
    missing = {(claim_id, unit) for claim_id, unit in _load(run, "units")["missing"]}
    rows = []
    verdicts: Counter[str] = Counter()
    for claim_id, unit in _load(run, "frame"):
        if (claim_id, unit) in missing:
            continue
        _time_left(run)
        record = _check_unit(run, claim_id, units[unit], sources)
        asset = run.store.put_asset(record)
        rows.append(
            {"claim_id": claim_id, "unit_ref": unit, "evidence_digest": record["digest"], "asset": asset}
        )
        verdicts[record["verdict"]] += 1
    outputs = {"evidence": run.store.put_asset(rows)}
    data = {"missing": len(missing), "verdicts": {verdict.value: verdicts[verdict] for verdict in Verdict}}
    return PhaseResult("check_population", outputs, data)


def _check_unit(
    run: Run, claim_id: str, items: Sequence[dict[str, Any]], sources: Mapping[str, dict[str, str]]
) -> dict[str, Any]:
    """Return the sealed evidence record of one claim of one unit, given the unit's validated observations."""
    reported = next(item for item in items if item["kind"] == "reported")
    records = [item for item in items if item["kind"] == "record"]
    result = call_adapter(
        "checker",
        lambda: run.adapters.checker.check(
            claim_id, deepcopy(records), deepcopy(reported), deepcopy(run.contract)
        ),
    )
    claim: ClaimResult = loads_strict(canonical_json_bytes(result))  # a copy the checker holds no part of

    raise_problems(
        "claim result",
        _claim_problems(claim, reported, records),
        code="claim_invalid",
        next_action="Correct the checker. A value that is missing or invalid must stay null.",
    )

    def build(claim: ClaimResult) -> dict[str, Any]:
        return build_evidence(
            contract=run.contract,
            claim=claim,
            source={**sources[reported["source_sha256"]], "ref": reported["ref"]},
            subject={"ref": reported["unit_ref"], "grain": {"claim_id": claim_id}},  # refuses another claim
            actor=run.actor,
            git_revision=run.git_revision,
            refs=[run.state.digests["observations"]],
        )

    draft = build(claim)  # refuses a malformed claim, and applies the population rule
    if any(item["id"].startswith("method:") for item in claim["subclaims"]):
        raise ValidationError(
            'claim result is invalid: subclaim ids that start with "method:" are reserved',
            code="claim_invalid",
            next_action="Rename those subclaims in the checker.",
        )
    verdict = Verdict(claim["verdict"])
    results = {"checker": SolverResult(verdict, engine="checker")}
    # One observation serves several claims, so only the fields a claim names say whether it has data.
    named = claim["reported"]
    has_data = (
        _usable(reported)
        and all(reported["values"][name]["value"] is not None for name in named)
        and any(_usable(item) for item in records)
    )
    shows_data = named and None not in named.values() and any(claim["recomputed"].values())
    if not has_data:
        if verdict != Verdict.ERROR:
            verdict = Verdict.UNAVAILABLE
    elif draft["verdict"] in DECISIVE and not shows_data:
        verdict = Verdict.UNAVAILABLE  # only a decision needs values to show; UNKNOWN and TIMEOUT stay
    elif draft["verdict"] in DECISIVE:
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
    return build({**claim, "verdict": verdict.value, "subclaims": [*claim["subclaims"], *methods]})


def _claim_problems(
    claim: Any, reported: Mapping[str, Any], records: Sequence[Mapping[str, Any]]
) -> Iterator[str]:
    """Yield where a claim names a reported field that the observation does not have, or gives a value
    although every observation of that field was null.

    Recomputed fields that only the claim knows are left to the checker. build_evidence checks the rest of
    the claim.
    """
    for side, observed in (("reported", [reported]), ("recomputed", records)):
        given = claim.get(side) if isinstance(claim, dict) else None
        values = [entry for item in observed for entry in item["values"].items()]
        null = {name for name, _ in values} - {name for name, value in values if value["value"] is not None}
        for at, (name, value) in enumerate(sorted(given.items()) if isinstance(given, dict) else ()):
            where = f"$.{side}, field {at} in sorted order"
            if side == "reported" and name not in reported["values"]:
                yield f"{where}: not a field of the reported observation"
            elif not isinstance(value, str | None):
                yield f"{where}: neither text nor null"
            elif value is not None and not value.strip():
                yield f"{where}: blank text; null says that there is no value"
            elif value is not None and name in null:
                yield f"{where}: has a value, but the observed value is null"


def _usable(observation: Mapping[str, Any]) -> bool:
    return any(value["value"] is not None for value in observation["values"].values())


def _second_methods(run: Run, claim: ClaimResult, draft: Mapping[str, Any]) -> dict[str, SolverResult]:
    """Decide a claim again with every method it needs. draft is its evidence so far."""
    adapters, settings = run.adapters, run.contract["solver"]
    needed = [_METHOD_FOR[claim["derivation"]["kind"]]]
    if settings["independent"]["engine"] in ("lean", "both") and "lean" not in needed:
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
            found = call_adapter(name, partial(adapters.replay, deepcopy(draft)))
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


def _redecide(run: Run, lean: LeanBridge, record: Mapping[str, Any]) -> Any:
    """Charge and make one call of the contract's re-decider. Raises command_not_allowed for any other command.

    The audit and every replay give it the same claim, rebuilt from the sealed record: the checker's ClaimResult
    without population, which a record does not hold.
    """
    _require_contract_command(run, lean)
    run.usage.charge(run.policy, solver_calls=1)
    claim = {
        "unit_ref": record["subject"]["ref"],
        "claim_id": record["subject"]["grain"]["claim_id"],
        "verdict": record["verdict"],
        "reported": record["reported"],
        "recomputed": record["recomputed"],
        "subclaims": [item for item in record["subclaims"] if not item["id"].startswith("method:")],
        "assumptions": record["assumptions"],
        "tolerances_applied": record["tolerances_applied"],
        "derivation": {key: record["derivation"][key] for key in ("kind", "payload")},
    }
    return call_adapter("lean", partial(lean.decide, deepcopy(claim)))


def _solve(run: Run, payload: str, timeout_seconds: float) -> SolverResult:
    """Charge and make one solver call. Every solver verdict the pipeline uses comes from here."""
    run.usage.charge(run.policy, solver_calls=1)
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
    return found


def _require_contract_command(run: Run, lean: LeanBridge) -> None:
    independent = run.contract["solver"]["independent"]
    declared = (tuple(independent["command"]), independent["timeout_seconds"])
    if (tuple(lean.command), lean.timeout_seconds) != declared:
        raise PolicyDeniedError(
            "the re-decider's command or timeout is not the one in the contract",
            code="command_not_allowed",
            next_action="Build the LeanBridge from solver.independent.command and timeout_seconds.",
        )


@_phase
def replicate_independent(run: Run) -> PhaseResult:
    """Recount the results with the independent adapter, and store the asset "replication".

    The asset holds required (whether the contract demands a recount) and counts, by claim id, which are null
    when no recount ran. A recount runs whenever the adapter is supplied, and must then agree. It compares the
    totals of each claim, not units, so two opposite errors cancel out.

    Raises BlockedError (independent_adapter_missing) when one is required but not supplied, ValidationError
    (frame_mismatch when the reader now expects other pairs than validate_population judged,
    replication_mismatch), and the errors of the adapter and every phase.
    """
    counts = _recount(run, _records(run), _frame_pairs(run))
    asset = {"required": replication_required(run.contract), "counts": counts}
    return PhaseResult("replicate_independent", {"replication": run.store.put_asset(asset)}, asset)


def _frame_pairs(run: Run) -> list[tuple[str, str]]:
    """Return the pairs the reader expects now, which must be those that validate_population judged."""
    expected = _expected_units(run)
    if [list(pair) for pair in expected] != _load(run, "frame"):
        raise ValidationError(
            "the reader now expects other claims and units than validate_population judged",
            code="frame_mismatch",
            next_action="Run validate_population and every phase after it again.",
        )
    return expected


def _records(run: Run) -> list[dict[str, Any]]:
    return [run.store.get_asset(row["asset"]) for row in _load(run, "evidence")]


def _recount(
    run: Run, records: Sequence[Mapping[str, Any]], expected: Sequence[tuple[str, str]]
) -> dict[str, Any] | None:
    """Return the independent adapter's counts once they equal the evidence's, or None without an adapter."""
    independent = run.adapters.independent
    if independent is None:
        if replication_required(run.contract):
            raise BlockedError(
                "the contract requires an independent recount, but no adapter for one is supplied",
                code="independent_adapter_missing",
                next_action="Supply Adapters.independent, then run the phase again.",
            )
        return None
    sources = [{**item, "path": str(run.store.raw_path(item["sha256"]))} for item in _load(run, "sources")]
    found = call_adapter(
        "independent adapter", lambda: independent.recompute(sources, deepcopy(run.contract))
    )
    _hash_sources(run)  # in case the adapter changed a file
    counts = loads_strict(canonical_json_bytes(found))
    rows = [
        {
            "claim_id": record["subject"]["grain"]["claim_id"],
            "unit_ref": record["subject"]["ref"],
            "verdict": record["verdict"],
        }
        for record in records
    ]
    try:
        check_headline(
            claim_tallies(run.contract, rows, expected), counts if isinstance(counts, dict) else {}
        )
    except ValidationError as error:
        if error.code == "replication_mismatch":
            error.next_action = (
                "Find out which side is wrong, and do not edit either to match. If a verdict was wrong, correct "
                "the checker and run every phase from check_population. If the reader was wrong, start from "
                "decode_population. If the recount was wrong, correct it and run this phase again."
            )
        raise
    return counts


def _hash_sources(run: Run) -> None:
    for source in _load(run, "sources"):
        run.store.raw_path(source["sha256"])


@_phase
def build_audit_report(run: Run, *, window: str) -> PhaseResult:
    """Audit the evidence against the pairs of the frame, and store the asset "audit".

    Params: window describes the period covered. The frame kind follows the contract mode. Low coverage is
    recorded here, and stops qualify_investigation. Raises ValidationError (frame_mismatch when the reader now
    expects other pairs than the frame), and the errors of build_audit, the reader and every phase.
    """
    audit = _audit(run, window)
    data = {"counts": audit["counts"], "claims": audit["claims"]}
    return PhaseResult("build_audit_report", {"audit": run.store.put_asset(audit)}, data)


def _audit(run: Run, window: str) -> dict[str, Any]:
    used = ("sources", "observations", "units", "frame", "evidence", "replication")
    return build_audit(
        contract=run.contract,
        frame={"kind": FRAME_KIND[run.contract["mode"]], "window": window},
        evidence=_records(run),
        expected_refs=_frame_pairs(run),
        inputs={name: run.state.digests[name] for name in used},
        actor=run.actor,
    )


def _checked_audit(run: Run) -> dict[str, Any]:
    """Return the audit after building it again from the evidence and the pairs the reader expects now."""
    audit = _load(run, "audit")
    again = _audit(run, audit["frame"]["window"])
    differing = [name for name in audit if name != "generated_by" and audit[name] != again.get(name)]
    if differing:
        raise ValidationError(
            f"the audit differs from a rebuild in: {', '.join(differing)}",
            code="audit_mismatch",
            next_action="Run validate_population and every phase after it again.",
        )
    return audit


@_phase
def qualify_investigation(run: Run, *, golden_path: Path) -> PhaseResult:
    """Run every gate that needs no attestation, and store the asset "qualification".

    The gates are those of can_promote, on an audit rebuilt from the evidence, and a replay of every decisive
    record. The asset holds golden, controls, replay (the number of records replayed) and failures.

    The golden file must be one the reader can decode. regression.expected gives, by claim id, the verdict of
    each of its units; exactly those pairs are checked, like any other, second methods included, and a unit
    that no claim lists is refused (unexpected_unit). Its units need not be expected units.

    Raises BlockedError (not_qualified) naming every failed code, also when the replay is cut short after a
    failure was found: then the code that stopped it is named too. The asset is kept, and its digest is in the
    outputs of the blocked event. Raises PreconditionError (golden_drift, no_negative_controls),
    ValidationError (audit_mismatch, frame_mismatch, verdict_mismatch), and the errors of check_population and every phase.
    """
    results = _evaluate(run, "qualification", golden_path)
    return PhaseResult("qualify_investigation", run._kept, results)


def _evaluate(run: Run, name: str, golden_path: Path) -> dict[str, Any]:
    """Compute every result that can be computed again, store them as the output name, and stop on a failure."""
    audit, checker = _checked_audit(run), run.adapters.checker
    golden = check_golden(run.contract, golden_path, partial(_golden_outcomes, run))
    controls = call_adapter(
        "set of negative controls",
        lambda: run_negative_controls(
            lambda claim_id, records, reported, contract: checker.check(
                claim_id, records, reported, dict(contract)
            ),
            run.adapters.controls,
            run.contract,
        ),
    )
    results: dict[str, Any] = {
        "golden": [asdict(case) for case in golden],
        "controls": controls,
    }
    gate = can_promote(run.contract, audit, results, None, run.policy).failures
    failures = [failure for failure in gate if failure["code"] != "attestation_missing"]
    replayed = 0
    try:
        for record in _records(run):
            if record["verdict"] in DECISIVE:
                found = _replay(run, record)
                replayed += 1
                if found.status != "verified":
                    action = f"Make {record['digest']} replay: {found.detail}"
                    failures.append({"code": "replay_inconclusive", "next_action": action})
    except (BettongError, KeyboardInterrupt) as error:
        code = error.code if isinstance(error, BettongError) else "interrupted"
        if code not in NOT_JUDGED or not failures:
            raise
        # The error alone would look harmless, and hide the failures already found.
        failures.append(
            {
                "code": code,
                "next_action": "Not every record was replayed. Fix the other failures, then run it again.",
            }
        )
    results |= {"replay": replayed, "failures": failures}
    run._kept = {name: run.store.put_asset(results)}
    _stop_on(failures, "not_qualified", f"The asset {run._kept[name]} lists what to do for each.")
    return results


def _stop_on(failures: Sequence[Mapping[str, str]], code: str, next_action: str) -> None:
    if failures:
        codes = ", ".join(sorted({failure["code"] for failure in failures}))
        raise BlockedError(f"gates failed: {codes}", code=code, next_action=next_action)


def _golden_outcomes(run: Run, path: Path) -> dict[str, dict[str, str]]:
    """Return the verdict of every pair of regression.expected whose unit has a reported observation."""
    run.store.ingest_file(path)  # the reader is given files by hash
    sha256 = run.contract["regression"]["golden_sha256"]
    source = {"id": "golden", "url": public_url("local:golden"), "sha256": sha256}
    observations = _decode_file(run, sha256)
    units = _population(run, observations)
    expected = run.contract["regression"]["expected"]
    listed = {unit for outcomes in expected.values() for unit in outcomes}
    raise_problems(
        "golden file",
        (
            f"$[{at}]: a unit no claim lists"
            for at, item in enumerate(observations)
            if item["unit_ref"] not in listed
        ),
        code="unexpected_unit",
        next_action="Remove the unit from the golden file, or list it in regression.expected.",
    )
    verdicts: dict[str, dict[str, str]] = {}
    for claim_id, outcomes in sorted(expected.items()):
        for unit in sorted(outcomes):
            items = units.get(unit, [])
            if any(item["kind"] == "reported" for item in items):
                record = _check_unit(run, claim_id, items, {sha256: source})
                verdicts.setdefault(claim_id, {})[unit] = record["verdict"]
    return verdicts


def _replay(run: Run, record: Mapping[str, Any]) -> ReplayResult:
    """Replay a record with replay_evidence, and with the re-decider too when it decided the record or the
    contract's engine is lean or both.

    The record is verified only when both derive its verdict again. Raises BlockedError (second_method_missing)
    without a re-decider in Adapters, PreconditionError (redecider_missing) without its binary, ValidationError
    (verdict_mismatch) when it decides otherwise, and the errors of replay_evidence and the adapters.
    """
    replay, lean = run.adapters.replay, run.adapters.lean
    timeout = min(run.contract["solver"]["timeout_seconds"], _time_left(run))
    result = replay_evidence(
        record,
        solver=partial(_solve, run),
        adapter=replay and (lambda copy: call_adapter("replay", partial(replay, copy))),
        timeout_seconds=timeout,
    )
    needs_lean = run.contract["solver"]["independent"]["engine"] in ("lean", "both") or any(
        item["id"] == "method:lean" for item in record["subclaims"]
    )
    if result.status != "verified" or not needs_lean:
        return result
    if lean is None:
        raise _second_method_missing(["lean"])
    found = _with_verdict("lean", _redecide(run, lean, record))
    if found.verdict not in DECISIVE:
        return ReplayResult("inconclusive", found.verdict, f"re-decider: {found.detail or 'no verdict'}")
    if found.verdict != result.verdict:
        raise ValidationError(
            f"record says {result.verdict}, but the re-decider derived {found.verdict}",
            code="verdict_mismatch",
            next_action="Do not use this record. Rebuild the evidence from its source.",
        )
    return result


@_phase
def build_publication_candidate(run: Run) -> PhaseResult:
    """Build the manifest and its files from the evidence, and store the asset "manifest".

    A frozen or prospective contract needs qualification, and gives a candidate. An exploratory one needs only
    the audit, and gives a preliminary manifest, which can never be attested. The outputs also bind "claim",
    the claim digest, and "audit". Once the event is recorded, the store's candidate pointer names the
    manifest, preliminary ones too. Nothing is written outside the store: a preliminary manifest leaves it only
    in a replay kit.

    Raises PolicyDeniedError (preliminary_not_allowed), PreconditionError (correction_not_opened, when another
    edition is promoted and this one does not supersede it), and the errors of derive_publication,
    build_manifest, Store and every phase.
    """
    preliminary = run.contract["mode"] == "exploratory"
    if preliminary and not run.contract["publication"]["allow_preliminary"]:
        raise PolicyDeniedError(
            "the contract does not allow a preliminary manifest",
            code="preliminary_not_allowed",
            next_action="Freeze the contract, or set publication.allow_preliminary in a new version.",
        )
    columns = run.contract["publication"]["csv_columns"]
    fields, files = derive_publication(evidence_rows(_records(run)), columns, run.adapters.formatter)
    stored = {name: run.store.put_asset_bytes(data) for name, data in files.items()}
    manifest = _manifest(run, "preliminary" if preliminary else "candidate", fields, stored)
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


def _manifest(
    run: Run, status: str, fields: Mapping[str, str | None], files: Mapping[str, str]
) -> dict[str, Any]:
    superseded = _load(run, "supersedes")["claim_digest"] if "supersedes" in run.state.digests else None
    return build_manifest(
        contract=run.contract,
        status=status,
        fields=fields,
        sources=_load(run, "sources"),
        files=files,
        evidence=_records(run),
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


@_phase
def attest_publication(run: Run, *, golden_path: Path) -> PhaseResult:
    """Run every check again in the verifier's session, then sign the candidate's claim digest.

    Computed again, with this session's adapters: the audit from the evidence and the pairs the reader expects
    now, the replay of every decisive record, the golden regression, the negative controls, the independent
    recount from the raw files, and the manifest with its text, files, sources and predecessor. The operator's
    qualification is not used. Every raw file is hashed again. Stores the assets "verification" (as
    qualify_investigation's), "attestation", whose ledger_ref is the hash of the candidate's event, and
    "attested", the manifest with that status and attestation. independent_replicated is signed only when a
    recount ran. Not computed again: the observations and the checker's results, which rest on the operator.

    Raises PolicyDeniedError: same_session (this session acted in another role, or ran another phase) and
    exploratory_not_promotable. Raises BlockedError (not_qualified, with the asset kept,
    independent_adapter_missing, and formatter_missing when the manifest has text or a figure),
    ValidationError (candidate_mismatch, replication_mismatch), and the errors of qualify_investigation,
    validate_manifest and every phase.
    """
    if run.actor.session_id in _operating_sessions(run):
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
    _evaluate(run, "verification", golden_path)
    recounted = _recount(run, _records(run), _frame_pairs(run))
    _check_manifest(run, manifest)
    attestation = build_attestation(
        subject_digest=manifest["claim_digest"],
        actor=run.actor,
        statements=required_statements(run.contract) if recounted is None else STATEMENTS,
        ledger_ref=next(_proofs(run, "build_publication_candidate"))["hash"],
    )
    attested = {**manifest, "status": "attested", "attestation": digest_of(attestation)}
    validate_manifest(attested, contract=run.contract)
    outputs = {
        **run._kept,
        "attestation": run.store.put_asset(attestation),
        "attested": run.store.put_asset(attested),
    }
    return PhaseResult("attest_publication", outputs, {"attestation": attestation})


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
    text = any(manifest[name] is not None for name in FIELDS)
    if run.adapters.formatter is None and (text or len(manifest["files"]) > 1):  # evidence.csv needs none
        raise BlockedError(
            "the manifest has text or a figure, but no formatter is supplied to derive them again",
            code="formatter_missing",
            next_action="Supply Adapters.formatter, the one the candidate was built with, then run again.",
        )
    validate_manifest(
        manifest,
        contract=run.contract,
        evidence=_records(run),
        audit=_load(run, "audit"),
        formatter=run.adapters.formatter,
        read_file=lambda name: run.store.get_asset_bytes(manifest["files"][name]),
    )
    again = _manifest(run, "candidate", {name: manifest[name] for name in FIELDS}, manifest["files"])
    if manifest != again or manifest["claim_digest"] != run.state.digests["claim"]:
        raise ValidationError(
            "the candidate differs from a rebuild in its status, sources, predecessor or claim digest",
            code="candidate_mismatch",
            next_action="Run build_publication_candidate again, then have it attested.",
        )


@_phase
def promote_publication(run: Run, *, publication_dir: Path) -> PhaseResult:
    """Record the attested candidate as the current edition, then write it to publication_dir, which must exist.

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
    run._judged_on = run.ledger.head()  # read before anything is judged
    current = _current(run)
    run._aside = next(_proofs(run, "attest_publication"), None) is None
    if current and (run._aside or current["outputs"]["claim"] == run.state.digests["claim"]):
        edition = _edition(run, current)
    else:
        edition = _judged_edition(run)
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
        operator_session_ids=_operating_sessions(run, event["seq"]),
        statements=required_statements(run.contract),
    )
    if run.actor.role != "verifier" and run.actor.session_id == attestation["actor"]["session_id"]:
        raise PolicyDeniedError(
            "this session attested, and takes part in another role by promoting",
            code="same_session",
            next_action="Have a verifier run attest_publication again in a fresh session, one that does nothing "
            "else. This session took part in another role, so its attestation no longer counts.",
        )
    _require_no_doubt(run, event["seq"])
    audit, verification = _checked_audit(run), _load(run, "verification")
    failures = can_promote(run.contract, audit, verification, attestation, run.policy).failures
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
        if phase == "replay_evidence_record":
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
    old = _edition(run, next(event for event in _promotions(run) if event["outputs"]["claim"] == old_claim))
    old_digest, old_path = digest_of(old), path(old_claim, ".json")
    if latest in (digest, old_digest):
        _require_out(old_path, old_digest, "superseded_edition_missing")
        targets[old_path] = canonical_json_bytes(old)
    else:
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

    digest is the record's own digest, or its address in the store, which also finds records of earlier
    editions. data holds status, verdict and detail as in ReplayResult; an inconclusive replay is not an
    error, and the action of the event names the status. The event names the record's asset, also when the
    replay fails. When the re-decider decided the record, or the contract's engine is lean or both, it must derive
    the verdict again too.
    Raises BlockedError (second_method_missing), and the errors of Store.get_asset, replay_evidence, the solver,
    the re-decider, the replay adapter and every phase.
    """
    rows = _load(run, "evidence") if "evidence" in run.state.digests else []
    asset = next((row["asset"] for row in rows if row["evidence_digest"] == digest), digest)
    record = run.store.get_asset(asset)
    check_evidence(record)  # it may be any asset
    run._aside, run._kept = True, {"replayed": asset}
    result = _replay(run, record)
    run._action = f"replay {result.status}"
    data = {"status": result.status, "verdict": result.verdict.value, "detail": result.detail}
    return PhaseResult("replay_evidence_record", {"replayed": asset}, data)


@_phase
def open_correction(run: Run, *, reason: str) -> PhaseResult:
    """Start a new edition that supersedes the promoted one, under this contract or a newer version of it.

    Afterwards the state holds only "supersedes", the asset of the edition to replace, and what was spent.
    Run every phase from register_sources again. The edition stays as it is until promote_publication retires
    it, which also writes what is missing of it when its own promotion was cut short. reason is written to the
    ledger, as the event's action, so it must hold no data.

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
    run._action = f"correct: {reason}"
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
