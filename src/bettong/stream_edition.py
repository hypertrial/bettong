"""First private hourly edition. An external trust anchor is required for every rebuild."""

import hashlib
import os
import tempfile
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from bettong import stream_csv, stream_delivery, stream_kit, stream_plan, stream_transfer
from bettong.canonical import canonical_json_bytes, digest_of, sync_directory
from bettong.errors import BettongError, PreconditionError
from bettong.ledger import Actor, Ledger
from bettong.policy import Policy, _attestation_failures, _publication_policy, _regression_failures
from bettong.store import Store
from bettong.stream import _hash, _require

if TYPE_CHECKING:
    from bettong.pipeline import PhaseResult, Run

Row = dict[str, Any]


def prefix(store: Store, events: list[Row], *, create: bool) -> tuple[Ledger, str]:
    """Keep the exact checked verifier prefix available after the live ledger advances."""
    digest = hashlib.sha256()
    for event in events:
        digest.update(canonical_json_bytes(event) + b"\n")
    pin = digest.hexdigest()
    path = store.root / "assets" / (pin + ".jsonl")
    if create and not os.path.lexists(path):
        _require(store.put_pack(canonical_json_bytes(event) for event in events) == pin)
    ledger = Ledger(store._object("assets", pin + ".jsonl"))
    _require(store.get_pack(pin) == events and ledger.events() == events)
    return ledger, pin


def _gates(inputs: stream_kit._Inputs, policy: Policy, actor: Actor) -> None:
    """Reapply policy to the regression and findings bound to the fully checked subject."""
    receipt = inputs.receipt
    claim = inputs.manifest["claim"]
    audit = inputs.audit
    _require("attestation" in receipt and "evidence_csv" in claim)
    _require(
        actor.role == "operator"
        and actor.session_id != receipt["session"]
        and all(
            e["actor"]["role"] == "operator" or e["actor"]["session_id"] != actor.session_id
            for e in inputs.events
        )
    )
    declared, failures = _publication_policy(inputs.contract, policy)
    _require(
        declared is not None
        and not failures
        and not _attestation_failures(receipt["attestation"])
        and not _regression_failures(claim["regression"], inputs.contract)
        and audit["counts"]["processed"] == audit["counts"]["expected"] == receipt["recomputed"]
        and not audit["failures"]
        and not audit["restricted"]
        and not audit["restrictions"]
        and claim["supersedes"] is None
    )
    stream_plan.check_delivery(inputs.contract, claim)
    csv = claim["evidence_csv"]
    _require(
        type(csv) is dict
        and csv.keys() == {"sha256", "bytes"}
        and _hash(csv["sha256"])
        and type(csv["bytes"]) is int
        and 0 < csv["bytes"] < stream_transfer.MAX_BYTES
    )


@stream_kit._guard
def prepare(
    store: Store,
    ledger: Ledger,
    trust: stream_kit.Trust,
    *,
    contract: Row,
    policy: Policy,
    actor: Actor,
    example: Row,
    workers: int,
    deadline: float,
    reserve: Callable[[int], None],
    create: bool,
    scratch_parent: Path | None = None,
) -> Row:
    """Recompute all results from the verifier prefix. Never issue an event or write a pointer."""
    _require(0 < deadline - time.monotonic() <= 3600 and isinstance(trust, stream_kit.Trust))
    events = ledger.events()
    _require(events and events[-1]["hash"] == trust.verification)
    with Store(store.root, readonly=True) as reader:
        inputs = stream_kit._inputs(reader, ledger, trust, deadline)
        _require(
            inputs.events == events
            and canonical_json_bytes(inputs.contract) == canonical_json_bytes(contract)
            and canonical_json_bytes(inputs.audit["example"]) == canonical_json_bytes(example)
        )
        _gates(inputs, policy, actor)
        archived, pin = prefix(store, events, create=create)
        inventory = digest_of(stream_transfer.snapshot(inputs.files, deadline=deadline))
        with tempfile.TemporaryDirectory(dir=scratch_parent or store.root.parent) as scratch:
            report = stream_kit.replay(
                reader,
                archived,
                trust,
                Path(scratch),
                inventory=inventory,
                portable=False,
                workers=workers,
                deadline=deadline,
                reserve=reserve,
            )
        _require(
            report["recomputed"] == inputs.receipt["recomputed"]
            and report["claim"] == trust.claim
            and report["verification"] == trust.verification
            and ledger.events() == events
            and time.monotonic() < deadline
        )
        return {
            **inputs.manifest,
            "schema": "bettong.hourly-edition/1",
            "status": "promoted",
            "candidate": trust.candidate,
            "verification": trust.verification,
            "attestation": digest_of(inputs.receipt["attestation"]),
            "receipt": digest_of(inputs.receipt),
            "verifier_prefix": pin,
            "inventory": inventory,
        }


