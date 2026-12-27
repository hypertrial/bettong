"""Validate an externally pinned retrospective review of population evidence.

This binds a reviewer’s judgment and supplied evidence; it does not recompute raw
sources, authorize promotion, or establish that the judgment is correct. Coverage
counts describe same-grain, mutually exclusive dispositions independently assigned
by the caller; accounting alone does not establish their truth.
"""

import hashlib
import re
from collections.abc import Mapping
from dataclasses import asdict
from typing import Any

from bettong.canonical import canonical_json_bytes, digest_of, loads_strict
from bettong.errors import BettongError, ValidationError
from bettong.ledger import Actor
from bettong.population import Projection, Search, _require, _validate

_LABELS = frozenset({"inventory", "coverage", "decoding", "coordinates", "findings", "controls"})
_DIGEST = re.compile(r"[0-9a-f]{64}\Z")
_MAX_REVIEW = 65536
_MAX_COVERAGE = 1048576
_MAX_EVIDENCE = 64 * 1024 * 1024


def _text(value: object, limit: int = 256) -> bool:
    return (
        type(value) is str
        and 0 < len(value) <= limit
        and bool(value.strip())
        and not any(ord(c) < 32 for c in value)
    )


def _json(raw: bytes) -> Any:
    try:
        value = loads_strict(raw)
        _require(raw == canonical_json_bytes(value))
        return value
    except (BettongError, ValueError, TypeError, RecursionError):
        raise ValidationError("Invalid review JSON.", code="population_invalid") from None


def _coverage(raw: bytes, spec: Search) -> None:
    _require(len(raw) <= _MAX_COVERAGE)
    value = _json(raw)
    _require(type(value) is dict and set(value) == {"schema", "targets", "candidates", "documented_gaps"})
    _require(value["schema"] == "bettong.population.coverage/2")
    gaps = value["documented_gaps"]
    _require(type(gaps) is list and len(gaps) <= 4096 and all(_text(g, 1024) for g in gaps))
    _require(len(set(gaps)) == len(gaps))
    for name, pin in (("targets", spec.targets), ("candidates", spec.candidates)):
        counts = value[name]
        _require(
            type(counts) is dict
            and set(counts)
            == {"projection_rows", "raw_total", "retained", "excluded", "unexplained", "exclusion_reasons"}
        )
        reasons = counts["exclusion_reasons"]
        _require(type(reasons) is dict and len(reasons) <= 1024)
        _require(all(_text(k) and k.isprintable() for k in reasons))
        _require(all(type(n) is int and 0 < n < 2**63 for n in reasons.values()))
        _require(
            all(
                type(counts[k]) is int and 0 <= counts[k] < 2**63
                for k in ("projection_rows", "raw_total", "retained", "excluded", "unexplained")
            )
        )
        _require(sum(reasons.values()) == counts["excluded"])
        _require(
            counts["projection_rows"] == pin.rows
            and counts["retained"] == pin.rows
            and counts["raw_total"] == counts["retained"] + counts["excluded"]
            and counts["unexplained"] == 0
        )


def check_review(
    review: bytes,
    trusted: str,
    *,
    spec: Search,
    investigation: str,
    candidate_head: str,
    operator: Actor,
    verifier: Actor,
    reviewer: Actor,
    evidence: Mapping[str, bytes],
) -> str:
    """Check a pinned review and return its digest; invalid inputs raise population_invalid.

    Evidence labels represent independent external judgments. This check authenticates
    their bytes and coverage accounting; it does not verify their substantive claims.
    """
    _require(type(spec) is Search)
    _require(type(spec.targets) is Projection and type(spec.candidates) is Projection)
    _validate(spec)
    _require(type(review) is bytes and 0 < len(review) <= _MAX_REVIEW)
    _require(type(trusted) is str and _DIGEST.fullmatch(trusted) is not None)
    _require(hashlib.sha256(review).hexdigest() == trusted)
    _require(
        _text(investigation) and type(candidate_head) is str and _DIGEST.fullmatch(candidate_head) is not None
    )
    actors = (operator, verifier, reviewer)
    _require(all(type(a) is Actor for a in actors))
    _require(tuple(a.role for a in actors) == ("operator", "verifier", "falsifier"))
    _require(all(_text(a.agent_id) and _text(a.session_id) for a in actors))
    _require(len({a.agent_id for a in actors}) == len({a.session_id for a in actors}) == 3)
    _require(isinstance(evidence, Mapping) and set(evidence) == _LABELS)
    value = _json(review)
    _require(
        type(value) is dict
        and set(value)
        == {
            "schema",
            "investigation",
            "candidate_head",
            "contract",
            "provenance",
            "targets",
            "candidates",
            "reviewer",
            "decision",
            "evidence",
        }
    )
    _require(
        value["schema"] == "bettong.population.review/1"
        and value["investigation"] == investigation
        and value["candidate_head"] == candidate_head
        and value["contract"] == digest_of({"schema": "bettong.population/1", **asdict(spec)})
        and value["provenance"] == spec.provenance
        and canonical_json_bytes(value["targets"]) == canonical_json_bytes(asdict(spec.targets))
        and canonical_json_bytes(value["candidates"]) == canonical_json_bytes(asdict(spec.candidates))
        and value["reviewer"] == reviewer.to_dict()
        and value["decision"] == "PASS"
    )
    pins = value["evidence"]
    _require(type(pins) is dict and set(pins) == _LABELS)
    for label in _LABELS:
        data = evidence[label]
        pin = pins[label]
        _require(type(data) is bytes and 0 < len(data) <= _MAX_EVIDENCE)
        _require(type(pin) is str and _DIGEST.fullmatch(pin) is not None)
        _require(hashlib.sha256(data).hexdigest() == pin)
        if label == "coverage":
            _coverage(data, spec)
    return trusted
