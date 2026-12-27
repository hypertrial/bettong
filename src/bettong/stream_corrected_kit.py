"""Paired offline replay of a private corrected verifier prefix. No promotion authority."""

import tempfile
import time
from collections.abc import Callable
from contextlib import closing
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from bettong import (
    findings,
    stream,
    stream_audit,
    stream_corrected,
    stream_corrected_files,
    stream_edition,
    stream_followup,
    stream_kit,
    stream_plan,
    stream_promoted,
    stream_selection,
    stream_successor,
    stream_transfer,
)
from bettong.canonical import canonical_json_bytes, digest_of
from bettong.ledger import Ledger
from bettong.policy import Policy, Usage
from bettong.store import Store
from bettong.stream import _hash, _require

type Row = dict[str, Any]


@dataclass(frozen=True)
class Trust:
    """Independent digests for the delivered predecessor and the corrected attestation."""

    previous: stream_promoted.Trust
    previous_inventory: str
    subject: stream_kit.Trust


@dataclass(frozen=True)
class _Inputs:
    files: dict[str, Path]
    events: list[Row]
    contract: Row
    pins: dict[str, str]
    manifest: Row
    receipt: Row
    audit: Row
    comparison: str
    previous_audit: Row


def _inputs(store: Store, ledger: Ledger, trust: Trust, deadline: float) -> _Inputs:
    _require(
        store.readonly
        and 0 < deadline - time.monotonic() <= 3600
        and isinstance(trust, Trust)
        and isinstance(trust.subject, stream_kit.Trust)
        and isinstance(trust.previous, stream_promoted.Trust)
        and isinstance(trust.previous.subject, stream_kit.Trust)
        and all(
            _hash(x)
            for x in (
                *asdict(trust.subject).values(),
                *asdict(trust.previous.subject).values(),
                trust.previous.edition,
                trust.previous.promotion,
                trust.previous_inventory,
            )
        )
    )
    stream._private(store.root)
    stream._private(ledger.path.parent)
    _require(not ledger.path.lstat().st_mode & 0o077)
    stream._digest(ledger.path, 16 << 20)
    events = ledger.events()
    _require(len(events) >= 3)
    last = events[-1]
    _require(
        last["hash"] == trust.subject.verification
        and last["phase"] == "attest_publication"
        and last["status"] == "ok"
        and last["action"] == "verify corrected hourly evidence"
        and last["actor"]["role"] == "verifier"
        and last["inputs"]["claim"] == trust.subject.claim
        and last["inputs"]["supersedes"] == trust.previous.edition
        and last["outputs"].keys() == {"stream_verification", "attest_publication_charge"}
    )
    pins = dict(last["inputs"])
    identity = pins.pop("contract")
    audit = store.get_asset(pins["stream_audit"])
    terminal = audit["terminal"]
    seq = terminal["seq"]
    _require(type(seq) is int and 3 <= seq < len(events))
    comparison = events[seq - 2]["prev_hash"]
    contract, original, marker, results = stream_successor.anchor(store, events, terminal)
    _require(
        contract["content_sha256"] == identity
        and contract["mode"] == "frozen"
        and stream_plan.delta_mode(contract)
        and not audit["restricted"]
        and not audit["restrictions"]
        and not audit["failures"]
        and original.items() <= pins.items()
        and marker == pins["results_started"]
        and results == pins["stream_results"]
    )
    state = stream_followup.validate_suffix(
        store, events, contract, trust.previous, trust.previous_inventory, comparison, terminal["hash"]
    )
    _require(state.phase == "attest_publication" and state.digests == {**pins, **last["outputs"]})
    Usage().charge(Policy.from_contract(contract), **state.counters)
    manifest = store.get_asset(pins["stream_candidate"])
    receipt = store.get_asset(last["outputs"]["stream_verification"])
    _require(receipt["ledger_ref"] == trust.subject.candidate and receipt["claim"] == trust.subject.claim)
    promotion = next(e for e in events if e["phase"] == "promote_publication" and e["status"] == "ok")
    _require(promotion["hash"] == trust.previous.promotion)
    archived, _ = stream_edition.prefix(store, events[: promotion["seq"]], create=False)
    prior = stream_promoted._checked(store, archived, trust.previous, None, deadline, archived=True)
    _require(digest_of(stream_transfer.snapshot(prior.files, deadline=deadline)) == trust.previous_inventory)
    files = stream_corrected_files.files(store, ledger, events, contract, pins, prior.files, deadline)
    return _Inputs(files, events, contract, pins, manifest, receipt, audit, comparison, prior.inputs.audit)


