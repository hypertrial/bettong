"""Projection of fully replayed, first-exposure hourly results. No promotion authority."""

import hashlib
import time
from collections import Counter
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from bettong import audit, stream_decisions
from bettong.headline import Headline
from bettong.ledger import Ledger
from bettong.second import listed_sha256
from bettong.store import Store
from bettong.stream import _CLAIMS, _hash, _require
from bettong.stream_lifecycle import retained_edition

if TYPE_CHECKING:
    from bettong.stream_correction import Request
    from bettong.stream_successor import Archive


@dataclass
class _OtherChecks:
    """Count the exact other-claim allocation independently from the checker queue."""

    units: int = 0
    maximum: int = 0
    mean: int = 0
    pending: tuple[bytes, bytes] | None = None

    def consume(self, block: bytes) -> None:
        if self.units == 10000:
            return
        for line in block.split(b"\n"):
            unit, claim, verdict, _ = line.split(b"\t", 3)
            if self.pending is None:
                _require(claim == b"daily-max")
                self.pending = unit, verdict
                continue
            key, maximum = self.pending
            self.pending = None
            _require(claim == b"daily-mean" and unit == key)
            if b"UNSAT" in (maximum, verdict) or b"SAT" not in (maximum, verdict):
                continue
            self.units += 1
            self.maximum += maximum == b"SAT"
            self.mean += verdict == b"SAT"
            if self.units == 10000:
                return

    def reconcile(self, lean: dict[str, Any]) -> None:
        _require(self.pending is None and self.units == lean["other_units"])
        for key, expected in (("daily-max", self.maximum), ("daily-mean", self.mean)):
            coverage = lean["by_claim"][key]
            _require(coverage["completed"] == expected + 2 * coverage["contradictions"])


def _wider(
    path: Path, result: dict[str, Any], deadline: float, other: _OtherChecks | None = None
) -> dict[str, int]:
    """Count the two allowed wider-flag forms over the exact logical bytes authenticated by Rust.

    Replay has already checked every field, both complete frames, ordering, EOF
    and the logical tree. Bind this projection to the same bytes without CSV
    coercion. The closed profile has tab-free unit IDs and no quoted fields.
    """
    import pyarrow as pa

    patterns = {
        key: b"\t" + key.encode("ascii") + b"\tUNSAT\t\tfails\t\tfits\t\tfits_wider" for key in _CLAIMS
    }
    totals = dict.fromkeys(_CLAIMS, 0)
    digest = hashlib.sha256()
    tail = b""
    rows = length = 0
    maximum = result["units"] * 2048
    with pa.input_stream(str(path), compression="zstd") as source:
        while block := source.read(min(1 << 18, maximum + 1 - length)):
            length += len(block)
            _require(length <= maximum and time.monotonic() < deadline)
            digest.update(block)
            body, sep, tail = (tail + block).rpartition(b"\n")
            _require(len(tail) < 2048)
            if sep:
                if other is not None:
                    other.consume(body)
                rows += body.count(b"\n") + 1
                for key, pattern in patterns.items():
                    totals[key] += body.count(pattern)
    _require(not tail and digest.hexdigest() == result["decision_sha256"] and rows == result["pairs"])
    return totals


def _attempts(events: list[dict[str, Any]], seq: int) -> list[dict[str, Any]]:
    """An early review denied before acquiring any inputs established no result."""
    return [
        event
        for event in events[seq:]
        if not (
            event["phase"] in ("review_sheets", "review_contradictions", "build_publication_candidate")
            and event.get("status") == "failed"
            and (event.get("error") or {}).get("code") == "phase_out_of_order"
            and event.get("outputs") == {}
            and set(event.get("inputs", {})) == {"contract"}
        )
    ]


def audit_suffix(events: list[dict[str, Any]], seq: int) -> bool:
    """A new audit may only follow prior audits and precondition refusals."""
    return all(event["phase"] == "build_audit_report" for event in _attempts(events, seq))


def qualification_suffix(events: list[dict[str, Any]], seq: int) -> bool:
    """Only the latest successful audit and attempts to qualify it may follow."""
    suffix = _attempts(events, seq)
    while suffix and suffix[-1]["phase"] == "qualify_investigation":
        suffix.pop()
    return bool(suffix and suffix[-1]["status"] == "ok" and audit_suffix(suffix, 0))


def retryable_candidate(event: dict[str, Any], *, corrected: bool = False) -> bool:
    """The caller separately requires an exact match of the qualified input set."""
    return (
        event["phase"] == "build_publication_candidate"
        and (
            event.get("outputs", {}).keys() == {"build_publication_candidate_charge"}
            and _hash(event["outputs"]["build_publication_candidate_charge"])
            and event.get("actor", {}).get("role") == "operator"
            if corrected
            else event.get("outputs") == {}
        )
        and (
            (
                event.get("action") == "check hourly formatter"
                and event.get("status") == "failed"
                and (event.get("error") or {}).get("code") == "stream_formatter_unsupported"
                and event.get("actor", {}).get("role") == "operator"
            )
            or (
                corrected
                and event.get("status") == "failed"
                and (event.get("error") or {}).get("code") == "store_cap_exceeded"
            )
            or (event.get("status"), (event.get("error") or {}).get("code"))
            in {
                ("blocked", "contradictions_unreviewed"),
                ("blocked", "contradiction_in_doubt"),
                ("failed", "interrupted"),
                ("failed", "write_failed"),
            }
        )
    )


