"""Durable private promotion of an independently attested synthetic hourly correction."""

import errno
import os
import tempfile
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from bettong import stream_corrected_kit as paired_kit
from bettong import (
    stream_csv,
    stream_delivery,
    stream_edition,
    stream_kit,
    stream_lifecycle,
    stream_plan,
    stream_promoted,
    stream_readers,
    stream_replacement_release,
    stream_transfer,
)
from bettong.canonical import canonical_json_bytes, digest_of
from bettong.errors import BettongError, PolicyDeniedError, PreconditionError
from bettong.ledger import Actor, Ledger, RunState
from bettong.policy import Policy, Usage, _attestation_failures, _publication_policy, _regression_failures
from bettong.store import Store
from bettong.stream import _hash, _require

if TYPE_CHECKING:
    from bettong.pipeline import PhaseResult, Run

type Row = dict[str, Any]
_ACTION = "prepare private hourly replacement"


@dataclass(frozen=True)
class Request:
    paired: paired_kit.Trust
    inventory: str
    previous_delivery: Path
    head: str
    deadline: float
    reserve: Callable[[int], None]


def _operator(events: list[Row], actor: Actor) -> None:
    _require(
        actor.role == "operator"
        and all(
            e["actor"]["role"] == "operator" or e["actor"]["session_id"] != actor.session_id for e in events
        )
    )


def _prefix(events: list[Row], paired: paired_kit.Trust) -> list[Row]:
    _require(isinstance(paired, paired_kit.Trust) and isinstance(paired.subject, stream_kit.Trust))
    matches = [e for e in events if e["hash"] == paired.subject.verification]
    _require(len(matches) == 1)
    event = matches[0]
    _require(
        event["phase"] == "attest_publication"
        and event["status"] == "ok"
        and event["inputs"]["claim"] == paired.subject.claim
        and event["actor"]["role"] == "verifier"
    )
    return events[: event["seq"]]


def _charges(
    store: Store, events: list[Row], verified: Row, policy: Policy, *, inventory: str, committed: bool
) -> RunState:
    """Accept only exact charged attempts against the unchanged successful attestation."""
    inputs = {**verified["inputs"], **verified["outputs"]}
    digests = {k: v for k, v in inputs.items() if k != "contract"}
    _require(_hash(inventory))
    first = store.get_asset(verified["outputs"]["attest_publication_charge"])
    last = Usage.from_dict(first["counters"]).to_dict()
    suffix = events[verified["seq"] :]
    _require(not committed or suffix)
    for event in suffix:
        ok = committed and event == suffix[-1]
        key = "delivery_checkpoint" if ok else "promote_publication_charge"
        _operator(events, Actor(**event["actor"]))
        _require(
            event["phase"] == "promote_publication"
            and event["inputs"] == {**inputs, "paired_inventory": inventory}
            and event["engine"] == verified["engine"]
            and event["investigation"] == verified["investigation"]
            and event["status"] == ("ok" if ok else "failed")
            and event["outputs"].keys() == ({key, "edition", "claim", "destination"} if ok else {key})
            and all(_hash(pin) for pin in event["outputs"].values())
        )
        if ok:
            _require(
                event["action"] == _ACTION
                and event["error"] is None
                and event["outputs"]["claim"] == inputs["claim"]
            )
        else:
            _require(
                event["error"]["code"]
                in ("interrupted", "write_failed", "store_cap_exceeded", "stream_delivery_preflight")
            )
        saved = store.get_asset(event["outputs"][key])
        counters = Usage.from_dict(saved["counters"]).to_dict()
        _require(
            all(counters[k] >= v if k == "runtime_seconds" else counters[k] == v for k, v in last.items())
        )
        before = RunState(
            verified["investigation"],
            inputs["contract"],
            "attest_publication",
            digests,
            counters,
            {"seq": event["seq"] - 1, "hash": event["prev_hash"]},
        )
        _require(canonical_json_bytes(asdict(before)) == canonical_json_bytes(saved))
        last = counters
    Usage().charge(policy, **last)
    tail = events[-2] if committed else events[-1]
    return RunState(
        verified["investigation"],
        inputs["contract"],
        "attest_publication",
        digests,
        last,
        {"seq": tail["seq"], "hash": tail["hash"]},
    )