@stream_kit._guard
def index(store: Store, ledger: Ledger, trust: Trust, *, deadline: float) -> str:
    """Identify every retained file required to replay both editions."""
    inputs = _inputs(store, ledger, trust, deadline)
    result = digest_of(stream_transfer.snapshot(inputs.files, deadline=deadline))
    _require(ledger.events() == inputs.events and time.monotonic() < deadline)
    return result


@stream_kit._guard
def replay(
    store: Store,
    ledger: Ledger,
    trust: Trust,
    work: Path,
    *,
    inventory: str,
    portable: bool,
    workers: int,
    deadline: float,
    reserve: Callable[[int], None],
) -> Row:
    """Replay the original and the corrected decisions and verify historical statements."""
    from bettong import stream_review

    _require(
        store.readonly
        and _hash(inventory)
        and type(portable) is bool
        and type(workers) is int
        and 1 <= workers <= 8
        and callable(reserve)
        and 0 < deadline - time.monotonic() <= 3600
    )
    stream._private(work)
    _require(not any(work.iterdir()) and not work.is_relative_to(store.root))
    if portable:
        _require(ledger.path == store.root / "ledger.jsonl")
        stream_transfer.verify(store.root, trusted=inventory, deadline=deadline)
    data = _inputs(store, ledger, trust, deadline)
    _require(digest_of(stream_transfer.snapshot(data.files, deadline=deadline)) == inventory)
    events, pins, contract = data.events, data.pins, data.contract
    terminal = data.audit["terminal"]
    history = stream_review.HistoricalRows(
        {
            ruling.item["target"]["unit"]
            for ruling in findings.rulings(store, events[: terminal["seq"]]).values()
            if ruling.item["target"]["unit"] is not None
        }
    )
    contradictions = data.audit["verdict_totals"]["UNSAT"]
    reserve(stream_selection.scratch_bytes(contradictions) + 131072)
    with tempfile.TemporaryDirectory(dir=work) as temp:
        directory = Path(temp)
        scratch = directory / "recompute"
        scratch.mkdir(mode=0o700)
        prior = stream_successor.Archive(
            trust.previous, trust.previous_inventory, data.comparison, deadline, reserve, directory
        )
        with closing(
            stream_selection.Selection(contract, directory / "review.sqlite", contradictions, deadline)
        ) as selection:
            selection.history = history
            audit = stream_audit.build(
                store,
                ledger,
                terminal,
                scratch,
                workers=workers,
                deadline=deadline,
                window=data.audit["frame"]["window"],
                example=data.audit["example"],
                restrictions=[],
                select=selection.part,
                reviewing=True,
                prior=prior,
                replay=(trust.subject.candidate, trust.subject.verification, data.receipt),
            )
            _require(
                canonical_json_bytes(audit) == canonical_json_bytes(data.audit)
                and digest_of(audit) == pins["stream_audit"]
            )
            entries = selection.entries()
            _require(digest_of(entries) == pins["review"] and store.get_asset(pins["review"]) == entries)
            reviews = findings.judge_corrected_hourly(
                store,
                events,
                contract,
                selection.selected_records(entries),
                entries,
                actor=data.receipt["session"],
                terminal=terminal,
                historical_rows=history.complete(),
            )
    rebuilt = stream_corrected.build(
        store,
        contract,
        data.manifest["bindings"],
        reviews,
        data.manifest["head"],
        deadline,
        work=work,
        reserve=reserve,
    )
    _require(
        canonical_json_bytes(rebuilt) == canonical_json_bytes(data.manifest)
        and rebuilt["claim_digest"] == trust.subject.claim
        and digest_of(rebuilt) == pins["stream_candidate"]
        and data.receipt["recomputed"] == audit["counts"]["processed"]
        and not any(work.iterdir())
    )
    if portable:
        stream_transfer.verify(store.root, trusted=inventory, deadline=deadline)
    else:
        _require(digest_of(stream_transfer.snapshot(data.files, deadline=deadline)) == inventory)
    _require(ledger.events() == events and time.monotonic() < deadline)
    return {
        "schema": "bettong.private-hourly-corrected-replay/1",
        **asdict(trust.subject),
        "inventory": inventory,
        "engine": audit["engine"],
        "portable": portable,
        "predecessor": {
            "claim": trust.previous.subject.claim,
            "edition": trust.previous.edition,
            "inventory": trust.previous_inventory,
            "recomputed": data.previous_audit["counts"]["processed"],
            "verdicts": data.previous_audit["verdict_totals"],
        },
        "recomputed": audit["counts"]["processed"],
        "verdicts": audit["verdict_totals"],
        "reasons": audit["reasons"],
        "evidence_csv": rebuilt["claim"]["evidence_csv"],
        "transition": audit["transition"],
        "unproven": 0,
        "unchecked": [
            "corrected_publication",
            "session_identity",
            "source_fidelity",
            "reader_execution",
            "document_interpretation",
            "example_execution",
            "regression_execution",
            "independent_sample_execution",
            "lean_execution",
        ],
    }


