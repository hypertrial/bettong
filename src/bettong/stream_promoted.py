"""Offline checking of an externally identified, privately delivered first hourly edition."""

import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from bettong import stream, stream_delivery, stream_edition, stream_kit, stream_transfer
from bettong.canonical import canonical_json_bytes, digest_of
from bettong.ledger import Actor, Ledger, RunState
from bettong.policy import Policy, Usage
from bettong.schemas import validate_instance
from bettong.store import Store
from bettong.stream import _hash, _require

Row = dict[str, Any]


@dataclass(frozen=True)
class Trust:
    """Independent receipts. Never populate these fields from an untrusted transport."""

    subject: stream_kit.Trust
    edition: str
    promotion: str


@dataclass(frozen=True)
class _Checked:
    inputs: stream_kit._Inputs
    archived: Ledger
    files: dict[str, Path]
    edition: Row
    actor: Actor
    policy: Policy
    events: list[Row]


def _checked(
    store: Store,
    ledger: Ledger,
    trust: Trust,
    delivery: Path | None,
    deadline: float,
    *,
    archived: bool = False,
) -> _Checked:
    _require(
        store.readonly
        and isinstance(trust, Trust)
        and isinstance(trust.subject, stream_kit.Trust)
        and _hash(trust.edition)
        and _hash(trust.promotion)
        and 0 < deadline - time.monotonic() <= 3600
    )
    stream._private(store.root)
    stream._private(ledger.path.parent)
    ledger_digest = stream._digest(ledger.path, 16 << 20)
    _require(type(archived) is bool)
    if archived:
        _require(delivery is None and ledger.path == store._object("assets", ledger_digest + ".jsonl"))
    events = ledger.events()
    _require(len(events) > 1 and events[-1]["hash"] == trust.promotion)
    event = events[-1]
    verified = next((item for item in events[:-1] if item["hash"] == trust.subject.verification), None)
    _require(verified is not None)
    assert verified is not None
    pins = {**verified["inputs"], **verified["outputs"]}
    outputs = event["outputs"]
    _require(
        event["status"] == "ok"
        and event["phase"] == "promote_publication"
        and event["action"] == "prepare private hourly edition"
        and event["actor"]["role"] == "operator"
        and event["investigation"] == verified["investigation"]
        and event["engine"] == verified["engine"]
        and event["inputs"] == pins
        and event["error"] is None
        and outputs.keys() == {"edition", "claim", "delivery_checkpoint", "destination"}
        and outputs["edition"] == trust.edition
        and outputs["claim"] == trust.subject.claim
        and _hash(outputs["destination"])
        and _hash(outputs["delivery_checkpoint"])
    )
    stream_edition.retries(events[:-1], verified, pins)
    verifier_prefix, pin = stream_edition.prefix(store, events[: verified["seq"]], create=False)
    inputs = stream_kit._inputs(store, verifier_prefix, trust.subject, deadline)
    actor = Actor(**event["actor"])
    policy = Policy.from_contract(inputs.contract)
    stream_edition._gates(inputs, policy, actor)
    edition = store.get_asset(trust.edition)
    checkpoint = store.get_asset(outputs["delivery_checkpoint"])
    validate_instance("run-state", {"schema": "bettong.run-state/2", **checkpoint})
    _require(
        checkpoint.keys()
        == {"investigation", "contract_content_sha256", "phase", "digests", "counters", "ledger_head"}
        and checkpoint["investigation"] == event["investigation"]
        and checkpoint["contract_content_sha256"] == pins["contract"]
        and checkpoint["phase"] == "attest_publication"
        and checkpoint["digests"] == {k: v for k, v in pins.items() if k != "contract"}
        and checkpoint["ledger_head"] == {"seq": event["seq"] - 1, "hash": event["prev_hash"]}
        and edition["verifier_prefix"] == pin
        and edition["status"] == "promoted"
        and edition["inventory"] == digest_of(stream_transfer.snapshot(inputs.files, deadline=deadline))
    )
    Usage().charge(policy, **checkpoint["counters"])
    if delivery is not None:
        state = RunState.load(store._object("state", pins["contract"] + ".json"), ledger)
        _require(
            store.get_pointer("stream_latest") == trust.edition
            and store.get_pointer("latest") is None
            and state.phase == "promote_publication"
            and state.ledger_head == ledger.head()
            and state.investigation == event["investigation"]
            and state.contract_content_sha256 == pins["contract"]
            and state.digests == {**checkpoint["digests"], **outputs}
            and stream_edition._destination(delivery) == outputs["destination"]
        )
        Usage().charge(policy, **state.counters)
        _require(
            all(
                state.counters[k] >= v if k == "runtime_seconds" else state.counters[k] == v
                for k, v in checkpoint["counters"].items()
            )
        )
        stream_delivery.check(delivery, edition, deadline=deadline)
    elif not archived:
        _require(ledger.path == store.root / "ledger.jsonl")
    files = {
        **inputs.files,
        "ledger.jsonl": ledger.path,
        "assets/" + verifier_prefix.path.name: verifier_prefix.path,
    }
    for digest in (trust.edition, outputs["delivery_checkpoint"]):
        files["assets/" + digest + ".json"] = store._object("assets", digest + ".json")
    _require(
        ledger.events() == events
        and stream._digest(ledger.path, 16 << 20) == ledger_digest
        and time.monotonic() < deadline
    )
    return _Checked(inputs, verifier_prefix, files, edition, actor, policy, events)


