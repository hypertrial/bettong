"""Lab code for the synthetic widgets example: the reader, checker, recount, formatter, controls and contract.

Every number is invented. The data describes nothing in the world. Read widgets.csv as the pattern for a lab:
the reader turns rows into observations, the checker compares one claim of one unit, and Recount repeats the
totals without using any of them.
"""

import csv
from collections import Counter
from collections.abc import Iterable, Iterator, Sequence
from fractions import Fraction
from pathlib import Path
from typing import Any
from xml.sax.saxutils import escape

from bettong.errors import ValidationError
from bettong.evidence import ClaimResult
from bettong.exact import format_rational, parse_rational, smt_real
from bettong.pipeline import Adapters
from bettong.regression import NegativeControl
from bettong.solver import Verdict

HERE = Path(__file__).resolve().parent
SOURCE = HERE / "widgets.csv"
GOLDEN = HERE / "golden.csv"
SOURCE_ID = "widgets"
INVESTIGATION = "synthetic-widgets"
STATISTICS = ("count", "min", "mean", "max")
# Two claims over the same units, each with its own published statistics.
CLAIMS = {"extremes": ("min", "max"), "mean": ("count", "mean")}
DESCRIPTIONS = {
    "extremes": "Published min and max match the readings.",
    "mean": "Published count and mean match the readings.",
}
UNITS = ("widget-a", "widget-b", "widget-c")  # the frame: a unit missing from the file is audited as missing
COLUMNS = ["claim_id", "unit_ref", "verdict"] + [
    f"{side}.{name}" for name in STATISTICS for side in ("reported", "recomputed")
]
ZERO_SHA256 = "0" * 64  # the source of the controls, which come from no file


def observations_of(lines: Iterable[str], source_sha256: str) -> Iterator[dict[str, Any]]:
    """Yield the observations of CSV lines: a published row gives the reported observation of its unit, a
    reading row gives one record. Each value is classified, so a blank or unreadable cell is never zero.
    """
    rows = csv.DictReader(lines)
    for row in rows:
        base = {
            "unit_ref": row["unit"],
            "source_sha256": source_sha256,
            "ref": f"line {rows.line_num}",
        }
        if row["kind"] == "published":
            yield {**base, "kind": "reported", "values": {name: _value(row[name]) for name in STATISTICS}}
        elif row["kind"] == "reading":
            yield {**base, "kind": "record", "values": {"reading": _value(row["reading"])}}
        else:
            raise ValueError(f"unknown kind on line {rows.line_num}")


def _value(raw: str) -> dict[str, Any]:
    if not raw.strip():
        return {"raw": raw, "value": None, "status": "missing", "reason": "blank cell"}
    try:
        value = format_rational(parse_rational(raw.strip()))
    except ValidationError:
        return {"raw": raw, "value": None, "status": "invalid", "reason": "not an exact decimal or fraction"}
    return {"raw": raw, "value": value, "status": "ok", "reason": ""}


class Reader:
    """Reads widgets.csv, or any file in the same layout."""

    def expected_units(self, contract: dict[str, Any]) -> list[tuple[str, str]]:
        return [(claim_id, unit) for claim_id in CLAIMS for unit in UNITS]

    def decode(self, raw_path: Path, contract: dict[str, Any]) -> Iterator[dict[str, Any]]:
        with raw_path.open(newline="", encoding="utf-8") as handle:
            yield from observations_of(handle, raw_path.name)  # the store names each file by its SHA-256


def _published(reported: dict[str, Any], names: Sequence[str]) -> dict[str, Fraction] | None:
    """Return the published statistics as exact numbers, or None when one of them is missing."""
    texts = {name: reported["values"][name]["value"] for name in names}
    if any(text is None for text in texts.values()):
        return None
    return {name: parse_rational(text) for name, text in texts.items() if text is not None}


def _statistics(readings: list[Fraction]) -> dict[str, Fraction] | None:
    """Return the statistics of the readings, or None when there are none."""
    if not readings:
        return None
    return {
        "count": Fraction(len(readings)),
        "min": min(readings),
        "mean": sum(readings, Fraction()) / len(readings),
        "max": max(readings),
    }


