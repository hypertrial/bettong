"""Builders for one minimal valid instance of each of the ten Bettong kinds, plus path edit helpers.

Every builder returns a fresh dict, so callers may mutate the result. Names are synthetic and hosts end in
.example. Evidence is sealed with seal_record; other kinds carry fixed lowercase digests. Later suites import
these builders, so keep them valid against the schemas and free of domain names.
"""

import copy
from collections import Counter
from collections.abc import Callable, Iterable, Mapping, Sequence
from typing import Any

from bettong.canonical import seal_record, sha256_hex
from bettong.second import listed_sha256

INVESTIGATION = "widgets-demo"
TIMESTAMP = "2026-01-01T00:00:00Z"
DIGEST_A = "a" * 64
DIGEST_B = "b" * 64
DIGEST_C = "c" * 64
ZERO_DIGEST = "0" * 64
ALL_VERDICTS = ["SAT", "UNSAT", "UNKNOWN", "TIMEOUT", "ERROR", "UNAVAILABLE"]
ALL_STATEMENTS = [
    "evidence_replayed",
    "second_reader_agrees",
    "regression_passed",
    "coverage_met",
    "contradictions_reviewed",
]
FEED_URL = "https://feed.widgets.example/records"


def _operator() -> dict[str, str]:
    return {"role": "operator", "agent_id": "agent-operator", "session_id": "session-operator-1"}


def _verifier() -> dict[str, str]:
    return {"role": "verifier", "agent_id": "agent-verifier", "session_id": "session-verifier-1"}


def contract() -> dict[str, Any]:
    """Exploratory contract: unsealed, one population, claim, tolerance, rule and allowed host."""
    return {
        "schema": "bettong.contract/4",
        "investigation": INVESTIGATION,
        "version": 1,
        "question": "Do the published widget counts agree with the widget records?",
        "mode": "exploratory",
        "documents": [
            {
                "id": "manual",
                "title": "Widget manual",
                "file": "manual.pdf",
                "sha256": "0" * 64,
                "text": "manual.txt",
                "text_sha256": "0" * 64,
                "from": "2000-01-01",
                "to": "2999-12-31",
            }
        ],
        "example": {"file": "example.json", "sha256": "0" * 64},
        "populations": [
            {"id": "widgets", "description": "All synthetic widgets.", "predicate": "kind == 'widget'"}
        ],
        "claims": [
            {
                "id": "count",
                "description": "Published count matches records.",
                "population_id": "widgets",
                "check": "lab",
                "checker_files": [{"path": "checker.py", "sha256": "0" * 64}],
                "fields": ["published.count", "records.kind"],
                "undated_because": "Widgets carry no date.",
                "cites": [{"document": "manual", "quote": "A widget is what its records say.", "place": "1"}],
            }
        ],
        "tables": [
            {
                "id": "published",
                "role": "reported",
                "description": "The published count.",
                "key": [],
                "fields": [
                    {
                        "id": "count",
                        "kind": "number",
                        "meaning": "published widgets",
                        "unit": "widgets",
                        "missing": [""],
                        "whole": True,
                    }
                ],
            },
            {
                "id": "records",
                "role": "record",
                "description": "One row per widget.",
                "row_unit": "widgets",
                "key": ["n"],
                "fields": [
                    {"id": "n", "kind": "text", "meaning": "number of the row", "missing": [""]},
                    {"id": "kind", "kind": "text", "meaning": "kind of widget", "missing": [""]},
                ],
            },
        ],
        "solver": {
            "engine": "z3",
            "timeout_seconds": 30,
            "independent": {"required": False, "engine": "none", "command": [], "timeout_seconds": 60},
        },
        "second_reader": {
            "command": ["python3", "second.py"],
            "files": [{"path": "second.py", "sha256": DIGEST_B}],
            "timeout_seconds": 60,
        },
        "regression": {
            "golden_ref": "golden/widgets.json",
            "golden_sha256": DIGEST_A,
            "expected": {"count": {"widgets-day-1": "SAT"}},
        },
        "budgets": {"max_total_bytes": 0, "max_objects": 0, "max_runtime_seconds": 0, "max_solver_calls": 0},
        "policy": {
            "allowed_hosts": ["feed.widgets.example"],
            "publish": True,
            "requires_verifier_attestation": True,
        },
        "promotion": {"min_coverage": "2/3", "max_inconclusive": 0},
        "publication": {"csv_columns": ["claim_id", "unit_ref", "count"], "allow_preliminary": False},
        "extensions": {},
    }