@stream_kit._guard
def export(
    store: Store,
    ledger: Ledger,
    trust: Trust,
    destination: Path,
    *,
    inventory: str,
    deadline: float,
    reserve: Callable[[int], None],
) -> None:
    """Transport both verifier-prefix inventories under a single external digest."""
    _require(_hash(inventory) and callable(reserve))
    stream._private(destination.parent)
    _require(not destination.is_relative_to(store.root))
    data = _inputs(store, ledger, trust, deadline)
    with ledger.unchanged({"seq": len(data.events), "hash": trust.subject.verification}):
        stream_transfer.export(data.files, destination, trusted=inventory, deadline=deadline, reserve=reserve)


@stream_kit._guard
def consume_csv(
    store: Store,
    ledger: Ledger,
    trust: Trust,
    work: Path,
    *,
    inventory: str,
    portable: bool,
    workers: int,
    deadline: float,
    reserve: Callable[[int], None],
    write: Callable[[bytes], int],
) -> Row:
    """Write provisional private bytes. Discard them unless the final receipt validates."""
    import hashlib

    from bettong import stream_csv

    _require(callable(write))
    checked = replay(
        store,
        ledger,
        trust,
        work,
        inventory=inventory,
        portable=portable,
        workers=workers,
        deadline=deadline,
        reserve=reserve,
    )
    data = _inputs(store, ledger, trust, deadline)
    expected = checked["evidence_csv"]
    digest = hashlib.sha256()
    total = 0
    for piece in stream_csv.pieces(
        store, data.contract, data.pins, deadline=deadline, work=work, reserve=reserve
    ):
        _require(type(piece) is bytes and time.monotonic() < deadline)
        total += len(piece)
        _require(total <= expected["bytes"])
        digest.update(piece)
        used = write(piece)
        _require(type(used) is int and used == len(piece))
    _require(expected == {"bytes": total, "sha256": digest.hexdigest()})
    if portable:
        stream_transfer.verify(store.root, trusted=inventory, deadline=deadline)
    else:
        _require(digest_of(stream_transfer.snapshot(data.files, deadline=deadline)) == inventory)
    _require(not any(work.iterdir()) and ledger.events() == data.events and time.monotonic() < deadline)
    return {
        "schema": "bettong.private-hourly-corrected-csv/1",
        "claim": trust.subject.claim,
        "inventory": inventory,
        "evidence_csv": expected,
    }