def review_suffix(events: list[dict[str, Any]], seq: int, *, corrected: bool = False) -> bool:
    """Review attempts may follow a successful qualification, including partial submissions."""
    suffix = _attempts(events, seq)
    while suffix and (
        suffix[-1]["phase"] in ("review_sheets", "review_contradictions")
        or retryable_candidate(suffix[-1], corrected=corrected)
    ):
        suffix.pop()
    return bool(
        suffix
        and suffix[-1]["phase"] == "qualify_investigation"
        and suffix[-1]["status"] == "ok"
        and qualification_suffix(suffix, 0)
    )


@dataclass
class Verification:
    """Carry one authenticated candidate through the complete audit and fresh draw."""

    events: list[dict[str, Any]]
    commitment: dict[str, Any]
    charge: Callable[[int], None]
    sample: dict[str, Any] | None = None

    def before(self, events: list[dict[str, Any]]) -> list[dict[str, Any]]:
        seq = self.commitment["seq"]
        _require(self.sample is None and events == self.events and 1 < seq <= len(events))
        _require(events[seq - 1] == self.commitment)
        return events[: seq - 1]


def build(
    store: Store,
    ledger: Ledger,
    terminal: Mapping[str, Any],
    work: Path,
    *,
    workers: int,
    deadline: float,
    window: str,
    example: Mapping[str, Any],
    restrictions: list[dict[str, Any]],
    select: Callable[[Path, Path, dict[str, Any]], None] | None = None,
    reviewing: bool = False,
    verification: Verification | None = None,
    replay: tuple[str, str, dict[str, Any]] | None = None,
    prior: "Request | Archive | None" = None,
) -> dict[str, Any]:
    """Build a private audit from recomputation and verify the transition for a correction."""
    _require(type(window) is str and bool(window.strip()) and len(window) <= 4096)
    _require(not restrictions)
    events = ledger.events()
    contract, pins, marker, manifest = stream_decisions._anchor(store, events, terminal)
    terminal_event = events[terminal["seq"] - 1]
    corrected = "stream_history" in pins
    _require((prior is not None) == corrected)
    earlier = None
    if corrected:
        from bettong import stream_successor

        assert prior is not None
        _require(isinstance(prior, stream_successor.Archive) == (replay is not None))
        if verification is not None:
            committed = verification.commitment
            _require(
                committed["inputs"]["stream_history"] == pins["stream_history"]
                and committed["inputs"]["supersedes"] == prior.trust.edition
                and committed["inputs"]["stream_transition"] == terminal_event["outputs"]["stream_transition"]
                and committed["inputs"]["stream_selection"] == pins["stream_selection"]
                and "build_publication_candidate_charge" in committed["outputs"]
            )
        _require(stream_successor.anchor(store, events, terminal) == (contract, pins, marker, manifest))
        deadline = min(deadline, prior.deadline)
        earlier = stream_successor.predecessor(
            store, events[: terminal["seq"] - 2], contract, pins, prior, workers, deadline
        )
    prefix = events
    if replay is not None:
        candidate_hash, verifier_hash, receipt = replay
        _require(
            verification is None
            and reviewing
            and select is not None
            and events[-1]["phase"] == "attest_publication"
            and events[-1]["status"] == "ok"
            and events[-1]["hash"] == verifier_hash
            and receipt["ledger_ref"] == candidate_hash
        )
        candidate = next((e for e in events if e["hash"] == candidate_hash), None)
        _require(
            candidate is not None
            and candidate["phase"] == "build_publication_candidate"
            and candidate["status"] == "ok"
        )
        assert candidate is not None
        prefix = events[: candidate["seq"] - 1]
    if verification is not None:
        _require(reviewing and select is not None)
        prefix = verification.before(events)
    _require(
        audit_suffix(prefix, terminal["seq"])
        if select is None
        else (
            review_suffix(prefix, terminal["seq"], corrected=corrected)
            if reviewing
            else qualification_suffix(prefix, terminal["seq"])
        )
    )
    edition = retained_edition(contract, store, pins)
    headline = Headline(contract)
    claims = {
        claim["id"]: {**dict.fromkeys(audit.COUNT_NAMES, 0), "check": claim["check"]}
        for claim in contract["claims"]
    }
    _require(set(claims) == set(_CLAIMS))
    totals = dict.fromkeys(audit.COUNT_FOR, 0)
    reasons: Counter[str] = Counter()

    other = _OtherChecks() if verification is not None or replay is not None else None

    def account(result: dict[str, Any], path: Path) -> None:
        wider = _wider(path, result, deadline, other)
        for key, n in result["counts"].items():
            claim, kind, *reason = key.split("/")
            projection = headline.claims[claim]
            if kind == "decided_with_gaps":
                projection[kind] += n
                continue
            if reason[0]:
                reasons[key] += n
            totals[kind] += n
            claims[claim][audit.COUNT_FOR[kind]] += n
            claims[claim]["processed"] += n
            projection["units"] += n
            projection[
                {"SAT": "fits", "UNSAT": "contradicts", "UNKNOWN": "undecided", "UNAVAILABLE": "unavailable"}[
                    kind
                ]
            ] += n
        for name in _CLAIMS:
            _require(wider[name] <= result["counts"].get(name + "/UNSAT/", 0))
            headline.claims[name]["fits_wider"] += wider[name]

    count, sample = stream_decisions._recompute(
        store,
        ledger,
        terminal,
        work,
        workers,
        deadline,
        sample=verification is not None,
        commitment=verification.commitment if verification else None,
        charge=verification.charge if verification else None,
        observe=account,
        select=select,
        **({"reserve": prior.reserve} if corrected and prior is not None else {}),
    )
    _require(count == edition.units * 2 and ledger.events() == events)
    for name in _CLAIMS:
        projection = headline.claims[name]
        _require(
            claims[name]["processed"] == edition.units
            and set(projection["fits_by_reading"]) == {"kept-hours"}
        )
        claims[name]["expected"] = edition.units
        projection["fits_by_reading"]["kept-hours"] = projection["best_single"] = projection["fits"]
        projection["firm"] = projection["contradicts"] - projection["fits_wider"]
    expected = dict.fromkeys(_CLAIMS, edition.units)
    report = {
        "schema": "bettong.hourly-first-audit/1",
        "investigation": contract["investigation"],
        "contract_content_sha256": contract["content_sha256"],
        "terminal": dict(terminal),
        "inputs": {**pins, "results_started": marker, "stream_results": manifest},
        "edition": edition.digest(),
        "engine": edition.engine,
        "plan": edition.plan,
        "restricted": bool(restrictions),
        "restrictions": restrictions,
        "frame": {"kind": audit.FRAME_KIND[contract["mode"]], "window": window, "expected": expected},
        "second_reader": {
            "program_sha256": listed_sha256(contract["second_reader"]["files"]),
            "rows": {"daily": edition.units, "hourly": edition.rows},
            "pairs": expected,
            "verdicts": {},
        },
        "claims": claims,
        "counts": audit._total(claims),
        "verdict_totals": totals,
        "reasons": dict(reasons),
        "headline": headline.result(),
        "documents": audit._documents(contract),
        "example": dict(example),
    }
    if corrected:
        from bettong import stream_successor

        assert earlier is not None
        transition = stream_successor.transition(
            store,
            earlier,
            {**pins, "results_started": marker, "stream_results": manifest},
            contract,
            deadline,
        )
        _require(store.get_asset(terminal_event["outputs"]["stream_transition"]) == transition)
        _require(ledger.events() == events and events[terminal["seq"] - 1] == terminal_event)
        report["schema"] = "bettong.hourly-corrected-audit/1"
        report["transition"] = transition
        report["inputs"].update(
            {key: terminal_event["outputs"][key] for key in ("stream_transition", "check_population_charge")}
        )
    report["failures"] = audit.gate_failures(report, contract, claims)
    _require(time.monotonic() < deadline)
    if verification is not None:
        _require(sample is not None and other is not None)
        assert other is not None and sample is not None
        other.reconcile(sample["lean"])
        verification.sample = sample
    if replay is not None:
        assert other is not None
        other.reconcile(replay[2]["sample"]["lean"])
    return report


