"""Synthetic builders and stubs for offline tests of adapters: contracts, text rows, claims, HTTP."""

from collections.abc import Iterable, Mapping, Sequence
from copy import deepcopy
from dataclasses import dataclass, replace
from fractions import Fraction
from functools import partial
from typing import Any, NamedTuple

from bettong.contracts import contract_content_sha256
from bettong.documents import compile_contract
from bettong.evidence import (
    ClaimResult,
    ReplayAdapter,
    after_rules,
    build_evidence,
    checker_missing,
    decide_record,
    left_out,
    replay_evidence,
    replayer,
)
from bettong.exact import format_rational, parse_rational, smt_real
from bettong.pipeline import CheckerAdapter
from bettong.rules import read_unit
from bettong.solver import DECISIVE, FakeSolver, Solver, Verdict, run_solver

__all__ = [
    "EMPTY",
    "FEASIBLE",
    "INFEASIBLE",
    "SYNTHETIC_CASES",
    "SYNTHETIC_EXPECTED",
    "SyntheticCase",
    "FakeSolver",
    "StubRequest",
    "StubResponse",
    "StubTransport",
    "claim_result",
    "exploratory_contract",
    "frozen_contract",
    "observations",
    "run_synthetic",
    "unit_rows",
]


def _number(field: str, meaning: str) -> dict[str, Any]:
    return {
        "id": field,
        "kind": "number",
        "meaning": meaning,
        "unit": "grams",
        "missing": [""],
        "whole": False,
    }


_TABLES: list[dict[str, Any]] = [
    {
        "id": "published",
        "role": "reported",
        "description": "The published mean of a widget.",
        "key": [],
        "fields": [_number("mean", "published mean")],
    },
    {
        "id": "readings",
        "role": "record",
        "description": "The readings of a widget.",
        "row_unit": "readings",
        "key": ["n"],
        "fields": [
            {"id": "n", "kind": "text", "meaning": "number of the reading", "missing": [""]},
            _number("reading", "one reading"),
        ],
    },
]

# (published mean, readings) for observations(*case) and claim_result(*case).
FEASIBLE: tuple[str | None, tuple[str, ...]] = ("2", ("1", "3"))
INFEASIBLE: tuple[str | None, tuple[str, ...]] = ("5/2", ("2",))
EMPTY: tuple[str | None, tuple[str, ...]] = (None, ())
# The verdict a correct checker gives each case through run_synthetic.
SYNTHETIC_EXPECTED: dict[str, str] = {"feasible": "SAT", "infeasible": "UNSAT", "empty": "UNAVAILABLE"}


def exploratory_contract(**changes: Any) -> dict[str, Any]:
    """Return a fresh, valid, unsealed contract with one lab claim: a widget's published mean (table
    "published") equals the mean of its readings (table "readings").

    changes replace whole top-level fields; the result is not validated. regression.expected lists widget-1 for
    claim "mean", and regression.golden_sha256 is a placeholder of zeros, so a test that qualifies must replace regression.
    second_reader gives none_because, so no program runs.
    """
    contract: dict[str, Any] = {
        "schema": "bettong.contract/4",
        "investigation": "synthetic-widgets",
        "version": 1,
        "question": "Do the published widget means agree with the widget readings?",
        "mode": "exploratory",
        "populations": [{"id": "widgets", "description": "Synthetic widgets.", "predicate": "all"}],
        "claims": [
            {
                "id": "mean",
                "description": "Published mean matches readings.",
                "population_id": "widgets",
                "check": "lab",
                "checker_files": [{"path": "checker.py", "sha256": "0" * 64}],
                "fields": ["published.mean", "readings.reading"],
            }
        ],
        "tables": deepcopy(_TABLES),
        "solver": {
            "engine": "z3",
            "timeout_seconds": 10,
            "independent": {"required": False, "engine": "none", "command": [], "timeout_seconds": 10},
        },
        "second_reader": {"none_because": "A synthetic contract has no second reader."},
        "documents": [],
        "example": {"none_because": "A synthetic contract has no manual to work an example from."},
        "regression": {
            "golden_ref": "golden.json",
            "golden_sha256": "0" * 64,
            "expected": {"mean": {"widget-1": "SAT"}},
        },
        "budgets": {
            "max_total_bytes": 1_000_000,
            "max_objects": 100,
            "max_runtime_seconds": 600,
            "max_solver_calls": 1000,
        },
        "policy": {
            "allowed_hosts": ["widgets.example"],
            "publish": True,
            "requires_verifier_attestation": True,
        },
        "promotion": {
            "min_coverage": "2/3",
            "max_inconclusive": 0,
        },
        "publication": {"csv_columns": ["claim_id", "unit_ref", "verdict"], "allow_preliminary": False},
        "extensions": {},
    }
    return {**contract, **deepcopy(changes)}


