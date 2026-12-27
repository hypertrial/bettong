"""Private replay and transport of an externally identified corrected edition."""

import hashlib
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from bettong import stream, stream_corrected_kit, stream_delivery, stream_edition, stream_kit, stream_transfer
from bettong.canonical import digest_of
from bettong.ledger import Ledger, RunState
from bettong.policy import Policy, Usage
from bettong.store import Store
from bettong.stream import _hash, _require


@dataclass(frozen=True)
class Trust:
    """Independent paired verifier inventory and promoted-edition receipts."""

    paired: stream_corrected_kit.Trust
    inventory: str
    edition: str
    promotion: str


@dataclass(frozen=True)
class _Checked:
    archived: Ledger
    inputs: stream_corrected_kit._Inputs
    files: dict[str, Path]
    edition: dict[str, Any]
    events: list[dict[str, Any]]


def _checked(store: Store, ledger: Ledger, trust: Trust, delivery: Path | None, deadline: float) -> _Checked:
    from bettong import stream_replacement

    _require(
        store.readonly
        and isinstance(trust, Trust)
        and isinstance(trust.paired, stream_corrected_kit.Trust)
        and all(_hash(value) for value in (trust.inventory, trust.edition, trust.promotion))
        and 0 < deadline - time.monotonic() <= 3600
    )
    stream._private(store.root)
    stream._private(ledger.path.parent)
    ledger_digest = stream._digest(ledger.path, 16 << 20)
    events = ledger.events()
    _require(events and events[-1]["hash"] == trust.promotion)
    archived, inputs, edition = stream_replacement.validate_event(
        store, events, trust.paired, trust.inventory, trust.edition, trust.promotion, deadline
    )
    _require(digest_of(stream_transfer.snapshot(inputs.files, deadline=deadline)) == trust.inventory)
    event = events[-1]
    outputs = event["outputs"]
    if delivery is not None:
        checkpoint = store.get_asset(outputs["delivery_checkpoint"])
        state = RunState.load(store._object("state", inputs.contract["content_sha256"] + ".json"), ledger)
        _require(
            store.get_pointer("stream_latest") == trust.edition
            and store.get_pointer("latest") is None
            and store.get_pointer("candidate") is None
            and state.phase == "promote_publication"
            and state.ledger_head == ledger.head()
            and state.investigation == event["investigation"]
            and state.contract_content_sha256 == inputs.contract["content_sha256"]
            and state.digests == {**checkpoint["digests"], **outputs}
            and stream_edition._destination(delivery) == outputs["destination"]
            and all(
                state.counters[k] >= v if k == "runtime_seconds" else state.counters[k] == v
                for k, v in checkpoint["counters"].items()
            )
        )
        Usage().charge(Policy.from_contract(inputs.contract), **state.counters)
        stream_delivery.check(delivery, edition, deadline=deadline)
    else:
        _require(ledger.path == store.root / "ledger.jsonl")
    files = {**inputs.files, "ledger.jsonl": ledger.path}
    prefix_name = "assets/" + archived.path.name
    _require(prefix_name not in files or files[prefix_name] == archived.path)
    files[prefix_name] = archived.path
    for sha in (trust.edition, outputs["delivery_checkpoint"]):
        _require(_hash(sha))
        name = "assets/" + sha + ".json"
        path = store._object("assets", sha + ".json")
        _require(name not in files or files[name] == path)
        files[name] = path
    for event in events:
        _require(time.monotonic() < deadline)
        if event["phase"] == "promote_publication" and "promote_publication_charge" in event["outputs"]:
            sha = event["outputs"]["promote_publication_charge"]
            _require(_hash(sha))
            name = "assets/" + sha + ".json"
            path = store._object("assets", sha + ".json")
            _require(name not in files or files[name] == path)
            files[name] = path
    _require(
        ledger.events() == events
        and stream._digest(ledger.path, 16 << 20) == ledger_digest
        and time.monotonic() < deadline
    )
    return _Checked(archived, inputs, files, edition, events)


@stream_kit._guard
def index(store: Store, ledger: Ledger, trust: Trust, delivery: Path, *, deadline: float) -> str:
    """Identify the exact independently trusted replacement inventory."""
    _require(delivery is not None)
    checked = _checked(store, ledger, trust, delivery, deadline)
    inventory = digest_of(stream_transfer.snapshot(checked.files, deadline=deadline))
    _require(ledger.events() == checked.events and time.monotonic() < deadline)
    return inventory