def _check_projection(store: Store, checked: _Checked, deadline: float) -> None:
    """Reconstruct the omitted file before issuing an index or copying a kit."""
    from bettong import stream_csv, stream_plan

    inputs = checked.inputs
    if stream_plan.on_demand(inputs.contract):
        expected = checked.edition["claim"]["evidence_csv"]
        actual = stream_csv.descriptor(store, inputs.contract, inputs.pins, deadline=deadline)
        _require(actual == expected and time.monotonic() < deadline)


@stream_kit._guard
def index(store: Store, ledger: Ledger, trust: Trust, delivery: Path, *, deadline: float) -> str:
    """Issue an inventory only after private delivery and the final checkpoint are complete."""
    _require(delivery is not None)
    checked = _checked(store, ledger, trust, delivery, deadline)
    _check_projection(store, checked, deadline)
    result = digest_of(stream_transfer.snapshot(checked.files, deadline=deadline))
    _require(ledger.events() == checked.events)
    return result


@stream_kit._guard
def export(
    store: Store,
    ledger: Ledger,
    trust: Trust,
    delivery: Path,
    destination: Path,
    *,
    inventory: str,
    deadline: float,
    reserve: Callable[[int], None],
) -> None:
    """Export the authenticated evidence needed to regenerate the exact CSV disconnected."""
    _require(delivery is not None and _hash(inventory))
    stream._private(destination.parent)
    _require(not destination.is_relative_to(store.root) and not destination.is_relative_to(delivery))
    checked = _checked(store, ledger, trust, delivery, deadline)
    _check_projection(store, checked, deadline)
    with ledger.unchanged({"seq": len(checked.events), "hash": trust.promotion}):
        stream_transfer.export(
            checked.files, destination, trusted=inventory, deadline=deadline, reserve=reserve
        )


@stream_kit._guard
def replay(
    store: Store,
    ledger: Ledger,
    trust: Trust,
    work: Path,
    *,
    inventory: str,
    delivery: Path | None,
    workers: int,
    deadline: float,
    reserve: Callable[[int], None],
) -> Row:
    """Verify the complete delivered identity. A portable copy has no live delivery directory."""
    return _replay(
        store,
        ledger,
        trust,
        work,
        inventory=inventory,
        delivery=delivery,
        workers=workers,
        deadline=deadline,
        reserve=reserve,
    )[0]


