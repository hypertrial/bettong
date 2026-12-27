"""Deterministic private candidate for a fully revalidated hourly correction."""

import time
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from bettong import stream_candidate, stream_csv, stream_decisions, stream_plan
from bettong.canonical import digest_of
from bettong.store import Store
from bettong.stream import _hash, _require
from bettong.stream_lifecycle import retained_edition


def build(
    store: Store,
    contract: dict[str, Any],
    pins: Mapping[str, str],
    reviews: dict[str, Any],
    head: dict[str, Any],
    deadline: float,
    *,
    work: Path,
    reserve: Callable[[int], None],
) -> dict[str, Any]:
    """Build a corrected candidate after independent history and review revalidation."""
    _require(time.monotonic() < deadline and stream_plan.on_demand(contract))
    _require(
        type(head) is dict
        and set(head) == {"seq", "hash"}
        and type(head["seq"]) is int
        and head["seq"] > 0
        and _hash(head["hash"])
    )
    _require(all(_hash(value) for value in pins.values()))
    audit = store.get_asset(pins["stream_audit"])
    qualification = store.get_asset(pins["stream_qualification"])
    opening = store.get_asset(pins["stream_history"])
    transition = store.get_asset(pins["stream_transition"])
    selection = store.get_asset(pins["stream_selection"])
    for name in (
        "build_audit_report_charge",
        "qualify_investigation_charge",
        "check_population_charge",
        "review",
    ):
        store.check_asset(pins[name])
    edition = retained_edition(contract, store, pins)
    previous = opening["predecessor"]
    _require(
        audit["schema"] == "bettong.hourly-corrected-audit/1"
        and qualification["schema"] == "bettong.hourly-corrected-qualification/1"
        and qualification["contract"] == audit["contract_content_sha256"] == contract["content_sha256"]
        and audit["edition"] == edition.digest()
        and audit["plan"] == edition.plan
        and audit["engine"] == edition.engine
        and audit["inputs"].items() <= pins.items()
        and qualification["audit"] == pins["stream_audit"]
        and qualification["results"] == pins["stream_results"]
        and qualification["review"] == pins["review"]
        and qualification["replay"] == edition.units * 2
        and audit["counts"]["processed"] == audit["counts"]["expected"] == edition.units * 2
        and opening["schema"] == "bettong.hourly-correction-opening/1"
        and opening["contract"] == contract["content_sha256"]
        and previous["schema"] == "bettong.hourly-exposure/1"
        and previous["subject"]["edition"] == pins["supersedes"]
        and _hash(previous["subject"]["claim"])
        and all(_hash(previous[k]) for k in ("results", "golden", "contract", "reviews"))
        and transition == audit["transition"]
        and transition["schema"] == "bettong.hourly-transition/1"
        and transition["history"] == pins["stream_history"]
        and transition["selection"] == pins["stream_selection"]
        and transition["marker"] == pins["results_started"]
        and transition["results"] == pins["stream_results"]
        and selection["schema"] == "bettong.changed-sites/1"
        and selection["original"] == previous["bindings"]["stream_inventory"]
        and selection["corrected"] == pins["stream_inventory"]
        and time.monotonic() < deadline
    )
    changes = transition["changes"]
    _require(type(changes) is dict and set(changes) == {"daily-max", "daily-mean"})
    for value in changes.values():
        _require(type(value) is dict and set(value) == {"data_changed", "verdict_changed"})
        _require(type(value["data_changed"]) is int and value["data_changed"] * 100 == edition.units)
        _require(
            type(value["verdict_changed"]) is int and 0 <= value["verdict_changed"] <= value["data_changed"]
        )
    root = stream_candidate._logical_root(
        stream_decisions._pack(store, pins["stream_results"], edition, deadline), len(edition.parts)
    )
    logical_audit = {key: value for key, value in audit.items() if key != "transition"}
    body = stream_candidate.claim(logical_audit, qualification, reviews, root)
    body["schema"] = "bettong.hourly-corrected-claim/1"
    body["supersedes"] = previous["subject"]["claim"]
    body["transition"] = {
        "previous_results": previous["results"],
        "previous_golden": previous["golden"],
        "previous_contract": previous["contract"],
        "previous_reviews": previous["reviews"],
        "shared_unit_marks": opening["shared_unit_marks"],
        "selection": pins["stream_selection"],
        "changes": transition["changes"],
    }
    body["csv_delivery"] = "on-demand-v1"
    body["evidence_csv"] = stream_csv.descriptor(
        store, contract, pins, deadline=deadline, work=work, reserve=reserve
    )
    _require(time.monotonic() < deadline)
    return {
        "schema": "bettong.hourly-corrected-candidate/1",
        "status": "candidate",
        "head": head,
        "bindings": dict(pins),
        "claim_digest": digest_of(body),
        "claim": body,
    }


def verification_receipt(
    manifest: dict[str, Any],
    event: dict[str, Any],
    sample: dict[str, Any] | None,
    reread: dict[str, Any],
    session: str,
    head: dict[str, Any],
    checker: str,
) -> dict[str, Any]:
    """Bind full current coverage to the predecessor and the checked transition."""
    body, pins = manifest["claim"], manifest["bindings"]
    _require(
        manifest["schema"] == "bettong.hourly-corrected-candidate/1"
        and body["schema"] == "bettong.hourly-corrected-claim/1"
        and _hash(body["supersedes"])
        and body["transition"]["selection"] == pins["stream_selection"]
        and event["inputs"] == {"contract": body["contract"], **pins}
        and _hash(event["outputs"]["build_publication_candidate_charge"])
        and type(reread["parts"]) is int
        and reread["parts"] > 0
    )
    receipt = stream_candidate.verification_receipt(manifest, event, sample, reread, session, head, checker)
    return {
        **receipt,
        "schema": "bettong.hourly-corrected-verification/1",
        "predecessor": {"edition": pins["supersedes"], "claim": body["supersedes"]},
        "transition": pins["stream_transition"],
        "agreements": pins["stream_agreements"],
        "evidence_csv": body["evidence_csv"],
    }