def _exclude_protected_destinations(
    destination: Path,
    store: Store,
    delivery: Path,
    previous_delivery: Path,
    events: list[dict[str, Any]],
    trust: Trust,
    deadline: float,
) -> None:
    matches = [event for event in events if event["hash"] == trust.paired.previous.promotion]
    _require(len(matches) == 1)
    previous = matches[0]
    _require(
        previous["phase"] == "promote_publication"
        and previous["status"] == "ok"
        and previous["outputs"]["edition"] == trust.paired.previous.edition
        and stream_edition._destination(previous_delivery) == previous["outputs"]["destination"]
    )
    identities = set()
    for path in (store.root, delivery, previous_delivery):
        stream._private(path)
        identities.add(stream_transfer._identity(path))
    for ancestor in destination.parents:
        _require(time.monotonic() < deadline)
        info = ancestor.stat()
        _require((info.st_dev, info.st_ino) not in identities)


@stream_kit._guard
def export(
    store: Store,
    ledger: Ledger,
    trust: Trust,
    delivery: Path,
    destination: Path,
    *,
    previous_delivery: Path,
    inventory: str,
    deadline: float,
    reserve: Callable[[int], None],
) -> None:
    """Export the complete private replacement inventory under external trust."""
    _require(delivery is not None and _hash(inventory) and callable(reserve))
    stream._private(destination.parent)
    _require(not destination.is_relative_to(store.root) and not destination.is_relative_to(delivery))
    checked = _checked(store, ledger, trust, delivery, deadline)
    _exclude_protected_destinations(
        destination, store, delivery, previous_delivery, checked.events, trust, deadline
    )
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
) -> dict[str, Any]:
    """Recompute both editions and validate the private corrected promotion."""
    _require(_hash(inventory) and callable(reserve) and type(workers) is int and 1 <= workers <= 8)
    stream._private(work)
    _require(not any(work.iterdir()) and not work.is_relative_to(store.root))
    if delivery is None:
        stream_transfer.verify(store.root, trusted=inventory, deadline=deadline)
    checked = _checked(store, ledger, trust, delivery, deadline)
    _require(digest_of(stream_transfer.snapshot(checked.files, deadline=deadline)) == inventory)
    report = stream_corrected_kit.replay(
        store,
        checked.archived,
        trust.paired,
        work,
        inventory=trust.inventory,
        portable=False,
        workers=workers,
        deadline=deadline,
        reserve=reserve,
    )
    _require(report["evidence_csv"] == checked.edition["claim"]["evidence_csv"])
    if delivery is None:
        stream_transfer.verify(store.root, trusted=inventory, deadline=deadline)
    else:
        again = _checked(store, ledger, trust, delivery, deadline)
        _require(digest_of(stream_transfer.snapshot(again.files, deadline=deadline)) == inventory)
    _require(ledger.events() == checked.events and not any(work.iterdir()) and time.monotonic() < deadline)
    _require("corrected_publication" in report["unchecked"])
    return {
        **report,
        "schema": "bettong.private-hourly-replacement-replay/1",
        "edition": trust.edition,
        "promotion": trust.promotion,
        "inventory": inventory,
        "portable": delivery is None,
        "unchecked": [item for item in report["unchecked"] if item != "corrected_publication"],
    }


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
) -> dict[str, Any]:
    """Write provisional CSV bytes; discard them unless the final receipt validates."""
    _require(callable(write))
    report = replay(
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
    checked = _checked(store, ledger, trust, delivery, deadline)
    _require(digest_of(stream_transfer.snapshot(checked.files, deadline=deadline)) == inventory)
    from bettong import stream_csv

    expected = report["evidence_csv"]
    digest = hashlib.sha256()
    total = 0
    for piece in stream_csv.pieces(
        store, checked.inputs.contract, checked.inputs.pins, deadline=deadline, work=work, reserve=reserve
    ):
        _require(type(piece) is bytes and time.monotonic() < deadline)
        total += len(piece)
        _require(total <= expected["bytes"])
        digest.update(piece)
        used = write(piece)
        _require(type(used) is int and used == len(piece))
    _require(expected == {"bytes": total, "sha256": digest.hexdigest()})
    if delivery is None:
        stream_transfer.verify(store.root, trusted=inventory, deadline=deadline)
    else:
        again = _checked(store, ledger, trust, delivery, deadline)
        _require(digest_of(stream_transfer.snapshot(again.files, deadline=deadline)) == inventory)
    _require(ledger.events() == checked.events and not any(work.iterdir()) and time.monotonic() < deadline)
    return {
        "schema": "bettong.private-hourly-replacement-csv/1",
        "claim": trust.paired.subject.claim,
        "edition": trust.edition,
        "promotion": trust.promotion,
        "inventory": inventory,
        "evidence_csv": expected,
    }
