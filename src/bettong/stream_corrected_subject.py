"""Validate a corrected subject from a caller-verified, stable ledger snapshot.

The caller must also run stream_followup.require with independent predecessor
trust; this function cannot verify history assets from ledger digests alone.
"""

from collections.abc import Mapping
from typing import Any

from bettong import native, stream_plan
from bettong.canonical import canonical_json_bytes, digest_of
from bettong.errors import PolicyDeniedError
from bettong.stream import _hash, _require


def _equal(a: Any, b: Any) -> bool:
    return canonical_json_bytes(a) == canonical_json_bytes(b)


def _validate(
    events: list[dict[str, Any]],
    pins: Mapping[str, str],
    contract: Mapping[str, Any],
    manifest: dict[str, Any],
    trusted_claim: str,
    trusted_head: Mapping[str, Any],
    session: str,
) -> dict[str, Any]:
    _require(type(session) is str and bool(session))
    if any(e.get("actor", {}).get("session_id") == session for e in events):
        raise PolicyDeniedError(
            "the verifying session already participated in this investigation",
            code="same_session",
            next_action="Use a fresh verifier session for independent attestation.",
        )
    _require(
        type(trusted_head) is dict
        and set(trusted_head) == {"seq", "hash"}
        and type(trusted_head["seq"]) is int
        and 1 < trusted_head["seq"] <= len(events)
        and _hash(trusted_head["hash"])
        and _hash(trusted_claim)
        and type(manifest) is dict
        and "contract" not in pins
        and all(_hash(x) for x in pins.values())
    )
    seq = trusted_head["seq"]
    event = events[seq - 1]
    names = ("stream_candidate", "claim", "build_publication_candidate_charge")
    outputs = {k: pins[k] for k in names}
    base = {k: v for k, v in pins.items() if k not in names}
    inputs = {"contract": contract["content_sha256"], **base}
    engine = native.binding(contract).sha256
    _require(
        event["seq"] == seq
        and event["hash"] == trusted_head["hash"]
        and event["phase"] == "build_publication_candidate"
        and event["status"] == "ok"
        and event["actor"]["role"] == "operator"
        and event["engine"] == engine
        and event["investigation"] == contract["investigation"]
        and _equal(event["inputs"], inputs)
        and _equal(event["outputs"], outputs)
        and outputs["stream_candidate"] == digest_of(manifest)
        and outputs["claim"] == trusted_claim
        and event["prev_hash"] == events[seq - 2]["hash"]
        and _equal(manifest["head"], {"seq": seq - 1, "hash": event["prev_hash"]})
    )
    claim = manifest["claim"]
    stream_plan.check_delivery(contract, claim)
    _require(
        manifest["schema"] == "bettong.hourly-corrected-candidate/1"
        and manifest["status"] == "candidate"
        and _equal(manifest["bindings"], base)
        and manifest["claim_digest"] == trusted_claim == digest_of(claim)
        and claim["schema"] == "bettong.hourly-corrected-claim/1"
        and claim["contract"] == contract["content_sha256"]
        and claim["engine"] == engine
        and claim["plan"] == stream_plan.hourly_plan(contract)["digest"]
        and claim["selection"] == base["review"]
        and claim["transition"]["selection"] == base["stream_selection"]
        and _equal(
            claim["inputs"],
            {k: base[k] for k in ("sources", "registry", "stream_inventory", "stream_frame", "stream_truth")},
        )
        and _hash(claim["results"])
        and all(
            _hash(claim["transition"][k])
            for k in ("previous_results", "previous_golden", "previous_contract", "previous_reviews")
        )
    )
    prior = events[: seq - 1]
    promotions = [e for e in prior if e["phase"] == "promote_publication" and e["status"] == "ok"]
    openings = [e for e in prior if e["phase"] == "open_correction" and e["status"] == "ok"]
    candidates = [
        e
        for e in prior
        if e["phase"] == "build_publication_candidate"
        and e["status"] == "ok"
        and e["inputs"].get("contract") == contract["content_sha256"]
    ]
    qualified = next((e for e in reversed(prior) if e["phase"] == "qualify_investigation"), None)
    _require(
        len(promotions) == len(openings) == 1
        and not candidates
        and not any(
            e["phase"] == "attest_publication" and e["status"] == "ok" and e["seq"] > openings[0]["seq"]
            for e in prior
        )
        and promotions[0]["seq"] < openings[0]["seq"] < seq
        and promotions[0]["investigation"] == contract["investigation"]
        and promotions[0]["engine"] == engine
        and promotions[0]["actor"]["role"] == "operator"
        and promotions[0]["inputs"]["contract"] == claim["transition"]["previous_contract"]
        and promotions[0]["outputs"]["edition"] == base["supersedes"]
        and promotions[0]["outputs"]["claim"] == claim["supersedes"]
        and openings[0]["actor"]["role"] == "operator"
        and openings[0]["inputs"] == {"contract": contract["content_sha256"]}
        and _equal(
            openings[0]["outputs"],
            {k: base[k] for k in ("supersedes", "stream_history", "correction_checkpoint")},
        )
        and openings[0]["engine"] == engine
        and openings[0]["investigation"] == contract["investigation"]
        and qualified is not None
        and openings[0]["seq"] < qualified["seq"] < seq
        and qualified["status"] == "ok"
        and qualified["investigation"] == contract["investigation"]
        and qualified["engine"] == engine
        and _equal({**qualified["inputs"], **qualified["outputs"]}, inputs)
    )
    retry_inputs = {"contract": contract["content_sha256"], **pins}
    _require(
        all(
            e["phase"] == "attest_publication"
            and e["status"] == "failed"
            and e["actor"]["role"] == "verifier"
            and e["engine"] == engine
            and e["investigation"] == contract["investigation"]
            and set(e["outputs"]) == {"attest_publication_charge"}
            and _hash(e["outputs"]["attest_publication_charge"])
            and _equal(e["inputs"], retry_inputs)
            and (
                (e.get("error") or {}).get("code") in ("interrupted", "write_failed", "store_cap_exceeded")
                or (
                    e.get("action") == "check hourly formatter"
                    and (e.get("error") or {}).get("code") == "stream_formatter_unsupported"
                )
            )
            for e in events[seq:]
        )
    )
    seen = {e["actor"]["session_id"] for e in events[:seq]}
    for event_after in events[seq:]:
        actor_session = event_after["actor"]["session_id"]
        _require(type(actor_session) is str and bool(actor_session) and actor_session not in seen)
        seen.add(actor_session)
    return event


def validate(
    events: list[dict[str, Any]],
    pins: Mapping[str, str],
    contract: Mapping[str, Any],
    manifest: dict[str, Any],
    trusted_claim: str,
    trusted_head: Mapping[str, Any],
    session: str,
) -> dict[str, Any]:
    """Return the committed corrected event; caller verifies chain and external history."""
    try:
        return _validate(events, pins, contract, manifest, trusted_claim, trusted_head, session)
    except (KeyError, TypeError, IndexError):
        _require(False)
        raise AssertionError("unreachable") from None