@dataclass(frozen=True)
class Request:
    """A private delivery under a caller-held joint resource reservation."""

    trust: stream_kit.Trust
    deadline: float
    reserve: Callable[[int], None]


def _destination(path: Path) -> str:
    parent, identity = stream_delivery._parent(path)
    return digest_of([str(parent), path.name, *identity])


def _staging(path: Path, identity: str) -> Path:
    return path.with_name(".bettong-private-" + identity)


def _release(store: Store, destination: Path, edition: Row, outputs: dict[str, str], deadline: float) -> None:
    """A committed event permits exactly one directory and one private pointer."""
    digest = outputs["edition"]
    stage = _staging(destination, digest)
    _require(
        destination != stage
        and _destination(destination) == outputs["destination"]
        and digest_of(edition) == digest
        and store.get_asset(digest) == edition
        and store.get_pointer("latest") is None
        and store.get_pointer("candidate") is None
    )
    current = store.get_pointer("stream_latest")
    _require(current is None or current == digest)
    if not os.path.lexists(destination):
        _require(current is None)
        stream_delivery.check(stage, edition, deadline=deadline)
        _require(_destination(destination) == outputs["destination"])
        stream_transfer._publish(stage, destination)
    _require(not os.path.lexists(stage))
    sync_directory(destination.parent)
    stream_delivery.check(destination, edition, deadline=deadline)
    _require(_destination(destination) == outputs["destination"] and time.monotonic() < deadline)
    if current is None:
        _require(store.get_pointer("stream_latest") is None)
        store.set_pointer(
            "stream_latest", digest, lambda saved: digest_of(saved) == digest and saved == edition
        )
    _require(store.get_pointer("stream_latest") == digest)


def _validate_live(run: "Run", deadline: float) -> Row:
    from bettong import pipeline, stream_readers

    _require(
        run.actor.role == "operator"
        and run.adapters.formatter is None
        and run.store.get_pointer("latest") is None
        and run.store.get_pointer("candidate") is None
        and time.monotonic() < deadline
    )
    pipeline._require_contract_identity(run)
    pipeline._check_second_identity(run)
    pipeline._check_sources_on_disk(run.folder, run.contract)
    pipeline._hash_sources(run)
    stream_readers.validate(run.contract, run.folder)
    facts = pipeline._worked_facts(run)
    _require(facts is not None and not pipeline._restrictions(run))
    assert facts is not None
    return facts


def _predecessor(run: "Run", trust: stream_kit.Trust, *, committed: bool) -> tuple[list[Row], Row]:
    from bettong import pipeline

    events = run.ledger.events()
    _require(events and run.state.ledger_head is not None)
    tail = events[:-1] if committed else events
    match = next((e for e in tail if e["hash"] == trust.verification), None)
    _require(match is not None)
    assert match is not None
    pins = {**match["inputs"], **match["outputs"]}
    _require(
        match["phase"] == "attest_publication"
        and match["status"] == "ok"
        and pins == {"contract": run.state.contract_content_sha256, **run.state.digests}
        and run.state.phase == "attest_publication"
        and run.state.ledger_head == {"seq": len(tail), "hash": tail[-1]["hash"]}
    )
    pipeline._require_no_doubt(run, match["seq"])
    retries(tail, match, pins)
    return events[: match["seq"]], match


def retries(tail: list[Row], match: Row, pins: Row) -> None:
    """The only permitted intervening events are failed, empty operator attempts."""
    for refusal in tail[match["seq"] :]:
        _require(
            refusal["phase"] == "promote_publication"
            and refusal["status"] == "failed"
            and refusal["inputs"] == pins
            and refusal["outputs"] == {}
            and refusal["engine"] == match["engine"]
            and refusal["investigation"] == match["investigation"]
            and refusal["actor"]["role"] == "operator"
            and refusal["actor"]["session_id"] != match["actor"]["session_id"]
            and (
                refusal["error"]["code"] in ("interrupted", "write_failed")
                or (
                    refusal["action"] == "check private hourly delivery"
                    and refusal["error"]["code"] == "stream_delivery_preflight"
                )
            )
        )


def _rebuild(run: "Run", request: Request, *, committed: bool) -> Row:
    _require(
        isinstance(request, Request)
        and isinstance(request.trust, stream_kit.Trust)
        and 0 < request.deadline - time.monotonic() <= 3600
        and callable(request.reserve)
    )
    events, _ = _predecessor(run, request.trust, committed=committed)
    example = _validate_live(run, request.deadline)
    # The replay index is bounded to a 16 MiB ledger and the JSON edition to 128 MiB.
    request.reserve((16 + 128 + 2) << 20)
    archived, _ = prefix(run.store, events, create=not committed)
    edition = prepare(
        run.store,
        archived,
        request.trust,
        contract=run.contract,
        policy=run.policy,
        actor=run.actor,
        example=example,
        workers=run.workers.count,
        deadline=request.deadline,
        reserve=request.reserve,
        create=False,
    )
    _require(len(canonical_json_bytes(edition)) <= 128 << 20)
    return edition