def frozen_contract(**changes: Any) -> dict[str, Any]:
    """Return exploratory_contract(**changes) in frozen mode (unless changes set mode), sealed.

    A contract that can be promoted needs a second reader, documents and a worked example: unless changes give
    second_reader, documents or example, it names second_reader.py, the manual manual.pdf with its copy manual.txt
    and example.json, all with placeholder hashes of zeros, so a test that runs or freezes it must replace them.
    Without documents in changes, every reading and lab claim cites that manual and every claim is undated. Empty
    documents and an example with none_because, as exploratory_contract() holds them, count as not given.
    """
    program = {
        "command": ["python3", "second_reader.py"],
        "files": [{"path": "second_reader.py", "sha256": "0" * 64}],
        "timeout_seconds": 60,
    }
    manual = {"id": "manual", "title": "Widget manual", "file": "manual.pdf", "sha256": "0" * 64}
    manual |= {"text": "manual.txt", "text_sha256": "0" * 64, "from": "2000-01-01", "to": "2999-12-31"}
    if not changes.get("documents"):
        changes.pop("documents", None)
    if "none_because" in changes.get("example", {}):
        del changes["example"]
    needed = {"mode": "frozen", "second_reader": program, "documents": [manual]}
    needed["example"] = {"file": "example.json", "sha256": "0" * 64}
    contract = exploratory_contract(
        **deepcopy({**needed, **changes})
    )  # the caller's claims are not written to
    if "documents" not in changes:
        cite = {"document": "manual", "quote": "A widget is what its readings say.", "place": "1"}
        for claim in contract["claims"]:
            claim.setdefault("undated_because", "Widgets carry no date.")
            for part in claim.get("readings", [claim]):
                part.setdefault("cites", [dict(cite)])
    return {**contract, "content_sha256": contract_content_sha256(contract)}


def observations(
    published: str | None, readings: Sequence[str], *, unit_ref: str = "widget-1"
) -> list[dict[str, Any]]:
    """Return the rows a reader yields for one unit: the published mean, then one row per reading.

    published and readings are exact rationals as text, kept as they are written; a published value of None is a
    blank cell, which the contract declares as missing. Raises ValidationError (invalid_rational) on any other text.
    """
    for text in (*readings, *([] if published is None else [published])):
        parse_rational(text)
    rows = [("published", {"mean": published or ""})]
    rows += [("readings", {"n": str(number), "reading": text}) for number, text in enumerate(readings, 1)]
    return [
        {"unit_ref": unit_ref, "table": table, "ref": f"row {number}", "values": values}
        for number, (table, values) in enumerate(rows, 1)
    ]


