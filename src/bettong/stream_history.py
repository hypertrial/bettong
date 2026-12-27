"""Reconstruct the first hourly exposure from an independently trusted promotion.

This is a read-only prerequisite for a correction. A snapshot is evidence of
which history was read, never a replacement for revalidating it from the store.
"""

import time
from collections.abc import Callable
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from bettong import history, stream_kit, stream_plan, stream_promoted
from bettong.canonical import digest_of
from bettong.contracts import reading_bases, reading_fields, validate_contract
from bettong.ledger import Ledger
from bettong.store import Store
from bettong.stream import _require

Row = dict[str, Any]


@dataclass(frozen=True)
class _Basis:
    bases: dict[str, dict[str, str]]
    timeout: int


def _basis(contract: Row) -> _Basis:
    return _Basis(reading_bases(contract), contract["solver"]["timeout_seconds"])


def _exposure(checked: stream_promoted._Checked, report: Row) -> Row:
    inputs = checked.inputs
    prior = inputs.contract
    pins = inputs.pins
    events = checked.events
    marker = events[inputs.terminal["seq"] - 2]
    claim = checked.edition["claim"]
    validate_contract(prior)
    stream_plan.hourly_plan(prior)
    _require(
        marker["hash"] == pins["results_started"]
        and marker["phase"] == "results_started"
        and marker["status"] == "ok"
        and claim["supersedes"] is None
        and not any(e["phase"] == "open_correction" for e in events)
        and [e for e in events if e["phase"] == "results_started"] == [marker]
        and report["unproven"] == 0
        and report["recomputed"] == inputs.audit["counts"]["expected"] > 0
    )
    basis = _basis(prior)
    return {
        "schema": "bettong.hourly-exposure/1",
        "investigation": prior["investigation"],
        "contract": prior["content_sha256"],
        "version": prior["version"],
        "head": {"seq": len(events), "hash": events[-1]["hash"]},
        "marker": marker["hash"],
        "terminal": inputs.terminal,
        "subject": {
            key: report[key]
            for key in ("claim", "candidate", "verification", "edition", "promotion", "inventory", "engine")
        },
        "bindings": checked.edition["bindings"],
        "results": claim["results"],
        "golden": digest_of(prior["regression"]),
        "reviews": digest_of(claim["reviews"]),
        "restrictions": inputs.audit["restrictions"],
        "basis": asdict(basis),
        "fields": {
            name: {key: sorted(values) for key, values in reading_fields(prior, name).items()}
            for name in basis.bases
        },
    }


@stream_kit._guard
def replay_predecessor(
    store: Store,
    ledger: Ledger,
    trust: stream_promoted.Trust,
    work: Path,
    *,
    inventory: str,
    delivery: Path | None,
    workers: int,
    deadline: float,
    reserve: Callable[[int], None],
    archived: bool = False,
) -> Row:
    """Recompute the exact trusted first edition, then bind its exposure and complete prefix."""
    report, checked = stream_promoted._replay(
        store,
        ledger,
        trust,
        work,
        inventory=inventory,
        delivery=delivery,
        workers=workers,
        deadline=deadline,
        reserve=reserve,
        archived=archived,
    )
    exposure = _exposure(checked, report)
    _require(ledger.events() == checked.events and time.monotonic() < deadline)
    return {"exposure": exposure, "replay": report}


def common_marks(prior: Row, current: Row) -> Row:
    """Reading marks for units present in both fully validated, all-claims hourly frames.

    These marks cannot be applied to a newly added unit or to a rule replacement.
    The caller verifies actual frame membership and prior golden pairs separately.
    """
    for contract in (prior, current):
        validate_contract(contract)
        _require(contract["mode"] == "frozen")
        stream_plan.hourly_plan(contract)
    _require(
        prior["investigation"] == current["investigation"]
        and current["version"] > prior["version"]
        and not current.get("replaces")
    )
    before, now = _basis(prior), _basis(current)
    return {
        claim: asdict(
            history.match_readings(
                claim, (tuple(before.bases),), tuple(now.bases), before=(before,), now=now, corrections={}
            )
        )
        for claim in now.bases
    }