def _manifest(
    data: paired_kit._Inputs, paired: paired_kit.Trust, inventory: str, pin: str, policy: Policy
) -> Row:
    receipt, claim, audit = data.receipt, data.manifest["claim"], data.audit
    declared, failures = _publication_policy(data.contract, policy)
    _require(
        declared is not None
        and not failures
        and not _attestation_failures(receipt["attestation"])
        and not _regression_failures(claim["regression"], data.contract)
        and audit["counts"]["processed"] == audit["counts"]["expected"] == receipt["recomputed"]
        and not audit["failures"]
        and not audit["restricted"]
        and not audit["restrictions"]
        and claim["supersedes"] == paired.previous.subject.claim
        and data.pins["supersedes"] == paired.previous.edition
        and receipt["claim"] == paired.subject.claim
        and data.manifest["claim_digest"] == paired.subject.claim
        and receipt["evidence_csv"] == claim["evidence_csv"]
    )
    stream_plan.check_delivery(data.contract, claim)
    return {
        **data.manifest,
        "schema": "bettong.hourly-corrected-edition/1",
        "status": "promoted",
        "candidate": paired.subject.candidate,
        "verification": paired.subject.verification,
        "attestation": digest_of(receipt["attestation"]),
        "receipt": digest_of(receipt),
        "inventory": inventory,
        "verifier_prefix": pin,
        "predecessor": {**asdict(paired.previous), "inventory": paired.previous_inventory},
    }


@stream_kit._guard
def validate_event(
    store: Store,
    events: list[Row],
    paired: paired_kit.Trust,
    inventory: str,
    edition: str,
    promotion: str,
    deadline: float,
) -> tuple[Ledger, paired_kit._Inputs, Row]:
    """Validate the verified promotion ledger and manifest. The caller must still replay both editions."""
    _require(
        store.readonly
        and events
        and 0 < deadline - time.monotonic() <= 3600
        and all(_hash(h) for h in (inventory, edition, promotion))
        and events[-1]["hash"] == promotion
        and events[-1]["outputs"]["edition"] == edition
    )
    prefix = _prefix(events, paired)
    archived, pin = stream_edition.prefix(store, prefix, create=False)
    data = paired_kit._inputs(store, archived, paired, deadline)
    policy = Policy.from_contract(data.contract)
    _charges(store, events, prefix[-1], policy, inventory=inventory, committed=True)
    manifest = _manifest(data, paired, inventory, pin, policy)
    _require(
        digest_of(manifest) == edition
        and canonical_json_bytes(manifest) == canonical_json_bytes(store.get_asset(edition))
        and digest_of(stream_transfer.snapshot(data.files, deadline=deadline)) == inventory
        and time.monotonic() < deadline
    )
    return archived, data, manifest


def _destination(events: list[Row], request: Request) -> str:
    prior = next((e for e in events if e["hash"] == request.paired.previous.promotion), None)
    _require(prior is not None)
    assert prior is not None
    _require(
        prior["outputs"]["edition"] == request.paired.previous.edition
        and stream_edition._destination(request.previous_delivery) == prior["outputs"]["destination"]
    )
    return str(prior["outputs"]["destination"])


def _live(run: "Run", request: Request, events: list[Row]) -> Row:
    from bettong import pipeline

    pipeline._require_contract_identity(run)
    pipeline._check_second_identity(run)
    pipeline._check_sources_on_disk(run.folder, run.contract)
    stream_readers.validate(run.contract, run.folder)
    _destination(events, request)
    stream_delivery.check(
        request.previous_delivery,
        run.store.get_asset(request.paired.previous.edition),
        deadline=request.deadline,
    )
    sources = stream_lifecycle.source_map(run.contract, run.store, run.state.digests)
    _require(sources and set(sources) == {s["sha256"] for s in pipeline._load(run, "sources")})
    for source in sources.values():
        source.check(run.store, request.deadline)
    facts = pipeline._worked_facts(run)
    _require(facts is not None and not pipeline._restrictions(run) and time.monotonic() < request.deadline)
    assert facts is not None
    return facts