def unit_rows(rows: Iterable[Mapping[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    """Return one unit's reader rows as {table: [{"ref", "values"}]}, the shape of NegativeControl.rows."""
    tables: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        tables.setdefault(row["table"], []).append({"ref": row["ref"], "values": dict(row["values"])})
    return tables


def claim_result(
    published: str | None, readings: Sequence[str], *, unit_ref: str = "widget-1", claim_id: str = "mean"
) -> ClaimResult:
    """Return the ClaimResult of a correct checker for the same case, with a payload Z3 can decide.

    The verdict is SAT when published equals the exact mean of readings, UNSAT when it does not, and
    UNAVAILABLE when there is no published value or no reading. Raises ValidationError (invalid_rational).
    """
    values = [parse_rational(reading) for reading in readings]
    mean = sum(values, Fraction()) / len(values) if values else None
    verdict, payload = Verdict.UNAVAILABLE, ""
    reported = None if published is None else parse_rational(published)
    if reported is not None and mean is not None:
        verdict = Verdict.SAT if reported == mean else Verdict.UNSAT
        total = " ".join(smt_real(value) for value in values)
        payload = f"(assert (= {smt_real(reported)} (/ (+ 0.0 {total}) {len(values)}.0)))"
    return {
        "unit_ref": unit_ref,
        "claim_id": claim_id,
        "verdict": verdict.value,
        "recomputed": {"mean": None if mean is None else format_rational(mean)},
        "subclaims": [{"id": "mean", "verdict": verdict.value, "detail": f"{len(values)} readings"}],
        "assumptions": [],
        "derivation": {"kind": "smtlib", "payload": payload},
        "population": {"expected": len(values), "observed": len(values)},
    }


class StubResponse:
    """A scripted HTTP response. Content-Length is added unless headers already give a length or encoding."""

    def __init__(
        self, body: bytes = b"", *, status: int = 200, headers: Mapping[str, str] | None = None
    ) -> None:
        """Store the body to serve, the status and the headers."""
        self.status = status
        self.headers = dict(headers or {})
        if not {name.lower() for name in self.headers} & {"content-length", "transfer-encoding"}:
            self.headers["Content-Length"] = str(len(body))
        self._body = body

    def read(self, n: int, /) -> bytes:
        """Return the next bytes of the body, at most n, and b"" at its end."""
        data, self._body = self._body[:n], self._body[n:]
        return data

    def close(self) -> None:
        """Do nothing; there is no connection."""


@dataclass(frozen=True)
class StubRequest:
    """One request that a StubTransport received."""

    url: str
    headers: dict[str, str]
    timeout: float


class StubTransport:
    """Transport for fetch_url that serves scripted responses in order and records requests.

    An exception in the script is raised. A call past its end raises AssertionError, which fetch_url
    reports as fetch_failed, so also check the number of requests.
    """

    def __init__(self, *script: StubResponse | Exception) -> None:
        """Take the responses to serve, or exceptions to raise, one per request."""
        self.script = script
        self.requests: list[StubRequest] = []

    def __call__(self, url: str, headers: Mapping[str, str], timeout: float) -> StubResponse:
        """Record the request and serve the next script item."""
        self.requests.append(StubRequest(url, dict(headers), timeout))
        if len(self.requests) > len(self.script):
            raise AssertionError("request past the end of the script")
        item = self.script[len(self.requests) - 1]
        if isinstance(item, Exception):
            raise item
        return item


class SyntheticCase(NamedTuple):
    """One synthetic unit for run_synthetic: the contract, the claim to check, the unit and its text rows,
    shaped as NegativeControl.rows.
    """

    contract: dict[str, Any]
    claim_id: str
    unit_ref: str
    rows: dict[str, list[dict[str, Any]]]


def _synthetic(published: str | None, readings: Sequence[str]) -> SyntheticCase:
    rows = unit_rows(observations(published, readings))
    return SyntheticCase(exploratory_contract(), "mean", "widget-1", rows)


# The built-in cases, by name; their names are the keys of SYNTHETIC_EXPECTED.
SYNTHETIC_CASES: dict[str, SyntheticCase] = {
    "feasible": _synthetic(*FEASIBLE),
    "infeasible": _synthetic(*INFEASIBLE),
    "empty": _synthetic(*EMPTY),
}


_SOURCE = {"id": "synthetic-readings", "url": "https://widgets.example/readings", "sha256": "a" * 64}


def _run_declared(case: SyntheticCase, rows: dict[str, list[dict[str, Any]]]) -> Verdict:
    """Decide a case of a "linear" claim and replay its record, as the pipeline does."""
    if not any(rows.values()):
        return Verdict.UNAVAILABLE  # the pipeline counts such a pair as missing
    under = replayer(case.contract)
    timeout = case.contract["solver"]["timeout_seconds"]
    sources = {_SOURCE["sha256"]: _SOURCE}
    record, _ = decide_record(under, case.claim_id, case.unit_ref, rows, sources, timeout_seconds=timeout)
    outcome = replay_evidence(record, contract=case.contract, timeout_seconds=timeout)
    verdict = Verdict(record["verdict"])
    return Verdict.ERROR if verdict in DECISIVE and outcome.status != "verified" else verdict


def run_synthetic(
    checker: CheckerAdapter | None,
    solver: Solver = run_solver,
    cases: Mapping[str, SyntheticCase] = SYNTHETIC_CASES,
    replay: ReplayAdapter | None = None,
) -> dict[str, str]:
    """Run a lab's checker on each synthetic case and return each case's verdict.

    A case of a "linear" claim runs no lab code: Bettong decides it, and its declared record is replayed against
    the case's contract. Params: checker is the lab's CheckerAdapter, or None without a "lab" case; solver re-derives "smtlib" derivations (run_solver by default);
    replay is the lab's adapter for "lean-input" and "exact" derivations, as Adapters.replay; cases maps a name to
    its SyntheticCase, and the names are those of SYNTHETIC_EXPECTED, so a lab gives its own claim's shape under the
    same names. SYNTHETIC_CASES holds the built-in mean cases.

    As in the pipeline, the checker gets what read_unit makes of the case's rows. Each result goes through
    build_evidence, which refuses a malformed result, or one that names another claim or unit than the case's, and
    its verdict goes through the rules of the pipeline (evidence.after_rules), so a case whose rows the data rules
    forbid cannot reach SAT or UNSAT. Each decisive verdict is then derived again by replay_evidence, with the
    solver and the replay adapter. A decisive verdict that is not verified gives ERROR, so it is never reported as the expected verdict.
    A verdict that replay_evidence refuses (verdict_mismatch, for example) is raised as the BettongError it is.
    Nothing is written.

    Returns {case name: verdict value}. A BettongError from the checker, the solver, the adapter or build_evidence
    passes through unchanged, as do BlockedError (checker_missing) and the errors of rules.decide. Side effects:
    whatever the checker, solver and adapter do.
    """
    verdicts: dict[str, str] = {}
    for name, case in cases.items():
        rules = compile_contract(case.contract)
        data = read_unit(rules, case.claim_id, case.rows)
        rows = {
            table: [{**row, "source_sha256": _SOURCE["sha256"]} for row in case.rows.get(table, ())]
            for table in rules.claim_tables(case.claim_id)
        }
        if rules.claims[case.claim_id].readings:
            verdicts[name] = _run_declared(case, rows).value
            continue
        if checker is None:
            raise checker_missing()
        # The checker may change what it is given.
        claim = checker.check(case.claim_id, case.unit_ref, data.rows, deepcopy(case.contract))
        if left_out(rules, case.claim_id, rows)[1]:
            data = replace(data, reason=data.reason or "no_date")
        build = partial(
            build_evidence,
            contract=case.contract,
            reported=data.reported,
            source={**_SOURCE, "ref": "row 1"},
            subject={"ref": case.unit_ref, "grain": {"claim_id": case.claim_id}},
            rows=rows,
        )
        record = build(claim=claim)  # refuses a malformed claim
        if (final := after_rules(claim, data)) != record["verdict"]:
            record = build(claim={**claim, "verdict": final.value})
        outcome = replay_evidence(
            record,
            solver=solver,
            adapter=replay,
            timeout_seconds=case.contract["solver"]["timeout_seconds"],
        )
        verdict = Verdict(record["verdict"])
        if verdict in DECISIVE and outcome.status != "verified":
            verdict = Verdict.ERROR
        verdicts[name] = verdict.value
    return verdicts