def example_facts(contract: dict[str, Any]) -> dict[str, Any]:
    """Synthetic facts of a worked example for direct audit builders."""
    if "none_because" in contract["example"]:
        return dict(contract["example"])
    return {
        "sha256": contract["example"]["sha256"],
        "cases": 1,
        "reviewers": [],
        "no_near_miss": 0,
        "other_session": True,
        "refused": [],
    }


def second_reader(
    contract: dict[str, Any], refs: Iterable[tuple[str, str]], records: Iterable[Mapping[str, Any]]
) -> dict[str, Any]:
    """The audit's second_reader for contract, when its second reader agrees on the expected pairs refs and on the
    decisions of records, with one row of each table for each decided unit.
    """
    declared = contract["second_reader"]
    if "none_because" in declared:
        return dict(declared)
    pairs = Counter(claim_id for claim_id, _ in refs)
    decided = Counter(
        record["subject"]["grain"]["claim_id"]
        for record in records
        if record["with_late"] in ("SAT", "UNSAT")
    )
    lab = [claim["id"] for claim in contract["claims"] if claim["check"] == "lab"]
    return {
        "program_sha256": listed_sha256(declared["files"]),
        "rows": {table["id"]: max(decided.values(), default=0) for table in contract["tables"]},
        "pairs": {claim["id"]: pairs[claim["id"]] for claim in contract["claims"]},
        "verdicts": {
            claim_id: {"agreed": decided[claim_id], "second_decides": 0, "first_decides": 0}
            for claim_id in lab
        },
    }


def data_sources() -> dict[str, Any]:
    """Registry with one source whose credential is named by an environment variable."""
    return {
        "schema": "bettong.data-sources/1",
        "sources": [
            {
                "id": "feed",
                "owner": "synthetic owner",
                "endpoint_hosts": ["feed.widgets.example"],
                "terms_url": "https://terms.widgets.example/terms",
                "attribution": "Synthetic widgets",
                "credentials": {"type": "env", "ref": "WIDGETS_FEED_TOKEN"},
                "freshness": "static",
                "last_reviewed": {"actor": "agent-operator", "at": TIMESTAMP},
            }
        ],
    }


def evidence() -> dict[str, Any]:
    """Sealed evidence record with one SAT subclaim and an smtlib derivation."""
    payload = "(assert true)"
    record = {
        "schema": "bettong.evidence/6",
        "late": [],
        "dropped": [],
        "with_late": "SAT",
        "investigation": INVESTIGATION,
        "contract": {"version": 1, "content_sha256": DIGEST_A},
        "source": {"id": "feed", "url": FEED_URL, "sha256": DIGEST_B, "ref": "row 1"},
        "subject": {"ref": "widgets-day-1", "grain": {"day": "2026-01-01", "claim_id": "count"}},
        "reported": {"count": "2"},
        "recomputed": {"count": "2"},
        "verdict": "SAT",
        "subclaims": [{"id": "count", "verdict": "SAT", "detail": "two records"}],
        "assumptions": ["synthetic records"],
        "derivation": {
            "kind": "smtlib",
            "payload_ref": sha256_hex(payload.encode("utf-8")),
            "payload": payload,
        },
        "rows": {"published": [{"ref": "row 1", "source_sha256": DIGEST_B, "values": {"count": "2"}}]},
    }
    return seal_record(record)