@stream_kit._guard
def preflight(run: "Run", request: Request, *, committed: bool = False) -> None:
    run.store.require_writer()
    _require(
        isinstance(request, Request)
        and isinstance(request.paired, paired_kit.Trust)
        and isinstance(request.paired.previous, stream_promoted.Trust)
        and isinstance(request.paired.previous.subject, stream_kit.Trust)
        and _hash(request.inventory)
        and _hash(request.head)
        and callable(request.reserve)
        and isinstance(request.previous_delivery, Path)
        and request.previous_delivery.is_absolute()
        and 0 < request.deadline - time.monotonic() <= 3600
        and stream_plan.delta_mode(run.contract)
        and run.adapters.formatter is None
        and run.store.max_total_bytes is not None
        and run.store.get_pointer("candidate") is None
        and run.store.get_pointer("latest") is None
        and run.state.counters == run.usage.to_dict()
    )
    events = run.ledger.events()
    _require(events and (events[-2] if committed else events[-1])["hash"] == request.head)
    _operator(events, run.actor)
    prefix = _prefix(events, request.paired)
    receipt = run.store.get_asset(prefix[-1]["outputs"]["stream_verification"])
    prior_subject = run.store.get_asset(prefix[-1]["inputs"]["stream_history"])["predecessor"]["subject"]
    _require(
        receipt["ledger_ref"] == request.paired.subject.candidate
        and prior_subject["inventory"] == request.paired.previous_inventory
        and all(prior_subject[k] == v for k, v in asdict(request.paired.previous.subject).items())
    )
    prior = request.paired.previous.edition
    pointer = run.store.get_pointer("stream_latest")
    _require(pointer == prior or (committed and pointer == events[-1]["outputs"]["edition"]))
    _require(prior == run.state.digests["supersedes"])
    state = _charges(
        run.store, events, prefix[-1], run.policy, inventory=request.inventory, committed=committed
    )
    _require(
        all(
            run.state.counters[k] >= v if k == "runtime_seconds" else run.state.counters[k] == v
            for k, v in state.counters.items()
        )
        and run.state == replace(state, counters=run.state.counters)
    )
    _destination(events, request)
    # Before the first attempt the current ledger is the exact verifier prefix.
    # A bad external pin must not consume that attestation with a failed judgement.
    # Every subsequent attempt must match that same validated pin in _charges.
    if len(events) == len(prefix):
        with Store(run.store.root, readonly=True) as reader:
            _require(
                paired_kit.index(reader, run.ledger, request.paired, deadline=request.deadline)
                == request.inventory
            )


def _reserve(request: Request, size: int) -> None:
    try:
        request.reserve(size)
    except OSError:
        raise PolicyDeniedError(
            "Correction scratch unavailable.", code="store_cap_exceeded", retryable=True
        ) from None


def _replay(run: "Run", request: Request, archived: Ledger) -> None:
    with (
        Store(run.store.root, readonly=True) as reader,
        tempfile.TemporaryDirectory(dir=run.store.root.parent) as temp,
    ):
        result = paired_kit.replay(
            reader,
            archived,
            request.paired,
            Path(temp),
            inventory=request.inventory,
            portable=False,
            workers=min(8, run.workers.count),
            deadline=request.deadline,
            reserve=lambda n: _reserve(request, n),
        )
        _require(
            result["unproven"] == 0
            and result["claim"] == request.paired.subject.claim
            and result["predecessor"]["edition"] == request.paired.previous.edition
        )


def _release(
    run: "Run", request: Request, events: list[Row], destination: Path, edition: Row, outputs: dict[str, str]
) -> None:
    stream_replacement_release.release(
        run.store,
        destination,
        edition,
        outputs,
        request.deadline,
        previous=request.paired.previous.edition,
        previous_delivery=request.previous_delivery,
        previous_destination=_destination(events, request),
    )


@contextmanager
def _delivery_space() -> Iterator[None]:
    """Report only actual exhaustion of the delivery volume as retryable."""
    try:
        yield
    except OSError as error:
        if error.errno not in (errno.ENOSPC, errno.EDQUOT):
            raise
        raise PolicyDeniedError(
            "Private delivery storage exhausted.", code="store_cap_exceeded", retryable=True
        ) from None