def stage(run: "Run", destination: Path, request: Request) -> "PhaseResult":
    """Run all checks and stage the exact private bytes before the expected-head event."""
    from bettong import pipeline

    run._action = "check private hourly delivery"
    try:
        target = _destination(destination)
        _require(
            not destination.is_relative_to(run.store.root)
            and not destination.name.startswith(".bettong-")
            and not os.path.lexists(destination)
            and run.adapters.formatter is None
        )
    except (OSError, BettongError):
        raise PreconditionError(
            "Private delivery requires an unused path under a private folder and built-in CSV.",
            code="stream_delivery_preflight",
            next_action="Choose a new absolute child outside the store, without a custom formatter.",
            retryable=True,
        ) from None
    run._action = "prepare private hourly edition"
    _require(
        run._judged_on == run.state.ledger_head == run.ledger.head()
        and run.store.get_pointer("stream_latest") is None
    )
    request = replace(request, deadline=min(request.deadline, time.monotonic() + pipeline._time_left(run)))
    edition = _rebuild(run, request, committed=False)
    digest = digest_of(edition)
    path = _staging(destination, digest)
    _require(path != destination and target == _destination(destination))
    stream_delivery.deliver(
        path,
        edition,
        stream_csv.pieces(run.store, run.contract, run.state.digests, deadline=request.deadline),
        deadline=request.deadline,
        reserve=request.reserve,
    )
    _require(
        _validate_live(run, request.deadline)
        == run.store.get_asset(run.state.digests["stream_audit"])["example"]
        and not os.path.lexists(destination)
        and target == _destination(destination)
        and run.ledger.head() == run._judged_on
    )
    if not os.path.lexists(run.store.root / "assets" / (digest + ".json")):
        _require(run.store.put_asset(edition) == digest)
    _require(run.store.get_asset(digest) == edition)
    outputs = {"edition": digest, "claim": request.trust.claim, "destination": target}

    def release() -> None:
        deadline = min(request.deadline, time.monotonic() + pipeline._time_left(run))
        _release(run.store, destination, edition, outputs, deadline)
        _require(time.monotonic() < deadline)

    run._then = release
    return pipeline.PhaseResult("promote_publication", outputs, {"manifest": edition})


@stream_kit._guard
def resume_delivery(run: "Run", destination: Path, request: Request, *, trusted_event: str) -> Row:
    """Recover after the single durable promotion event without issuing a second one.

    The operator supplies the exact promotion hash from the independently held
    ledger. A new investigation action cannot follow an unfinished commitment.
    """
    from bettong import pipeline, stream_plan

    run.store.require_writer()
    _require(not run._commit_pending and stream_plan.active(run.contract) and _hash(trusted_event))
    head = run.ledger.head()
    _require(head is not None and head["hash"] == trusted_event)
    assert head is not None
    event = run.ledger.events()[-1]
    outputs = event["outputs"]
    _require(
        event["hash"] == trusted_event
        and event["status"] == "ok"
        and event["phase"] == "promote_publication"
        and event["action"] == "prepare private hourly edition"
        and event["investigation"] == run.state.investigation
        and event["actor"]["role"] == run.actor.role == "operator"
        and outputs.keys() == {"edition", "claim", "delivery_checkpoint", "destination"}
        and outputs["destination"] == _destination(destination)
        and outputs["claim"] == request.trust.claim
        and event["inputs"] == {"contract": run.state.contract_content_sha256, **run.state.digests}
        and event["engine"] == pipeline.native.binding(run.contract).sha256
        and run.state.ledger_head == {"seq": head["seq"] - 1, "hash": event["prev_hash"]}
    )
    before = run.store.get_asset(outputs["delivery_checkpoint"])
    counters = before["counters"]
    _require(
        before == asdict(replace(run.state, counters=counters))
        and run.usage.to_dict() == run.state.counters
        and counters.keys() == run.state.counters.keys()
        and all(
            value <= run.state.counters[name]
            if name == "runtime_seconds"
            else value == run.state.counters[name]
            for name, value in counters.items()
        )
    )
    run._started = time.monotonic()
    run._commit_pending = True
    try:
        deadline = min(request.deadline, time.monotonic() + pipeline._time_left(run))
        edition = _rebuild(run, replace(request, deadline=deadline), committed=True)
        _require(
            digest_of(edition) == outputs["edition"]
            and event["actor"]["session_id"]
            != run.store.get_asset(run.state.digests["stream_verification"])["session"]
        )
        pipeline._time_left(run)
        with run.ledger.unchanged(head):
            _release(run.store, destination, edition, outputs, deadline)
            pipeline._time_left(run)
            _require(time.monotonic() < deadline)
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
