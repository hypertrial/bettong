"""Private, first-edition hourly replay. No publication or correction authority."""

import sqlite3
import tempfile
import time
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass
from functools import wraps
from pathlib import Path
from typing import Any

from bettong import (
    findings,
    stream,
    stream_audit,
    stream_candidate,
    stream_decisions,
    stream_selection,
    stream_subject,
    stream_transfer,
)
from bettong.canonical import canonical_json_bytes, digest_of
from bettong.errors import ValidationError
from bettong.ledger import Ledger
from bettong.store import Store
from bettong.stream import _hash, _require
from bettong.stream_lifecycle import retained_edition

Row = dict[str, Any]


@dataclass(frozen=True)
class Trust:
    """Three digests obtained independently from the issued receipts, never from the kit."""

    claim: str
    candidate: str
    verification: str


@dataclass(frozen=True)
class _Inputs:
    files: dict[str, Path]
    events: list[Row]
    contract: Row
    pins: dict[str, str]
    manifest: Row
    candidate: Row
    receipt: Row
    audit: Row
    terminal: Row
    largest: int


def _finding_assets(store: Store, events: list[Row], asset: Callable[[str, str], None]) -> None:
    """Include the original and extracted citation bytes for every retained ruling."""
    for event in events:
        if event["phase"] != "review_contradictions" or event["status"] != "ok":
            continue
        pin = event["outputs"]["findings"]
        asset(pin, ".json")
        for item in store.get_asset(pin):
            for document in item.get("documents", []):
                asset(document["sha256"], ".zip")
                asset(document["text_sha256"], ".zip")


def _inputs(store: Store, ledger: Ledger, trust: Trust, deadline: float) -> _Inputs:
    _require(store.readonly and 0 < deadline - time.monotonic() <= 3600)
    _require(
        isinstance(trust, Trust) and all(_hash(x) for x in (trust.claim, trust.candidate, trust.verification))
    )
    stream._private(store.root)
    stream._private(ledger.path.parent)
    _require(not ledger.path.lstat().st_mode & 0o077)
    stream._digest(ledger.path, 16 << 20)
    events = ledger.events()
    _require(len(events) >= 3)
    last = events[-1]
    _require(
        last["hash"] == trust.verification
        and last["phase"] == "attest_publication"
        and last["status"] == "ok"
        and last["action"] == "verify hourly evidence"
        and last["actor"]["role"] == "verifier"
        and last["outputs"].keys() == {"stream_verification", "verification_checkpoint"}
        and last["inputs"].get("claim") == trust.claim
    )
    files = {"ledger.jsonl": ledger.path}

    def asset(sha: str, suffix: str = ".json") -> None:
        _require(_hash(sha) and time.monotonic() < deadline)
        path = store._object("assets", sha + suffix)
        _require(path.stat().st_size <= (1 << 30 if suffix == ".jsonl" else 128 << 20))
        files["assets/" + path.name] = path

    pins = dict(last["inputs"])
    identity = pins.pop("contract")
    for key in (
        "registry",
        "stream_inventory",
        "stream_truth",
        "stream_edition",
        "stream_columns",
        "stream_frame",
        "sources",
        "example",
        "stream_audit",
        "stream_qualification",
        "review",
        "stream_candidate",
    ):
        asset(pins[key])
    for key in ("stream_agreements", "stream_results"):
        asset(pins[key], ".jsonl")
    _finding_assets(store, events, asset)
    asset(last["outputs"]["stream_verification"])
    report = store.get_asset(pins["stream_audit"])
    terminal = report["terminal"]
    seq = terminal["seq"]
    _require(type(seq) is int and 3 <= seq < len(events))
    asset(events[seq - 2]["outputs"]["started"])
    contract, original, marker, results = stream_decisions._anchor(store, events, terminal)
    _require(
        contract["content_sha256"] == identity
        and contract["mode"] == "frozen"
        and not report["restricted"]
        and not report["restrictions"]
        and not report["failures"]
        and original.items() <= pins.items()
        and marker == pins["results_started"]
        and results == pins["stream_results"]
    )
    manifest = store.get_asset(pins["stream_candidate"])
    receipt = store.get_asset(last["outputs"]["stream_verification"])
    session = last["actor"]["session_id"]
    candidate = stream_subject.validate(
        events[:-1],
        pins,
        contract,
        manifest,
        trust.claim,
        {"seq": manifest["head"]["seq"] + 1, "hash": trust.candidate},
        session,
    )
    prior = {"seq": last["seq"] - 1, "hash": last["prev_hash"]}
    checked = stream_candidate.verification_receipt(
        manifest,
        candidate,
        receipt["sample"],
        receipt["reread"],
        session,
        prior,
        contract["extensions"]["x_native"]["checker"],
    )
    stream_candidate.check_attested(checked, receipt, manifest, events, candidate)
    _require(
        digest_of(checked) == last["outputs"]["stream_verification"]
        and last["engine"] == candidate["engine"]
        and stream_audit.review_suffix(events[: candidate["seq"] - 1], seq)
    )
    edition = retained_edition(contract, store, pins)
    _require(
        receipt["reread"]
        == {"parts": len(edition.parts), "units": edition.units, "hourly_rows": edition.rows}
    )
    largest = 0
    for row, result in stream_decisions._records(store, pins, edition, marker, results, deadline):
        size = 0
        for sha in (*row["readers"][0].values(), result["artifact"]["sha256"]):
            path = store._object("raw", sha)
            files["raw/" + sha] = path
            size += path.stat().st_size
        largest = max(largest, size)
    golden = contract["regression"]["golden_sha256"]
    files["raw/" + golden] = store.raw_path(golden)
    _require(events == ledger.events() and time.monotonic() < deadline)
    return _Inputs(files, events, contract, pins, manifest, candidate, receipt, report, terminal, largest)