def audit_report() -> dict[str, Any]:
    """Audit of one pack, consistent with its counts (one compatible unit of one expected)."""
    return {
        "schema": "bettong.audit-report/7",
        "ledger_bound": False,
        "restricted": False,
        "restrictions": [],
        "verdict_totals": {"SAT": 1, "UNSAT": 0, "UNAVAILABLE": 0, "UNKNOWN": 0, "ERROR": 0, "TIMEOUT": 0},
        "headline": {
            "claims": {
                "count": {
                    "units": 1,
                    "fits": 1,
                    "contradicts": 0,
                    "undecided": 0,
                    "unavailable": 0,
                    "fits_by_reading": {"lab": 1},
                    "best_single": 1,
                    "depends_on_reading": 0,
                    "late": 0,
                    "late_changes": 0,
                    "dropped": 0,
                    "firm": 0,
                    "fits_wider": 0,
                    "wider_undecided": 0,
                    "wider_not_checked": 0,
                    "decided_with_gaps": 0,
                }
            },
            "history": {},
        },
        "investigation": INVESTIGATION,
        "contract_content_sha256": DIGEST_A,
        "frame": {"kind": "confirmation", "expected": {"count": 1}, "window": "synthetic window"},
        "counts": {
            "expected": 1,
            "processed": 1,
            "compatible": 1,
            "contradictory": 0,
            "inconclusive": 0,
            "unavailable": 0,
            "missing": 0,
            "blocked": 0,
        },
        "claims": {
            "count": {
                "expected": 1,
                "processed": 1,
                "compatible": 1,
                "contradictory": 0,
                "inconclusive": 0,
                "unavailable": 0,
                "missing": 0,
                "blocked": 0,
                "check": "lab",
            }
        },
        "packs": [
            {
                "claim_id": "count",
                "first": "widgets-day-1",
                "last": "widgets-day-1",
                "records": 1,
                "sha256": DIGEST_C,
            }
        ],
        "made_by": {
            "package": "bettong",
            "version": "1.0.0",
            "git_revision": "synthetic-revision",
            "actor": _operator(),
        },
        "inputs": {"feed": DIGEST_B},
        "second_reader": {"none_because": "A synthetic audit has no second reader."},
        "documents": [],
        "example": {"none_because": "A synthetic audit has no worked example."},
    }


def manifest() -> dict[str, Any]:
    """Draft manifest: no claim fields, no attestation."""
    return {
        "schema": "bettong.manifest/6",
        "restricted": False,
        "restrictions": [],
        "reviews": {"counts": {}, "history": [], "digest": DIGEST_A},
        "headline": None,
        "investigation": INVESTIGATION,
        "status": "draft",
        "contract_content_sha256": DIGEST_A,
        "audit_content_sha256": None,
        "subject": None,
        "result": None,
        "example": None,
        "figure_alt": None,
        "limitation": None,
        "sources": [{"id": "feed", "url": FEED_URL, "sha256": DIGEST_B}],
        "files": {"publication.csv": DIGEST_C},
        "claim_digest": DIGEST_A,
        "attestation": None,
        "supersedes": None,
    }


def claiming_manifest(status: str) -> dict[str, Any]:
    """The manifest in a status other than draft, which must name the audit it is about."""
    return {
        **manifest(),
        "headline": audit_report()["headline"],
        "status": status,
        "audit_content_sha256": DIGEST_C,
    }


def ledger_event() -> dict[str, Any]:
    """First ledger event: status ok, error null, prev_hash all zeros."""
    return {
        "schema": "bettong.ledger-event/1",
        "seq": 1,
        "id": DIGEST_A,
        "at": TIMESTAMP,
        "investigation": INVESTIGATION,
        "phase": "freeze",
        "actor": _operator(),
        "action": "freeze_contract",
        "status": "ok",
        "inputs": {"contract": DIGEST_A},
        "outputs": {},
        "error": None,
        "prev_hash": ZERO_DIGEST,
        "hash": DIGEST_B,
    }


