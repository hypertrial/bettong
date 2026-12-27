"""Private first-edition commitment. No legacy pointer or authority to publish."""

import hashlib
from collections.abc import Iterable, Mapping
from dataclasses import asdict, replace
from pathlib import Path
from typing import Any

from bettong import stream_decisions
from bettong.canonical import canonical_json_bytes, digest_of
from bettong.ledger import Ledger, RunState
from bettong.store import Store
from bettong.stream import _hash, _require
from bettong.stream_lifecycle import retained_edition

Row = dict[str, Any]


def _logical_root(rows: Iterable[Row], expected: int) -> str:
    """Commit to every ordered part's verified input, spans, frame, counts and logical answers."""
    hasher = hashlib.sha256(b"bettong.hourly-logical-results/1\n")
    count = 0
    for row in rows:
        result = row["result"]
        digest = result["digest"]
        _require(
            _hash(digest)
            and digest == digest_of({k: v for k, v in result.items() if k not in ("artifact", "digest")})
        )
        hasher.update(canonical_json_bytes([count, digest]) + b"\n")
        count += 1
    _require(count == expected and count > 0)
    return hasher.hexdigest()


def claim(audit: Row, qualification: Row, reviews: Row, root: str) -> Row:
    """Exclude session-specific ledger links and physical encodings from the logical claim."""
    _require(audit["failures"] == qualification["failures"] == [] and not audit["restricted"])
    _require(audit["counts"]["processed"] == qualification["replay"] == audit["counts"]["expected"])
    _require(audit["counts"]["missing"] == audit["counts"]["blocked"] == 0)
    inputs = audit["inputs"]
    return {
        "schema": "bettong.hourly-claim/1",
        "contract": audit["contract_content_sha256"],
        "plan": audit["plan"],
        "engine": audit["engine"],
        "edition": audit["edition"],
        "claims": ["daily-max", "daily-mean"],
        "assurance": "direct",
        "supersedes": None,
        "inputs": {
            k: inputs[k] for k in ("sources", "registry", "stream_inventory", "stream_frame", "stream_truth")
        },
        "results": root,
        "audit": {k: v for k, v in audit.items() if k not in ("inputs", "terminal", "example")},
        "example": {k: audit["example"][k] for k in ("cases", "no_near_miss", "sha256")},
        "regression": {
            k: qualification[k] for k in ("golden", "controls", "native_controls", "regression_lean")
        },
        "selection": qualification["review"],
        "reviews": reviews,
    }


def build(
    store: Store, contract: Row, pins: Mapping[str, str], reviews: Row, head: Row, deadline: float
) -> Row:
    """Bind a freshly revalidated selection and adjudication to the complete edition."""
    audit = store.get_asset(pins["stream_audit"])
    qualification = store.get_asset(pins["stream_qualification"])
    edition = retained_edition(contract, store, pins)
    _require(
        audit["schema"] == "bettong.hourly-first-audit/1"
        and qualification["schema"] == "bettong.hourly-first-qualification/1"
        and qualification["contract"] == audit["contract_content_sha256"] == contract["content_sha256"]
        and audit["edition"] == edition.digest()
        and audit["plan"] == edition.plan
        and audit["engine"] == edition.engine
        and audit["inputs"].items() <= pins.items()
        and qualification["audit"] == pins["stream_audit"]
        and qualification["results"] == pins["stream_results"]
        and qualification["review"] == pins["review"]
        and qualification["replay"] == edition.units * 2
        and "supersedes" not in pins
    )
    root = _logical_root(
        stream_decisions._pack(store, pins["stream_results"], edition, deadline), len(edition.parts)
    )
    body = claim(audit, qualification, reviews, root)
    return {
        "schema": "bettong.hourly-candidate/1",
        "status": "candidate",
        "claim_digest": digest_of(body),
        "claim": body,
        "head": head,
        "bindings": {
            **audit["inputs"],
            **{k: pins[k] for k in ("stream_audit", "stream_qualification", "review")},
        },
    }


def resume(store: Store, ledger: Ledger, state: RunState, path: Path, events: list[Row]) -> RunState:
    """Complete only the state write of a uniquely identified, synced candidate."""
    prior = state.ledger_head
    if not prior or len(events) <= prior["seq"]:
        return state
    pending = events[prior["seq"] :]
    committed = [e for e in pending if e["phase"] == "build_publication_candidate" and e["status"] == "ok"]
    if not committed:
        return state
    _require(len(pending) == 1)
    event = committed[0]
    outputs = event["outputs"]
    _require(
        event["actor"]["role"] == "operator"
        and event["prev_hash"] == prior["hash"]
        and outputs.keys() == {"stream_candidate", "claim", "stream_checkpoint"}
        and outputs["stream_checkpoint"] == digest_of(asdict(state))
        and event["inputs"].get("contract") == state.contract_content_sha256
        and event["inputs"].items() <= {"contract": state.contract_content_sha256, **state.digests}.items()
    )
    proof = next((e for e in reversed(events[:-1]) if e["phase"] == "qualify_investigation"), None)
    _require(
        proof is not None
        and proof["status"] == "ok"
        and {**proof["inputs"], **proof["outputs"]} == event["inputs"]
    )
    saved = store.get_asset(outputs["stream_candidate"])
    pins = {k: v for k, v in event["inputs"].items() if k != "contract"}
    _require(
        saved["schema"] == "bettong.hourly-candidate/1"
        and saved["status"] == "candidate"
        and saved["bindings"] == pins
        and saved["head"] == prior
        and saved["claim_digest"] == outputs["claim"] == digest_of(saved["claim"])
        and saved["claim"]["contract"] == state.contract_content_sha256
        and saved["claim"]["engine"] == event["engine"]
        and saved["claim"]["selection"] == pins["review"]
    )
    for name in ("stream_qualification", "review", "stream_audit"):
        store.check_asset(pins[name])
    head = {"seq": event["seq"], "hash": event["hash"]}
    restored = replace(state, phase=event["phase"], digests={**pins, **outputs}, ledger_head=head)
    with ledger.unchanged(head):
        restored.save(path)
    return restored
