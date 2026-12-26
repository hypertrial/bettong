"""Lab code for the synthetic widgets example: the reader, checker, recount, formatter, controls and contract.

Every number is invented. The data describes nothing in the world. Read widgets.csv as the pattern for a lab:
the reader hands over the text of each row, and the contract's tables say what the texts are. The claim "mean" is
"linear": the contract states its rule and Bettong decides it. The claim "extremes" is "lab": the checker here
compares one unit. Recount repeats the totals of both without using any of them.
"""

import csv
from collections import Counter
from collections.abc import Iterable, Iterator, Sequence
from fractions import Fraction
from pathlib import Path
from typing import Any
from xml.sax.saxutils import escape

from bettong.evidence import ClaimResult
from bettong.exact import format_rational, parse_rational, smt_real
from bettong.pipeline import Adapters
from bettong.regression import NegativeControl
from bettong.solver import Verdict
from bettong.testing import unit_rows

HERE = Path(__file__).resolve().parent
SOURCE = HERE / "widgets.csv"
GOLDEN = HERE / "golden.csv"
SOURCE_ID = "widgets"
INVESTIGATION = "synthetic-widgets"
UNITS = ("widget-a", "widget-b", "widget-c")  # the frame: a unit missing from the file is audited as missing
# Only a "lab" claim states recomputed values.
COLUMNS = ["claim_id", "unit_ref", "verdict"]
COLUMNS += [f"reported.published.{name}" for name in ("count", "min", "mean", "max")]
COLUMNS += ["recomputed.min", "recomputed.max"]


def _field(name: str, meaning: str, unit: str = "", *, whole: bool = False) -> dict[str, Any]:
    """A field of TABLES: a number when it has a unit, else text. A blank cell is missing."""
    number = {"kind": "number", "unit": unit, "whole": whole} if unit else {"kind": "text"}
    return {"id": name, "meaning": meaning, "missing": [""], **number}


# The two tables of the contract, one for each kind of row.
TABLES = [
    {
        "id": "published",
        "role": "reported",
        "description": "The published statistics of a unit.",
        "key": [],
        "fields": [
            _field("count", "published number of readings", "readings", whole=True),
            _field("min", "published smallest reading", "grams"),
            _field("mean", "published mean reading", "grams"),
            _field("max", "published largest reading", "grams"),
        ],
    },
    {
        "id": "reading",
        "role": "record",
        "description": "The readings of a unit.",
        "row_unit": "readings",
        "key": ["n"],
        "fields": [_field("n", "number of the reading"), _field("reading", "one reading", "grams")],
    },
]


# Two claims over the same units. Both compare exactly.
_EXACT = {"radius": {"constant": "0"}, "exact_because": "The invented values are not rounded."}
CLAIMS = [
    {
        "id": "extremes",
        "description": "Published min and max match the readings.",
        "population_id": "widgets",
        "check": "lab",
        "fields": ["published.min", "published.max", "reading.reading"],
    },
    {
        "id": "mean",
        "description": "Published count and mean match the readings.",
        "population_id": "widgets",
        "check": "linear",
        "expect": {
            "reading": {"unstated": "Only the published count says how many, and it is being checked."}
        },
        "readings": [
            {
                "id": "as-published",
                "description": "The count and the mean are those of the readings.",
                "uses": {
                    "published.count": {"radius": {"constant": "0"}},
                    "published.mean": _EXACT,
                    "reading.reading": _EXACT,
                },
                "unknowns": {},
                "equations": [
                    {"left": [{"field": "published.count"}], "is": "=", "right": [{"count": "reading"}]},
                    {
                        "left": [{"field": "published.mean"}],
                        "is": "=",
                        "right": [{"mean": "reading.reading"}],
                    },
                ],
            }
        ],
    },
]


def rows_of(lines: Iterable[str]) -> Iterator[dict[str, Any]]:
    """Yield the rows of CSV lines: the text of each cell, in the table that the kind column names."""
    columns = {table["id"]: [field["id"] for field in table["fields"]] for table in TABLES}
    rows = csv.DictReader(lines)
    for row in rows:
        kind = row["kind"]
        yield {
            "unit_ref": row["unit"],
            "table": kind,
            "ref": f"line {rows.line_num}",
            "values": {name: (row[name] or "").strip() for name in columns.get(kind, ())},
        }


class Reader:
    """Reads widgets.csv, or any file in the same layout."""

    def expected_units(self, contract: dict[str, Any]) -> list[tuple[str, str]]:
        return [(claim["id"], unit) for claim in contract["claims"] for unit in UNITS]

    def decode(self, raw_path: Path, contract: dict[str, Any]) -> Iterator[dict[str, Any]]:
        with raw_path.open(newline="", encoding="utf-8") as handle:
            yield from rows_of(handle)