def attestation() -> dict[str, Any]:
    """Verifier attestation covering all four statements."""
    return {
        "schema": "bettong.attestation/3",
        "finding_counts": {},
        "subject_digest": DIGEST_A,
        "actor": _verifier(),
        "statements": list(ALL_STATEMENTS),
        "ledger_ref": "seq:1",
        "at": TIMESTAMP,
    }


def exceptions() -> dict[str, Any]:
    """Exceptions register with one entry, proposed by the operator and attested by a verifier."""
    return {
        "schema": "bettong.exceptions/1",
        "exceptions": [
            {
                "id": "exc-1",
                "kind": "synthetic-kind",
                "locator": "row 1",
                "description": "Synthetic exception.",
                "justification": "Synthetic justification.",
                "proposed_by": {"role": "operator", "agent_id": "agent-operator"},
                "attested_by": _verifier(),
            }
        ],
    }


def capability_manifest() -> dict[str, Any]:
    """Capability manifest with one command, one module and the full verdict, mode and limit sets."""
    return {
        "schema": "bettong.capability-manifest/1",
        "bettong_version": "1.0.0",
        "commands": [
            {
                "name": "capabilities",
                "purpose": "Print the capability manifest.",
                "inputs": [],
                "outputs": ["capability-manifest"],
                "exit_codes": [0],
                "side_effects": [],
                "budgets": [],
            }
        ],
        "modules": ["bettong.canonical"],
        "schemas": ["contract"],
        "verdicts": list(ALL_VERDICTS),
        "modes": ["exploratory", "frozen", "prospective"],
        "limits": {"max_total_bytes": 0, "max_objects": 0, "max_runtime_seconds": 0, "max_solver_calls": 0},
    }


def run_state() -> dict[str, Any]:
    """Checkpoint pointing at ledger event 1."""
    return {
        "schema": "bettong.run-state/1",
        "investigation": INVESTIGATION,
        "contract_content_sha256": DIGEST_A,
        "phase": "freeze",
        "digests": {"contract": DIGEST_A},
        "counters": {"total_bytes": 0, "objects": 0, "runtime_seconds": 0, "solver_calls": 0},
        "ledger_head": {"seq": 1, "hash": DIGEST_B},
    }


def rules() -> dict[str, Any]:
    return {"schema": "bettong.rules/2", "tables": [], "claims": []}


def example() -> dict[str, Any]:
    return {
        "schema": "bettong.example/1",
        "author": {"agent_id": "author", "session_id": "session"},
        "documents": {},
        "copies_confirmed": [],
        "rule": {"tables": [], "claims": []},
        "rests_on": {},
        "objections": [],
        "cases": [],
    }


BUILDERS: dict[str, Callable[[], dict[str, Any]]] = {
    "contract": contract,
    "data-sources": data_sources,
    "evidence": evidence,
    "audit-report": audit_report,
    "manifest": manifest,
    "ledger-event": ledger_event,
    "attestation": attestation,
    "exceptions": exceptions,
    "capability-manifest": capability_manifest,
    "run-state": run_state,
    "rules": rules,
    "example": example,
}


def with_value(document: dict[str, Any], path: Sequence[str | int], value: Any) -> dict[str, Any]:
    """Return a deep copy of document with value stored at path (keys for objects, ints for arrays)."""
    result = copy.deepcopy(document)
    node: Any = result
    for key in path[:-1]:
        node = node[key]
    node[path[-1]] = value
    return result


def without(document: dict[str, Any], path: Sequence[str | int]) -> dict[str, Any]:
    """Return a deep copy of document with the entry at path removed."""
    result = copy.deepcopy(document)
    node: Any = result
    for key in path[:-1]:
        node = node[key]
    del node[path[-1]]
    return result
