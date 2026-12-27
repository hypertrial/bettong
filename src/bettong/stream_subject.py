"""Validate the committed first-edition subject before independent attestation.

The caller must supply the complete list returned by ``Ledger.events()``, which
verifies the ledger encoding and hash chain, and must hold the ledger at the
current verified head while acting on the returned event.
"""

from collections.abc import Mapping
from typing import Any

from bettong import native, stream_plan
from bettong.canonical import canonical_json_bytes, digest_of
from bettong.errors import PolicyDeniedError
from bettong.stream import _hash, _require


def _equal(left: Any, right: Any) -> bool:
    return canonical_json_bytes(left) == canonical_json_bytes(right)


def _validate(
    events: list[dict[str, Any]],
    pins: Mapping[str, str],
    contract: Mapping[str, Any],
    manifest: dict[str, Any],
    trusted_claim: str,
    trusted_head: Mapping[str, Any],
    session: str,
) -> dict[str, Any]:
    """Return the uniquely committed candidate, bound to independently trusted identities."""
    _require(type(session) is str and bool(session))
    if any(event.get("actor", {}).get("session_id") == session for event in events):
        raise PolicyDeniedError(
            "the verifying session already participated in this investigation",
            code="same_session",
            next_action="Use a fresh verifier session for the independent attestation.",
        )
    _require(
        type(trusted_head) is dict
        and set(trusted_head) == {"seq", "hash"}
        and type(trusted_head["seq"]) is int
        and 1 <= trusted_head["seq"] <= len(events)
        and _hash(trusted_head["hash"])
        and _hash(trusted_claim)
        and type(manifest) is dict
    )
    seq = trusted_head["seq"]
    event = events[seq - 1]
    outputs = {k: pins.get(k) for k in ("stream_candidate", "claim", "stream_checkpoint")}
    input_pins = {k: v for k, v in pins.items() if k not in outputs}
    inputs = {"contract": contract["content_sha256"], **input_pins}
    _require(
        "contract" not in pins
        and "supersedes" not in pins
        and all(_hash(value) for value in pins.values())
        and all(_hash(value) for value in outputs.values())
        and event["seq"] == seq
        and event["hash"] == trusted_head["hash"]
        and event["phase"] == "build_publication_candidate"
        and event["status"] == "ok"
        and event["actor"]["role"] == "operator"
        and event["investigation"] == contract["investigation"]
        and _equal(event["inputs"], inputs)
        and _equal(event["outputs"], outputs)
        and outputs["claim"] == trusted_claim
        and outputs["stream_candidate"] == digest_of(manifest)
    )
    prior = {"seq": seq - 1, "hash": event["prev_hash"]}
    _require(seq > 1 and events[seq - 2]["hash"] == prior["hash"] and _equal(manifest["head"], prior))
    engine = native.binding(contract).sha256
    claim = manifest["claim"]
    stream_plan.check_delivery(contract, claim)
    _require(
        event["engine"] == engine
        and manifest["schema"] == "bettong.hourly-candidate/1"
        and manifest["status"] == "candidate"
        and _equal(manifest["bindings"], input_pins)
        and manifest["claim_digest"] == trusted_claim == digest_of(claim)
        and claim["schema"] == "bettong.hourly-claim/1"
        and claim["contract"] == contract["content_sha256"]
        and claim["engine"] == engine
        and claim["selection"] == input_pins["review"]
        and claim["plan"] == stream_plan.hourly_plan(contract)["digest"]
        and _equal(
            claim["inputs"],
            {
                k: input_pins[k]
                for k in ("sources", "registry", "stream_inventory", "stream_frame", "stream_truth")
            },
        )
        and claim["supersedes"] is None
        and _hash(claim["results"])
    )
    qualified = next((e for e in reversed(events[: seq - 1]) if e["phase"] == "qualify_investigation"), None)
    _require(
        qualified is not None
        and qualified["status"] == "ok"
        and qualified["investigation"] == contract["investigation"]
        and qualified["engine"] == engine
        and _equal({**qualified["inputs"], **qualified["outputs"]}, inputs)
    )
    _require(
        all(
            e["phase"] not in ("open_correction", "promote_publication")
            and not (
                e["status"] == "ok" and e["phase"] in ("build_publication_candidate", "attest_publication")
            )
            for e in events[: seq - 1]
        )
    )
    retry_inputs = {"contract": contract["content_sha256"], **pins}
    _require(
        all(
            e["phase"] == "attest_publication"
            and e["status"] == "failed"
            and (
                (e.get("error") or {}).get("code") in ("interrupted", "write_failed")
                or (
                    e.get("action") == "check hourly formatter"
                    and (e.get("error") or {}).get("code") == "stream_formatter_unsupported"
                )
                or (
                    e.get("action") == "check hourly commitment"
                    and (e.get("error") or {}).get("code") in ("candidate_mismatch", "same_session")
                )
            )
            and e["actor"]["role"] == "verifier"
            and e["investigation"] == contract["investigation"]
            and e["engine"] == engine
            and e["outputs"] == {}
            and _equal(e["inputs"], retry_inputs)
            for e in events[seq:]
        )
    )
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
    """Validate a subject from a complete, already verified ledger event list."""
    try:
        return _validate(events, pins, contract, manifest, trusted_claim, trusted_head, session)
    except (KeyError, TypeError, IndexError):
        _require(False)
        raise AssertionError("unreachable") from None