def _replay(
    store: Store,
    ledger: Ledger,
    trust: Trust,
    work: Path,
    *,
    inventory: str,
    delivery: Path | None,
    workers: int,
    deadline: float,
    reserve: Callable[[int], None],
    archived: bool = False,
) -> tuple[Row, _Checked]:
    stream._private(work)
    _require(not any(work.iterdir()) and not work.is_relative_to(store.root) and _hash(inventory))
    _require(type(archived) is bool and (not archived or delivery is None))
    if delivery is None and not archived:
        stream_transfer.verify(store.root, trusted=inventory, deadline=deadline)
    checked = _checked(store, ledger, trust, delivery, deadline, archived=archived)
    _require(digest_of(stream_transfer.snapshot(checked.files, deadline=deadline)) == inventory)
    rebuilt = stream_edition.prepare(
        store,
        checked.archived,
        trust.subject,
        contract=checked.inputs.contract,
        policy=checked.policy,
        actor=checked.actor,
        example=checked.inputs.audit["example"],
        workers=workers,
        deadline=deadline,
        reserve=reserve,
        create=False,
        scratch_parent=work,
    )
    _require(
        digest_of(rebuilt) == trust.edition
        and canonical_json_bytes(rebuilt) == canonical_json_bytes(checked.edition)
        and ledger.events() == checked.events
        and not any(work.iterdir())
    )
    if delivery is None and not archived:
        stream_transfer.verify(store.root, trusted=inventory, deadline=deadline)
    else:
        again = _checked(store, ledger, trust, delivery, deadline, archived=archived)
        _require(digest_of(stream_transfer.snapshot(again.files, deadline=deadline)) == inventory)
    _require(time.monotonic() < deadline)
    audit = checked.inputs.audit
    return {
        "schema": "bettong.private-hourly-edition-replay/1",
        "claim": trust.subject.claim,
        "edition": trust.edition,
        "promotion": trust.promotion,
        "inventory": inventory,
        "verification": trust.subject.verification,
        "candidate": trust.subject.candidate,
        "engine": audit["engine"],
        "recomputed": audit["counts"]["processed"],
        "verdicts": audit["verdict_totals"],
        "reasons": audit["reasons"],
        "evidence_csv": rebuilt["claim"]["evidence_csv"],
        "portable": delivery is None and not archived,
        "unproven": 0,
        "unchecked": [
            "history",
            "session_identity",
            "source_fidelity",
            "reader_execution",
            "document_interpretation",
            "example_execution",
            "regression_execution",
            "independent_sample_execution",
            "lean_execution",
        ],
    }, checked


@stream_kit._guard
def consume_csv(
    store: Store,
    ledger: Ledger,
    trust: Trust,
    work: Path,
    *,
    inventory: str,
    delivery: Path | None,
    workers: int,
    deadline: float,
    reserve: Callable[[int], None],
    write: Callable[[bytes], int],
) -> Row:
    """Stream a private CSV to a trusted, bounded consumer after complete promoted replay.

    The consumer must acknowledge every byte, reserve its own storage and discard
    its provisional output on failure. Only the final receipt authorizes use.
    This operation does not publish any files or update any investigation state.
    """
    import hashlib

    from bettong import stream_csv, stream_plan

    _require(callable(write))
    report, checked = _replay(
        store,
        ledger,
        trust,
        work,
        inventory=inventory,
        delivery=delivery,
        workers=workers,
        deadline=deadline,
        reserve=reserve,
    )
    contract = checked.inputs.contract
    _require(stream_plan.on_demand(contract))
    stream_plan.check_delivery(contract, checked.edition["claim"])
    expected = dict(report["evidence_csv"])
    _require(expected == checked.edition["claim"]["evidence_csv"])
    total = 0
    digest = hashlib.sha256()
    for piece in stream_csv.pieces(store, contract, checked.inputs.pins, deadline=deadline):
        _require(type(piece) is bytes)
        total += len(piece)
        _require(total <= expected["bytes"] and time.monotonic() < deadline)
        digest.update(piece)
        used = write(piece)
        _require(type(used) is int and used == len(piece))
    _require({"bytes": total, "sha256": digest.hexdigest()} == expected)
    if delivery is None:
        stream_transfer.verify(store.root, trusted=inventory, deadline=deadline)
    else:
        again = _checked(store, ledger, trust, delivery, deadline)
        _require(digest_of(stream_transfer.snapshot(again.files, deadline=deadline)) == inventory)
    _require(ledger.events() == checked.events and time.monotonic() < deadline)
    return {
        "schema": "bettong.private-hourly-csv/1",
        "edition": trust.edition,
        "claim": trust.subject.claim,
        "inventory": inventory,
        "evidence_csv": expected,
    }
