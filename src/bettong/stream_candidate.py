"""Private first-edition commitment. No legacy pointer or authority to publish."""

import hashlib
from collections.abc import Iterable, Mapping
from dataclasses import asdict, replace
from pathlib import Path
from typing import Any

from bettong import stream_decisions, stream_plan
from bettong.canonical import canonical_json_bytes, digest_of
from bettong.ledger import STATEMENTS, Actor, Ledger, RunState, build_attestation, verify_attestation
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
    store: Store,
    contract: Row,
    pins: Mapping[str, str],
    reviews: Row,
    head: Row,
    deadline: float,
    *,
    include_csv: bool = True,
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
    if stream_plan.on_demand(contract):
        _require(include_csv)
        body["csv_delivery"] = "on-demand-v1"
    if include_csv:
        from bettong import stream_csv

        body["evidence_csv"] = stream_csv.descriptor(store, contract, pins, deadline=deadline)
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


def resume(
    store: Store,
    ledger: Ledger,
    state: RunState,
    path: Path,
    events: list[Row],
    *,
    contract: Row | None = None,
) -> RunState:
    """Complete only the state write of a uniquely identified, synced candidate."""
    prior = state.ledger_head
    if not prior or len(events) <= prior["seq"]:
        return state
    pending = events[prior["seq"] :]
    committed = [
        e
        for e in pending
        if e["phase"] in ("build_publication_candidate", "attest_publication") and e["status"] == "ok"
    ]
    if not committed:
        return state
    _require(len(pending) == 1)
    event = committed[0]
    outputs = event["outputs"]
    if event["phase"] == "attest_publication":
        from bettong import stream_subject

        _require(
            contract is not None
            and state.phase == "build_publication_candidate"
            and event["actor"]["role"] == "verifier"
            and event["prev_hash"] == prior["hash"]
            and event["inputs"] == {"contract": state.contract_content_sha256, **state.digests}
            and outputs.keys() == {"stream_verification", "verification_checkpoint"}
            and outputs["verification_checkpoint"] == digest_of(asdict(state))
        )
        assert contract is not None
        pins = state.digests
        manifest = store.get_asset(pins["stream_candidate"])
        receipt = store.get_asset(outputs["stream_verification"])
        trusted = {"seq": manifest["head"]["seq"] + 1, "hash": receipt["ledger_ref"]}
        session = event["actor"]["session_id"]
        subject = stream_subject.validate(
            events[:-1], pins, contract, manifest, pins["claim"], trusted, session
        )
        rebuilt = verification_receipt(
            manifest,
            subject,
            receipt["sample"],
            receipt["reread"],
            session,
            prior,
            contract["extensions"]["x_native"]["checker"],
        )
        check_attested(rebuilt, receipt, manifest, events, subject)
        _require(
            event["engine"] == subject["engine"]
            and event["investigation"] == state.investigation
            and digest_of(rebuilt) == outputs["stream_verification"]
        )
        return _restore(store, ledger, state, path, event, pins)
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
    return _restore(store, ledger, state, path, event, pins)


def _restore(
    store: Store, ledger: Ledger, state: RunState, path: Path, event: Row, pins: Mapping[str, str]
) -> RunState:
    outputs = event["outputs"]
    for name in ("stream_qualification", "review", "stream_audit"):
        store.check_asset(pins[name])
    head = {"seq": event["seq"], "hash": event["hash"]}
    restored = replace(state, phase=event["phase"], digests={**pins, **outputs}, ledger_head=head)
    with ledger.unchanged(head):
        restored.save(path)
    return restored