class Checker:
    """Compares the published statistics of one claim with the same statistics of a unit's readings, exactly.

    A unit with no readings, or with a missing published statistic of the claim, is UNAVAILABLE. Otherwise a
    statistic is SAT when it equals the reading's value and UNSAT when it does not, and the claim is SAT only when
    both of its statistics are. A reading that cannot be read is expected but not observed, so the result becomes
    UNKNOWN, not UNSAT.
    """

    def check(
        self,
        claim_id: str,
        observations: list[dict[str, Any]],
        reported: dict[str, Any],
        contract: dict[str, Any],
    ) -> ClaimResult:
        names = CLAIMS[claim_id]
        readings = [
            parse_rational(item["values"]["reading"]["value"])
            for item in observations
            if item["values"]["reading"]["value"] is not None
        ]
        published, found = _published(reported, names), _statistics(readings)
        reported_text = {name: reported["values"][name]["value"] for name in names}
        recomputed: dict[str, str | None]
        if published is None or found is None:
            verdict = Verdict.UNAVAILABLE
            verdicts = dict.fromkeys(names, Verdict.UNAVAILABLE)
            recomputed = dict.fromkeys(names)
            payload = ""
        else:
            verdicts = {
                name: Verdict.SAT if published[name] == found[name] else Verdict.UNSAT for name in names
            }
            verdict = Verdict.SAT if all(item is Verdict.SAT for item in verdicts.values()) else Verdict.UNSAT
            recomputed = {name: format_rational(found[name]) for name in names}
            asserts = [f"(assert (= {smt_real(published[name])} {smt_real(found[name])}))" for name in names]
            payload = "\n".join([*asserts, "(check-sat)"])
        return {
            "unit_ref": reported["unit_ref"],
            "claim_id": claim_id,
            "verdict": verdict.value,
            "reported": reported_text,
            "recomputed": recomputed,
            "subclaims": [
                {
                    "id": name,
                    "verdict": verdicts[name].value,
                    "detail": f"published {reported_text[name] or 'unavailable'}, "
                    f"readings give {recomputed[name] or 'unavailable'}",
                }
                for name in names
            ],
            "assumptions": [],
            "tolerances_applied": [],
            "derivation": {"kind": "smtlib", "payload": payload},
            "population": {"expected": len(observations), "observed": len(readings)},
        }


class Recount:
    """Repeats the totals from the raw file. It reads the CSV itself and shares no code with Reader or Checker."""

    def recompute(
        self, source_refs: list[dict[str, Any]], contract: dict[str, Any]
    ) -> dict[str, dict[str, int]]:
        published: dict[str, dict[str, str]] = {}
        readings: dict[str, list[Fraction]] = {}
        for ref in source_refs:
            with open(ref["path"], newline="", encoding="utf-8") as handle:
                for row in csv.DictReader(handle):
                    if row["kind"] == "published":
                        published[row["unit"]] = row
                    elif row["kind"] == "reading":
                        readings.setdefault(row["unit"], []).append(Fraction(row["reading"]))
        totals = {
            claim_id: {"expected": len(published), "compatible": 0, "contradictory": 0}
            for claim_id in ("extremes", "mean")
        }
        for unit, row in published.items():
            values = readings.get(unit, [])
            if not values:
                continue  # unavailable: counted in neither total
            low, high = min(values), max(values)
            count, mean = Fraction(len(values)), sum(values) / len(values)
            same = {
                "extremes": Fraction(row["min"]) == low and Fraction(row["max"]) == high,
                "mean": Fraction(row["count"]) == count and Fraction(row["mean"]) == mean,
            }
            for claim_id, equal in same.items():
                totals[claim_id]["compatible" if equal else "contradictory"] += 1
        return totals


class Formatter:
    """Fixed text and a fixed SVG for the evidence rows: the same rows always give the same bytes."""

    figure_name = "figure.svg"

    def derive_fields(self, rows: list[dict[str, str]]) -> dict[str, str | None]:
        verdicts = Counter((row["claim_id"], row["verdict"]) for row in rows)
        result = " ".join(
            f"{claim_id}: {verdicts[claim_id, 'SAT']} consistent, {verdicts[claim_id, 'UNSAT']} contradicted, "
            f"{verdicts[claim_id, 'UNAVAILABLE']} unavailable."
            for claim_id in sorted({row["claim_id"] for row in rows})
        )
        return {
            "subject": "Published count, min, mean and max of invented widget units.",
            "result": result,
            "figure_alt": "One line per claim and unit, with its verdict.",
            "limitation": "Synthetic data. The numbers describe nothing in the world.",
        }

    def regenerate_figure(self, out_path: Path, rows: list[dict[str, str]]) -> None:
        lines = [
            f'<text x="10" y="{20 * (at + 1)}">'
            f"{escape(row['claim_id'])} {escape(row['unit_ref'])}: {row['verdict']}</text>"
            for at, row in enumerate(rows)
        ]
        body = "".join(lines)
        out_path.write_text(f'<svg xmlns="http://www.w3.org/2000/svg">{body}</svg>\n', encoding="utf-8")


