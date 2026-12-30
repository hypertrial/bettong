"""Retain and independently replay an authenticated conclusion on the installed checker.

Internal host boundary. The host authenticates the live grant, execution, scope,
plan origins, policy, exact evidence and authorized request before returning pins.
It owns the serialized operation, usage reservation and immutable storage. Pins
must come from the independent host context, never from an incoming receipt.
No operation here searches for a solution or grants approval to a finding.
"""

import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from bettong.canonical import canonical_json_bytes, digest_of, seal_record, sha256_hex, verify_seal
from bettong.engine import installed_engine, installed_proof
from bettong.errors import BlockedError, PolicyDeniedError, PreconditionError
from bettong.leanbridge import CheckerTimeout, _conclusion_frames, _frame_object


@dataclass(frozen=True, slots=True)
class Pins:
    """Host-authenticated immutable bindings. Only the request byte pin includes its LF."""

    execution_freeze: str
    request_sha256: str
    plan_sha256: str
    claim_digest: str
    limits_digest: str
    build_digest: str
    evidence_digests: tuple[str, ...]
    receipt_digest: str | None = None


Authority = Callable[[], Pins]
Retain = Callable[[str, bytes], bool]


def _binding() -> BlockedError:
    return BlockedError("Conclusion binding mismatch.", code="conclusion_binding")


def _hex(value: object) -> bool:
    return type(value) is str and re.fullmatch("[0-9a-f]{64}", value) is not None


def _live(authorize: Authority, expected: Pins | None = None) -> Pins:
    try:
        current = authorize()
        if type(current) is Pins and (expected is None or current == expected):
            return current
    except Exception:
        pass
    raise PolicyDeniedError("Host authorization denied.", code="host_denied")


def _request(frame: bytes, pins: Pins) -> dict[str, Any]:
    if type(frame) is not bytes or not 0 < len(frame) <= 2097152:
        raise BlockedError("Request exceeds transport limit.", code="conclusion_limit")
    if sha256_hex(frame) != pins.request_sha256:
        raise _binding()
    value = _frame_object(frame, "conclusion_invalid")
    plan = value.get("plan")
    limits = value.get("limits")
    evidence = pins.evidence_digests
    if (
        not verify_seal(value)
        or not _hex(pins.execution_freeze)
        or value.get("execution_freeze") != pins.execution_freeze
        or type(plan) is not dict
        or not verify_seal(plan)
        or digest_of(plan) != pins.plan_sha256
        or type(value.get("claim")) is not dict
        or digest_of(value["claim"]) != pins.claim_digest
        or type(limits) is not dict
        or digest_of(limits) != pins.limits_digest
        or type(evidence) is not tuple
        or not 1 <= len(evidence) <= 65536
        or not all(_hex(digest) for digest in evidence)
        or tuple(sorted(set(evidence))) != evidence
    ):
        raise _binding()
    if type(limits.get("timeout_ms")) is not int or not 0 < limits["timeout_ms"] <= 60000:
        raise BlockedError("Invalid checker deadline.", code="conclusion_limit")
    return value


def _installation(pins: Pins) -> tuple[str, str, str]:
    try:
        engine = installed_engine()
        proof = installed_proof(engine)
        joint = proof["joint_theorems"]
        if (
            digest_of(proof) == pins.build_digest
            and joint["semantics"] == "joint-linear/1"
            and _hex(joint["map_sha256"])
            and _hex(proof["checker"])
        ):
            return str(engine.path.with_name("bettong-check")), proof["checker"], joint["map_sha256"]
    except (PreconditionError, KeyError, TypeError, OSError):
        pass
    raise BlockedError("Unverified conclusion installation.", code="conclusion_installation")


def _remaining(deadline: float) -> int:
    milliseconds = int((deadline - time.monotonic()) * 1000)
    if milliseconds <= 0:
        raise CheckerTimeout("Checker deadline expired.", code="conclusion_checker_timeout")
    return milliseconds


def _run(
    frame: bytes,
    pins: Pins,
    authorize: Authority,
    started: float,
    retain: Retain | None,
    restored: tuple[dict[str, Any], dict[str, Any]] | None = None,
) -> tuple[bytes, bytes]:
    request = _request(frame, pins)
    deadline = started + request["limits"]["timeout_ms"] / 1000

    def live() -> int:
        _live(authorize, pins)
        return _remaining(deadline)

    def persist(kind: str, data: bytes) -> None:
        if retain is not None:
            live()
            if retain(kind, data) is not True:
                raise _binding()

    live()
    path, checker, proof_map = _installation(pins)

    def for_reply(reply: dict[str, Any]) -> dict[str, Any]:
        return seal_record(
            {
                "schema": "bettong.conclusion-receipt/1",
                "execution_freeze": pins.execution_freeze,
                "request_digest": request["digest"],
                "response_digest": reply["digest"],
                "claim_digest": pins.claim_digest,
                "plan_digest": request["plan"]["digest"],
                "checker_digest": checker,
                "proof_map_digest": proof_map,
                "build_receipt_digest": pins.build_digest,
                "semantics": "joint-linear/1",
                "evidence_digests": list(pins.evidence_digests),
                "disposition": "accepted" if reply["accepted"] else "refused",
            }
        )

    if restored is not None:
        saved, stored_answer = restored
        if (
            type(stored_answer.get("accepted")) is not bool
            or stored_answer.get("request_digest") != request["digest"]
            or stored_answer.get("claim_digest") != pins.claim_digest
            or canonical_json_bytes(for_reply(stored_answer)) != canonical_json_bytes(saved)
        ):
            raise _binding()
    persist("request", frame)
    (reply,) = _conclusion_frames(path, checker, [frame], live())
    live()
    if _installation(pins) != (path, checker, proof_map):
        raise _binding()
    receipt = for_reply(reply)
    answer = canonical_json_bytes(reply) + b"\n"
    record = canonical_json_bytes(receipt) + b"\n"
    persist("response", answer)
    persist("receipt", record)
    live()
    return answer, record


def check(frame: bytes, *, authorize: Authority, retain: Retain) -> bytes:
    """Publish the receipt last. Retain must confirm durable, idempotent writes."""
    started = time.monotonic()
    pins = _live(authorize)
    if pins.receipt_digest is not None:
        raise _binding()
    if not callable(retain):
        raise _binding()
    _, receipt = _run(frame, pins, authorize, started, retain)
    return receipt


def replay(frame: bytes, response: bytes, receipt: bytes, *, authorize: Authority) -> bytes:
    """Check the independent receipt pin and require byte-identical offline replay."""
    started = time.monotonic()
    pins = _live(authorize)
    if (
        type(receipt) is not bytes
        or len(receipt) > 8 << 20
        or type(response) is not bytes
        or len(response) > 1 << 20
    ):
        raise BlockedError("Replay exceeds transport limit.", code="conclusion_limit")
    saved = _frame_object(receipt, "conclusion_binding")
    answer = _frame_object(response, "conclusion_binding")
    if (
        not _hex(pins.receipt_digest)
        or not verify_seal(saved)
        or saved["digest"] != pins.receipt_digest
        or not verify_seal(answer)
        or saved.get("response_digest") != answer["digest"]
    ):
        raise _binding()
    actual = _run(frame, pins, authorize, started, None, (saved, answer))
    if actual != (response, receipt):
        raise _binding()
    return receipt