class Checker:
    """Compares the published min and max of a unit with those of its readings, exactly, for the "lab" claim.

    A unit with no readings, or with a missing published min or max, is UNAVAILABLE. Otherwise a statistic is SAT
    when it equals the reading's value and UNSAT when it does not, and the claim is SAT only when both are. A
    reading without a value is expected but not observed, so the result becomes UNKNOWN, not UNSAT.
    """

    def check(
        self,
        claim_id: str,
        unit_ref: str,
        rows: dict[str, list[dict[str, Any]]],
        contract: dict[str, Any],
    ) -> ClaimResult:
        names = ("min", "max")
        texts = [row["values"]["reading"]["value"] for row in rows["reading"]]
        readings = [parse_rational(text) for text in texts if text is not None]
        published = {name: rows["published"][0]["values"][name]["value"] for name in names}
        recomputed: dict[str, str | None]
        if not readings or None in published.values():
            verdict = Verdict.UNAVAILABLE
            verdicts = dict.fromkeys(names, Verdict.UNAVAILABLE)
            recomputed = dict.fromkeys(names)
            payload = ""
        else:
            found = {"min": min(readings), "max": max(readings)}
            values = {name: parse_rational(published[name]) for name in names}
            verdicts = {name: Verdict.SAT if values[name] == found[name] else Verdict.UNSAT for name in names}
            verdict = Verdict.SAT if all(item is Verdict.SAT for item in verdicts.values()) else Verdict.UNSAT
            recomputed = {name: format_rational(found[name]) for name in names}
            asserts = [f"(assert (= {smt_real(values[name])} {smt_real(found[name])}))" for name in names]
            payload = "\n".join([*asserts, "(check-sat)"])
        return {
            "unit_ref": unit_ref,
            "claim_id": claim_id,
            "verdict": verdict.value,
            "recomputed": recomputed,
            "subclaims": [
                {
                    "id": name,
                    "verdict": verdicts[name].value,
                    "detail": f"published {published[name] or 'unavailable'}, "
                    f"readings give {recomputed[name] or 'unavailable'}",
                }
                for name in names
            ],
            "assumptions": [],
            "derivation": {"kind": "smtlib", "payload": payload},
            "population": {"expected": len(texts), "observed": len(readings)},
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

    def derive_fields(self, rows: Iterable[dict[str, str]]) -> dict[str, str | None]:
        verdicts = Counter((row["claim_id"], row["verdict"]) for row in rows)
        result = " ".join(
            f"{claim_id}: {verdicts[claim_id, 'SAT']} consistent, {verdicts[claim_id, 'UNSAT']} contradicted, "
            f"{verdicts[claim_id, 'UNAVAILABLE']} unavailable."
            for claim_id in sorted({claim_id for claim_id, _ in verdicts})
        )
        return {
            "subject": "Published count, min, mean and max of invented widget units.",
            "result": result,
            "figure_alt": "One line per claim and unit, with its verdict.",
            "limitation": "Synthetic data. The numbers describe nothing in the world.",
        }

    def regenerate_figure(self, out_path: Path, rows: Iterable[dict[str, str]]) -> None:
        lines = [
            f'<text x="10" y="{20 * (at + 1)}">'
            f"{escape(row['claim_id'])} {escape(row['unit_ref'])}: {row['verdict']}</text>"
            for at, row in enumerate(rows)
        ]
        body = "".join(lines)
        out_path.write_text(f'<svg xmlns="http://www.w3.org/2000/svg">{body}</svg>\n', encoding="utf-8")


def _control(name: str, claim_id: str, lines: Sequence[str], expected: Verdict) -> NegativeControl:
    return NegativeControl(name, claim_id, "control", unit_rows(rows_of(lines)), expected)


_HEADER = "unit,kind,count,min,mean,max,n,reading"
CONTROLS = (
    # The published mean says 2.5, but the one reading is 2.0: a checker that misses this is broken.
    _control(
        "mean-contradiction",
        "mean",
        [_HEADER, "control,published,1,2.0,2.5,2.0,,", "control,reading,,,,,1,2.0"],
        Verdict.UNSAT,
    ),
    _control(
        "mean-consistent",
        "mean",
        [
            _HEADER,
            "control,published,2,1.0,2.0,3.0,,",
            "control,reading,,,,,1,1.0",
            "control,reading,,,,,2,3.0",
        ],
        Verdict.SAT,
    ),
    # The published max says 3.0, but the one reading is 2.0.
    _control(
        "extremes-contradiction",
        "extremes",
        [_HEADER, "control,published,1,2.0,2.0,3.0,,", "control,reading,,,,,1,2.0"],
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
        "schema": "bettong.contract/2",
        "investigation": INVESTIGATION,
        "version": 1,
        "question": "Do the published count, min, mean and max of each invented widget match its readings?",
        "mode": "exploratory",
        "populations": [{"id": "widgets", "description": "Invented widgets.", "predicate": "all"}],
        "claims": CLAIMS,
        "tables": TABLES,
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