def _control(name: str, claim_id: str, lines: Sequence[str], expected: Verdict) -> NegativeControl:
    observations = list(observations_of(lines, ZERO_SHA256))
    reported = next(item for item in observations if item["kind"] == "reported")
    records = [item for item in observations if item["kind"] == "record"]
    return NegativeControl(name, claim_id, records, reported, expected)


_HEADER = "unit,kind,count,min,mean,max,reading"
CONTROLS = (
    # The published mean says 2.5, but the one reading is 2.0: a checker that misses this is broken.
    _control(
        "mean-contradiction",
        "mean",
        [_HEADER, "control,published,1,2.0,2.5,2.0,", "control,reading,,,,,2.0"],
        Verdict.UNSAT,
    ),
    _control(
        "mean-consistent",
        "mean",
        [_HEADER, "control,published,2,1.0,2.0,3.0,", "control,reading,,,,,1.0", "control,reading,,,,,3.0"],
        Verdict.SAT,
    ),
    # The published max says 3.0, but the one reading is 2.0.
    _control(
        "extremes-contradiction",
        "extremes",
        [_HEADER, "control,published,1,2.0,2.0,3.0,", "control,reading,,,,,2.0"],
        Verdict.UNSAT,
    ),
)


def adapters() -> Adapters:
    """The lab's adapters, for every phase of the demo."""
    return Adapters(
        reader=Reader(),
        checker=Checker(),
        independent=Recount(),
        formatter=Formatter(),
        controls=CONTROLS,
    )


def registry() -> dict[str, Any]:
    """The data-sources registry: one local file and no hosts."""
    return {
        "schema": "bettong.data-sources/1",
        "sources": [
            {
                "id": SOURCE_ID,
                "owner": "invented owner",
                "endpoint_hosts": [],
                "terms_url": "not applicable: invented data",
                "attribution": "Synthetic widgets",
                "credentials": {"type": "none", "ref": ""},
                "freshness": "static",
                "last_reviewed": {"actor": "widgets-operator", "at": "2026-01-01T00:00:00Z"},
            }
        ],
    }


def contract(golden_sha256: str) -> dict[str, Any]:
    """The contract draft. freeze_contract seals it as frozen, and the rest of the run reads that frozen file.

    Each claim reaches the coverage of 2/3 by two decided units of three.
    """
    return {
        "schema": "bettong.contract/1",
        "investigation": INVESTIGATION,
        "version": 1,
        "question": "Do the published count, min, mean and max of each invented widget match its readings?",
        "mode": "exploratory",
        "populations": [{"id": "widgets", "description": "Invented widgets.", "predicate": "all"}],
        "claims": [
            {"id": claim_id, "description": DESCRIPTIONS[claim_id], "population_id": "widgets"}
            for claim_id in CLAIMS
        ],
        "tolerances": [],
        "rules": [],
        "solver": {
            "engine": "z3",
            "timeout_seconds": 10,
            "independent": {
                "required": True,
                "engine": "second-implementation",
                "command": [],
                "timeout_seconds": 10,
            },
        },
        "regression": {
            "golden_ref": GOLDEN.name,
            "golden_sha256": golden_sha256,
            "expected": {
                "extremes": {"golden-1": "SAT", "golden-2": "SAT"},
                "mean": {"golden-1": "SAT", "golden-2": "UNSAT"},
            },
        },
        "budgets": {
            "max_total_bytes": 100_000,
            "max_objects": 10,
            "max_runtime_seconds": 300,
            "max_solver_calls": 50,
        },
        "policy": {"allowed_hosts": [], "publish": True, "requires_verifier_attestation": True},
        "promotion": {
            "min_coverage": "2/3",
            "max_inconclusive": 0,
            "require_independent_replication": True,
        },
        "publication": {"csv_columns": COLUMNS, "allow_preliminary": False},
        "extensions": {},
    }