def verification_receipt(
    manifest: Row,
    event: Row,
    sample: Row | None,
    reread: Row,
    session: str,
    head: Row | None,
    checker: str,
) -> Row:
    """Reconcile the fresh draw and the full pass before writing a private verification."""
    from bettong.stream_sample import target

    _require(sample is not None and head is not None)
    assert sample is not None and head is not None
    body, pins = manifest["claim"], manifest["bindings"]
    audit = body["audit"]
    population = audit["second_reader"]["rows"]["daily"]
    size = target(population)
    claims = {"daily-mean", "daily-max"}
    bound = digest_of(
        [
            body["edition"],
            manifest["claim_digest"],
            event["hash"],
            pins["stream_agreements"],
            pins["results_started"],
            pins["stream_results"],
        ]
    )
    _require(
        manifest["claim_digest"] == digest_of(body) == event["outputs"]["claim"]
        and digest_of(manifest) == event["outputs"]["stream_candidate"]
        and body["engine"] == event["engine"]
        and sample["candidate"] == manifest["claim_digest"]
        and sample["head"] == event["hash"]
        and sample["binding"] == bound
        and sample["population"] == body["edition"]
        and sample["algorithm"] == "bettong.uniform-ordinal-shake256/1"
        and all(_hash(sample[k]) for k in ("selected", "salt", "reference"))
        and sample["exclusions"] == []
        and type(sample["units"]) is int
        and sample["units"] == size
        and sample["pairs"] == 2 * size
        and canonical_json_bytes(sample["by_claim"])
        == canonical_json_bytes(
            {name: {"attempted": size, "completed": size, "excluded": 0} for name in claims}
        )
        and reread["units"] == population
        and reread["hourly_rows"] == audit["second_reader"]["rows"]["hourly"]
        and audit["counts"]["processed"] == 2 * population
        and audit["claims"].keys() == claims
    )
    lean = sample["lean"]
    _require(
        isinstance(lean, dict)
        and lean["checker"] == checker
        and lean["algorithm"] == "bettong.hourly-first-eligible/1"
        and _hash(lean["selected"])
        and _hash(lean["questions"])
        and lean["by_claim"].keys() == claims
        and type(lean["other_units"]) is int
        and 0 <= lean["other_units"] <= min(10000, population)
    )
    total = other = 0
    for name in claims:
        entry = lean["by_claim"][name]
        expected = min(10000, audit["claims"][name]["contradictory"])
        # Only an opposing contradiction can disqualify a compatible unit.
        opposite = "daily-mean" if name == "daily-max" else "daily-max"
        minimum = audit["claims"][name]["compatible"] - audit["claims"][opposite]["contradictory"]
        # At the cap, only an inconclusive or unavailable claim can be
        # absent on a selected non-contradictory unit. Below it, all eligible
        # units must have been selected.
        claim_counts = audit["claims"][name]
        undecided = population - claim_counts["compatible"] - claim_counts["contradictory"]
        lower = lean["other_units"] - undecided
        if lean["other_units"] < 10000:
            lower = max(lower, minimum)
        _require(
            undecided >= 0
            and lean["other_units"] >= min(10000, minimum)
            and all(type(entry[key]) is int for key in ("attempted", "contradictions", "excluded"))
            and type(entry["completed"]) is int
            and entry["contradictions"] == expected
            and entry["attempted"] == entry["completed"]
            and entry["excluded"] == 0
            and max(0, lower)
            <= entry["completed"] - 2 * expected
            <= min(lean["other_units"], claim_counts["compatible"])
        )
        total += entry["completed"]
        other += entry["completed"] - 2 * expected
    _require(lean["checked"] == total and other >= lean["other_units"])
    return {
        "schema": "bettong.hourly-verification/1",
        "engine": body["engine"],
        "claim": manifest["claim_digest"],
        "candidate": digest_of(manifest),
        "ledger_ref": event["hash"],
        "head": head,
        "session": session,
        "recomputed": audit["counts"]["processed"],
        "reread": reread,
        "bindings": pins,
        "sample": sample,
    }


def attest(receipt: Row, manifest: Row, actor: Actor) -> Row:
    """Bind the required statements to the exact independent verification event payload."""
    _require("evidence_csv" in manifest["claim"] and actor.session_id == receipt["session"])
    _require(receipt["candidate"] == digest_of(manifest) and receipt["claim"] == manifest["claim_digest"])
    statements = build_attestation(
        subject_digest=receipt["claim"],
        actor=actor,
        statements=STATEMENTS,
        ledger_ref=receipt["ledger_ref"],
        finding_counts=manifest["claim"]["reviews"]["counts"],
    )
    return {**receipt, "attestation": statements}


def check_attested(rebuilt: Row, receipt: Row, manifest: Row, events: list[Row], candidate: Row) -> None:
    """Check the verifier's recorded identity. Older private diagnostics confer no authority."""
    if "evidence_csv" in manifest["claim"]:
        event = events[-1]
        signed = receipt.get("attestation")
        _require(type(signed) is dict and "native" not in signed)
        assert isinstance(signed, dict)
        verify_attestation(
            signed,
            subject_digest=manifest["claim_digest"],
            operator_session_ids={e["actor"]["session_id"] for e in events[:-1]},
        )
        _require(
            signed["ledger_ref"] == candidate["hash"] == rebuilt["ledger_ref"]
            and signed["actor"] == event["actor"]
            and signed["finding_counts"] == manifest["claim"]["reviews"]["counts"]
            and signed["statements"] == list(STATEMENTS)
            and event["engine"] == rebuilt["engine"]
        )
        rebuilt["attestation"] = signed
    _require(canonical_json_bytes(rebuilt) == canonical_json_bytes(receipt))
