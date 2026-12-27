"""Derive the private corrected verifier-prefix transport inventory.

The caller validates both the predecessor and the current ledger and supplies
external trust. This function only derives file references; transport must
independently authenticate the returned inventory.
"""

import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from bettong import stream_decisions, stream_kit, stream_lifecycle
from bettong.ledger import Ledger
from bettong.store import Store
from bettong.stream import _hash, _require


def _blocked_assets(events: list[dict[str, Any]], asset: Callable[[str], None], deadline: float) -> None:
    """Retain outputs of blocked corrected qualifications for retry validation."""
    opened = False
    for event in events:
        _require(time.monotonic() < deadline)
        if event["phase"] == "open_correction" and event["status"] == "ok":
            _require(not opened)
            opened = True
        elif opened and event["phase"] == "qualify_investigation" and event["status"] == "blocked":
            outputs = event["outputs"]
            if "review" in outputs or "stream_qualification" in outputs:
                _require("review" in outputs and "stream_qualification" in outputs)
                asset(outputs["review"])
                asset(outputs["stream_qualification"])
    _require(opened)


def files(
    store: Store,
    ledger: Ledger,
    events: list[dict[str, Any]],
    contract: dict[str, Any],
    pins: dict[str, str],
    prior_files: dict[str, Path],
    deadline: float,
) -> dict[str, Path]:
    """Return the exact retained union for a previously validated corrected prefix."""
    _require(store.readonly and time.monotonic() < deadline and events == ledger.events())
    _require(events[-1]["phase"] == "attest_publication" and events[-1]["status"] == "ok")
    _require({k: v for k, v in events[-1]["inputs"].items() if k != "contract"} == pins)
    _require(events[-1]["inputs"]["contract"] == contract["content_sha256"])
    prior_ledger = prior_files["ledger.jsonl"]
    _require(prior_ledger.name.endswith(".jsonl") and _hash(prior_ledger.name[:-6]))
    result = {k: v for k, v in prior_files.items() if k != "ledger.jsonl"}

    def add(name: str, path: Path) -> None:
        _require(time.monotonic() < deadline and (name not in result or result[name] == path))
        result[name] = path

    add("assets/" + prior_ledger.name, prior_ledger)
    add("ledger.jsonl", ledger.path)

    def asset(sha: str, suffix: str = ".json") -> None:
        _require(_hash(sha) and suffix in (".json", ".jsonl", ".zip"))
        path = store._object("assets", sha + suffix)
        _require(path.stat().st_size <= (1 << 30 if suffix == ".jsonl" else 128 << 20))
        add("assets/" + sha + suffix, path)

    def raw(sha: str) -> None:
        _require(_hash(sha))
        add("raw/" + sha, store._object("raw", sha))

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
        "stream_delta",
        "stream_selection",
        "stream_history",
        "stream_transition",
        "correction_checkpoint",
        "supersedes",
    ):
        asset(pins[key])
    for key in ("stream_agreements", "stream_results"):
        asset(pins[key], ".jsonl")
    for event in events:
        _require(time.monotonic() < deadline)
        for key, sha in event["outputs"].items():
            if key.endswith("_charge"):
                asset(sha)
    _blocked_assets(events, asset, deadline)
    stream_kit._finding_assets(store, events, asset)
    asset(events[-1]["outputs"]["stream_verification"])
    report = store.get_asset(pins["stream_audit"])
    terminal = report["terminal"]
    seq = terminal["seq"]
    _require(type(seq) is int and 3 <= seq < len(events))
    asset(events[seq - 2]["outputs"]["started"])
    anchored, original, marker, results = stream_decisions._anchor(store, events, terminal)
    _require(anchored == contract and original.items() <= pins.items())
    _require(marker == pins["results_started"] and results == pins["stream_results"])
    edition = stream_lifecycle.retained_edition(contract, store, pins)
    sparse = stream_lifecycle.source_map(contract, store, pins)
    _require(sparse)
    for source in sparse.values():
        raw(source.base)
        asset(source.patch)
    for row, result_row in stream_decisions._records(
        store, pins, edition, marker, results, deadline, sparse=sparse
    ):
        for sha in row["readers"][0].values():
            if sha not in sparse:
                raw(sha)
        raw(result_row["artifact"]["sha256"])
    raw(contract["regression"]["golden_sha256"])
    _require(events == ledger.events() and time.monotonic() < deadline)
    return result
