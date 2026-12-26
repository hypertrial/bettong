"""Streaming projection of the verdict-bearing information in evidence records."""

from collections.abc import Mapping
from typing import Any

from bettong.canonical import loads_strict
from bettong.documents import rules_of
from bettong.errors import ValidationError
from bettong.rules import missing_cell, used_fields


def missing_inputs(rules: Any, claim_id: str, record: Mapping[str, Any]) -> bool:
    """Return whether a used input cell has a missing code."""
    return any(
        missing_cell(rules.tables[table].fields[name], row["values"][name])
        for table, name in used_fields(rules, claim_id)
        if not rules.tables[table].reported
        for row in record["rows"].get(table, ())
        if name in row["values"]
    )


class Headline:
    """Accumulate one claim's projection at a time without retaining evidence records."""

    def __init__(self, contract: Mapping[str, Any]) -> None:
        self.claims: dict[str, dict[str, Any]] = {}
        self.inputs: dict[str, list[tuple[str, str, Any]]] = {}
        if "tables" in contract:
            rules = rules_of(contract["tables"], contract["claims"])
            self.inputs = {
                key: [
                    (table, field, rules.tables[table].fields[field])
                    for table, field in used_fields(rules, key)
                    if not rules.tables[table].reported
                ]
                for key in rules.claims
            }
        for claim in contract["claims"]:
            self.claims[claim["id"]] = {
                **dict.fromkeys(
                    (
                        "units",
                        "fits",
                        "contradicts",
                        "undecided",
                        "unavailable",
                        "best_single",
                        "depends_on_reading",
                        "late",
                        "late_changes",
                        "dropped",
                        "firm",
                        "fits_wider",
                        "wider_undecided",
                        "wider_not_checked",
                        "decided_with_gaps",
                    ),
                    0,
                ),
                "fits_by_reading": {reading["id"]: 0 for reading in claim.get("readings", ())},
            }

    def add(self, claim_id: str, record: Mapping[str, Any]) -> None:
        """Add a checked record to its claim's totals."""
        if claim_id not in self.claims:
            raise ValidationError(
                "record names an unknown claim",
                code="out_of_frame",
                next_action="Use only claims in the contract.",
            )
        claim = self.claims[claim_id]
        verdict = record["verdict"]
        claim["units"] += 1
        key = {"SAT": "fits", "UNSAT": "contradicts", "UNAVAILABLE": "unavailable"}.get(verdict, "undecided")
        claim[key] += 1
        claim["late"] += len(record["late"])
        claim["dropped"] += len(record["dropped"])
        if verdict in ("SAT", "UNSAT"):
            # A filtered sum may still be decisive even when some of its input cells were missing.
            gaps = any(
                missing_cell(field, row["values"][name])
                for table, name, field in self.inputs.get(claim_id, ())
                for row in record["rows"].get(table, ())
                if name in row["values"]
            )
            claim["decided_with_gaps"] += int(gaps)
        if record["derivation"]["kind"] != "declared":
            claim["late_changes"] += int(bool(record["late"]) and record["with_late"] != verdict)
            if verdict == "UNSAT":
                claim["wider_not_checked"] += 1
            return
        decision = loads_strict(record["derivation"]["payload"])
        if (
            not isinstance(decision, dict)
            or not isinstance(decision.get("readings"), list)
            or not isinstance(decision.get("review"), list)
            or any(
                not isinstance(item, dict)
                or not isinstance(item.get("id"), str)
                or item.get("id") not in claim["fits_by_reading"]
                or item.get("result") not in ("fits", "fails", "undecided")
                for item in decision["readings"]
            )
        ):
            raise ValidationError(
                "invalid declared decision",
                code="verdict_mismatch",
                next_action="Rebuild the evidence record.",
            )
        timely = [item for item in decision["readings"] if item["id"] not in record["late"]]
        for item in timely:
            if item["result"] == "fits":
                claim["fits_by_reading"][item["id"]] += 1
        claim["best_single"] = max(claim["fits_by_reading"].values(), default=0)
        results = {item["result"] for item in timely}
        claim["depends_on_reading"] += int("fits" in results and len(results) > 1)
        all_results = {item["result"] for item in decision["readings"]}
        with_late = (
            "SAT"
            if "fits" in all_results
            else "UNKNOWN"
            if "undecided" in all_results or record["dropped"] or not all_results
            else "UNSAT"
        )
        claim["late_changes"] += int(
            bool(record["late"]) and with_late != verdict and verdict != "UNAVAILABLE"
        )
        if verdict == "UNSAT":
            review = decision["review"]
            wider = (
                "fits_wider"
                if "fits_wider" in review
                else ("wider_undecided" if "wider_undecided" in review else "firm")
            )
            claim[wider] += 1

    def result(self, history: Mapping[str, Any] | None = None) -> dict[str, Any]:
        """Return the accumulated projection and supplied ledger history."""
        return {"claims": self.claims, "history": dict(history or {})}