def admit(
    store: Store,
    contract: Mapping[str, Any],
    pins: Mapping[str, str],
    workers: int,
    deadline: float,
    *,
    extra: int = 0,
) -> int:
    """Bound simultaneous private input, compressed answer and protocol file copies."""
    from bettong.errors import PolicyDeniedError
    from bettong.stream_lifecycle import _raw, _size, source_map

    store.require_writer()
    edition = retained_edition(contract, store, pins)
    sparse = source_map(contract, store, pins)
    columns = store.get_asset(pins["stream_columns"])["parts"]
    _require(0 < len(columns) <= 100_000 and type(workers) is int and workers > 0)
    maximum = 0
    for files in columns:
        _require(time.monotonic() < deadline)
        maximum = max(maximum, _size(store, files, sparse))
    # The writer lock keeps other store operations out until replay scratch is released.
    answer = 0
    for row in stream_decisions._pack(store, pins["stream_results"], edition, deadline):
        _require(time.monotonic() < deadline)
        answer = max(answer, _raw(store, row["result"]["artifact"]["sha256"]).lstat().st_size)
    width = min(workers, len(columns), 8)
    while True:
        try:
            native = max(part.part.units for part in edition.parts) * 4096 if sparse else 0
            store._reserve(extra + width * (maximum + max(answer, native) + 131072) + 131072)
            return width
        except PolicyDeniedError as error:
            if error.code != "store_cap_exceeded" or width == 1:
                raise
            width -= 1