def _guard[**P, T](op: Callable[P, T]) -> Callable[P, T]:
    @wraps(op)
    def run(*args: P.args, **kwargs: P.kwargs) -> T:
        try:
            return op(*args, **kwargs)
        except (OSError, sqlite3.Error, KeyError, IndexError, TypeError, ValueError, RecursionError):
            raise ValidationError(
                "Private replay evidence is invalid or inaccessible.", code="stream_mismatch"
            ) from None

    return run


@_guard
def index(store: Store, ledger: Ledger, trust: Trust, *, deadline: float) -> str:
    """Identify the immutable subset needed for this exact local replay."""
    inputs = _inputs(store, ledger, trust, deadline)
    inventory = stream_transfer.snapshot(inputs.files, deadline=deadline)
    _require(inputs.events == ledger.events())
    return digest_of(inventory)


@_guard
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
    """Create a self-contained private copy under the caller's joint reservation."""
    _require(_hash(inventory))
    stream._private(destination.parent)
    _require(not destination.is_relative_to(store.root))
    inputs = _inputs(store, ledger, trust, deadline)
    with ledger.unchanged({"seq": len(inputs.events), "hash": trust.verification}):
        stream_transfer.export(
            inputs.files, destination, trusted=inventory, deadline=deadline, reserve=reserve
        )


@_guard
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
    """Recompute every decision and rebuild the privately verified first claim offline.

    The caller keeps the joint scratch reservation until all work stops. The
    independent reference and Lean draw are historical statements on replay.
    """
    _require(
        store.readonly
        and _hash(inventory)
        and type(portable) is bool
        and type(workers) is int
        and 1 <= workers <= 8
        and 0 < deadline - time.monotonic() <= 3600
    )
    stream._private(work)
    _require(not any(work.iterdir()) and not work.is_relative_to(store.root))
    if portable:
        _require(ledger.path == store.root / "ledger.jsonl")
        stream_transfer.verify(store.root, trusted=inventory, deadline=deadline)
    inputs = _inputs(store, ledger, trust, deadline)
    _require(digest_of(stream_transfer.snapshot(inputs.files, deadline=deadline)) == inventory)
    saved, pins, contract = inputs.audit, inputs.pins, inputs.contract
    contradictions = saved["verdict_totals"]["UNSAT"]
    reserve(stream_selection.scratch_bytes(contradictions) + workers * (inputs.largest + 131072) + 131072)
    with tempfile.TemporaryDirectory(dir=work) as temp:
        directory = Path(temp)
        scratch = directory / "recompute"
        scratch.mkdir(mode=0o700)
        with closing(
            stream_selection.Selection(contract, directory / "review.sqlite", contradictions, deadline)
        ) as selection:
            audit = stream_audit.build(
                store,
                ledger,
                inputs.terminal,
                scratch,
                workers=workers,
                deadline=deadline,
                window=saved["frame"]["window"],
                example=saved["example"],
                restrictions=[],
                select=selection.part,
                reviewing=True,
                replay=(trust.candidate, trust.verification, inputs.receipt),
            )
            _require(
                canonical_json_bytes(audit) == canonical_json_bytes(saved)
                and digest_of(audit) == pins["stream_audit"]
            )
            entries = selection.entries()
            _require(digest_of(entries) == pins["review"] and store.get_asset(pins["review"]) == entries)
            findings_checked = findings.judge_first_hourly(
                store,
                inputs.events,
                contract,
                selection.selected_records(entries),
                entries,
                actor=inputs.receipt["session"],
            )
    rebuilt = stream_candidate.build(
        store,
        contract,
        pins,
        findings_checked,
        inputs.manifest["head"],
        deadline,
        include_csv="evidence_csv" in inputs.manifest["claim"],
    )
    _require(
        canonical_json_bytes(rebuilt) == canonical_json_bytes(inputs.manifest)
        and rebuilt["claim_digest"] == trust.claim
        and inputs.receipt["recomputed"] == audit["counts"]["processed"]
        and not any(work.iterdir())
    )
    if portable:
        stream_transfer.verify(store.root, trusted=inventory, deadline=deadline)
    else:
        _require(digest_of(stream_transfer.snapshot(inputs.files, deadline=deadline)) == inventory)
    _require(ledger.events() == inputs.events and time.monotonic() < deadline)
    return {
        "schema": "bettong.private-hourly-replay/1",
        "claim": trust.claim,
        "candidate": trust.candidate,
        "verification": trust.verification,
        "inventory": inventory,
        "engine": audit["engine"],
        "recomputed": audit["counts"]["processed"],
        "verdicts": audit["verdict_totals"],
        "reasons": audit["reasons"],
        "review": pins["review"],
        "portable": portable,
        "unchecked": [
            "publication",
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
    }