@stream_kit._guard
def stage(run: "Run", destination: Path, request: Request) -> "PhaseResult":
    from bettong import pipeline

    events = run.ledger.events()
    prefix = _prefix(events, request.paired)
    _require(run._judged_on == run.ledger.head() == run.state.ledger_head)
    request = replace(request, deadline=min(request.deadline, time.monotonic() + pipeline._time_left(run)))
    try:
        target = stream_edition._destination(destination)
        protected = {stream_transfer._identity(p) for p in (run.store.root, request.previous_delivery)}
        _require(all(stream_transfer._identity(p) not in protected for p in destination.parents))
        _require(
            not os.path.lexists(destination)
            and not destination.name.startswith(".bettong-")
            and not destination.is_relative_to(run.store.root)
            and not destination.is_relative_to(request.previous_delivery)
        )
    except (OSError, BettongError):
        raise PreconditionError(
            "Private replacement requires an unused destination.",
            code="stream_delivery_preflight",
            retryable=True,
        ) from None
    run._action = _ACTION
    example = _live(run, request, events)
    _reserve(request, 146 << 20)
    archived, pin = stream_edition.prefix(run.store, prefix, create=True)
    with Store(run.store.root, readonly=True) as reader:
        data = paired_kit._inputs(reader, archived, request.paired, request.deadline)
        _require(data.contract == run.contract and data.audit["example"] == example)
        edition = _manifest(data, request.paired, request.inventory, pin, run.policy)
    _require(len(canonical_json_bytes(edition)) <= 128 << 20)
    _replay(run, request, archived)
    digest = digest_of(edition)
    staging = stream_edition._staging(destination, digest)
    _require(staging != request.previous_delivery and stream_edition._destination(destination) == target)
    with _delivery_space(), tempfile.TemporaryDirectory(dir=run.store.root.parent) as scratch:
        stream_delivery.deliver(
            staging,
            edition,
            stream_csv.pieces(
                run.store,
                run.contract,
                data.pins,
                deadline=request.deadline,
                work=Path(scratch),
                reserve=lambda n: _reserve(request, n),
            ),
            deadline=request.deadline,
            reserve=lambda n: _reserve(request, n),
        )
    _require(
        _live(run, request, events) == example
        and run.ledger.events() == events
        and digest_of(stream_transfer.snapshot(data.files, deadline=request.deadline)) == request.inventory
        and not os.path.lexists(destination)
        and stream_edition._destination(destination) == target
    )
    with _delivery_space():
        _require(run.store.put_asset(edition) == digest)
    outputs = {"edition": digest, "claim": request.paired.subject.claim, "destination": target}

    def release() -> None:
        _release(run, request, events, destination, edition, outputs)

    run._then = release
    return pipeline.PhaseResult("promote_publication", outputs, {"manifest": edition})


@stream_kit._guard
def resume_delivery(run: "Run", destination: Path, request: Request, *, trusted_event: str) -> Row:
    """Complete a single synced promotion after authenticating and replaying both editions."""
    from bettong import pipeline

    head = run.ledger.head()
    _require(not run._commit_pending and _hash(trusted_event) and head and head["hash"] == trusted_event)
    assert head is not None
    events = run.ledger.events()
    event = events[-1]
    outputs = event["outputs"]
    _require(
        event["hash"] == trusted_event
        and event["actor"] == asdict(run.actor)
        and event["status"] == "ok"
        and event["phase"] == "promote_publication"
        and outputs["destination"] == stream_edition._destination(destination)
    )
    preflight(run, request, committed=True)
    run._started = time.monotonic()
    run._commit_pending = True
    try:
        request = replace(
            request, deadline=min(request.deadline, time.monotonic() + pipeline._time_left(run))
        )
        with Store(run.store.root, readonly=True) as reader:
            archived, data, edition = validate_event(
                reader,
                events,
                request.paired,
                request.inventory,
                outputs["edition"],
                trusted_event,
                request.deadline,
            )
        _require(data.contract == run.contract and data.audit["example"] == _live(run, request, events))
        _replay(run, request, archived)
        _require(data.audit["example"] == _live(run, request, events))
        with run.ledger.unchanged(head):
            pipeline._time_left(run)
            _release(run, request, events, destination, edition, outputs)
            pipeline._time_left(run)
            _require(time.monotonic() < request.deadline)
    finally:
        pipeline._charge_runtime(run)
        run.state = replace(run.state, counters=run.usage.to_dict())
        run.state.save(run.state_path)
    with run.ledger.unchanged(head):
        state = replace(
            run.state, ledger_head=head, phase="promote_publication", digests={**run.state.digests, **outputs}
        )
        state.save(run.state_path)
        run.state = state
        run._commit_pending = False
    return edition


@stream_kit._guard
def resume_failure(run: "Run", request: Request, *, trusted_event: str) -> None:
    """Reconcile only a charged failed attempt that was synced before a state-write interruption."""
    run.store.require_writer()
    events = run.ledger.events()
    event = events[-1]
    _require(
        not run._commit_pending
        and _hash(trusted_event)
        and event["hash"] == trusted_event
        and event["status"] == "failed"
        and event["phase"] == "promote_publication"
        and event["actor"] == asdict(run.actor)
        and event["prev_hash"] == request.head
        and run.state.ledger_head == {"seq": len(events) - 1, "hash": request.head}
        and run.store.get_asset(event["outputs"]["promote_publication_charge"]) == asdict(run.state)
    )
    head = {"seq": len(events), "hash": trusted_event}
    with run.ledger.unchanged(head):
        old = run.state
        run.state = replace(old, ledger_head=head)
        try:
            preflight(run, replace(request, head=trusted_event))
            run.state.save(run.state_path)
        except BaseException:
            run.state = old
            raise
