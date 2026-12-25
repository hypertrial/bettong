"""Synthetic builders and stubs for offline tests of adapters: contracts, observations, claims, HTTP."""

from collections.abc import Mapping, Sequence
from copy import deepcopy
from dataclasses import dataclass
from fractions import Fraction
from typing import Any, NamedTuple

from bettong.contracts import contract_content_sha256
from bettong.evidence import ClaimResult, ReplayAdapter, build_evidence, replay_evidence
from bettong.exact import format_rational, parse_rational, smt_real
from bettong.ledger import Actor
from bettong.pipeline import CheckerAdapter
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
]

# (published mean, readings) for observations(*case) and claim_result(*case).
FEASIBLE: tuple[str | None, tuple[str, ...]] = ("2", ("1", "3"))
INFEASIBLE: tuple[str | None, tuple[str, ...]] = ("5/2", ("2",))
EMPTY: tuple[str | None, tuple[str, ...]] = (None, ())
# The verdict a correct checker gives each case through run_synthetic.
SYNTHETIC_EXPECTED: dict[str, str] = {"feasible": "SAT", "infeasible": "UNSAT", "empty": "UNAVAILABLE"}


def exploratory_contract(**changes: Any) -> dict[str, Any]:
    """Return a fresh, valid, unsealed contract with one claim: a widget's published mean equals the mean
    of its readings.

    changes replace whole top-level fields; the result is not validated. regression.expected lists widget-1 for
    claim "mean", and regression.golden_sha256 is a placeholder of zeros, so a test that qualifies must replace regression.
    """
    contract: dict[str, Any] = {
        "schema": "bettong.contract/1",
        "investigation": "synthetic-widgets",
        "version": 1,
        "question": "Do the published widget means agree with the widget readings?",
        "mode": "exploratory",
        "populations": [{"id": "widgets", "description": "Synthetic widgets.", "predicate": "all"}],
        "claims": [
            {"id": "mean", "description": "Published mean matches readings.", "population_id": "widgets"}
        ],
        "tolerances": [],
        "rules": [],
        "solver": {
            "engine": "z3",
            "timeout_seconds": 10,
            "independent": {"required": False, "engine": "none", "command": [], "timeout_seconds": 10},
        },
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
            "require_independent_replication": False,
        },
        "publication": {"csv_columns": ["claim_id", "unit_ref", "verdict"], "allow_preliminary": False},
        "extensions": {},
    }
    return {**contract, **deepcopy(changes)}


def frozen_contract(**changes: Any) -> dict[str, Any]:
    """Return exploratory_contract(**changes) in frozen mode (unless changes set mode), sealed."""
    contract = exploratory_contract(**{"mode": "frozen", **changes})
    return {**contract, "content_sha256": contract_content_sha256(contract)}


def _value(raw: str | None) -> dict[str, Any]:
    if raw is None:
        return {"raw": None, "value": None, "status": "missing", "reason": "not published"}
    return {"raw": raw, "value": format_rational(parse_rational(raw)), "status": "ok", "reason": ""}


def observations(
    published: str | None,
    readings: Sequence[str],
    *,
    unit_ref: str = "widget-1",
    source_sha256: str = "a" * 64,
) -> list[dict[str, Any]]:
    """Return a reader's observations for one unit: the published mean, then one record per reading.

    published and readings are exact rationals as text; a published value of None is missing. Raises
    ValidationError (invalid_rational) on any other text.
    """
    rows = [("reported", "mean", published), *(("record", "reading", reading) for reading in readings)]
    return [
        {
            "unit_ref": unit_ref,
            "kind": kind,
            "source_sha256": source_sha256,
            "ref": f"row {number}",
            "values": {field: _value(raw)},
        }
        for number, (kind, field, raw) in enumerate(rows, 1)
    ]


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
        "reported": {"mean": None if reported is None else format_rational(reported)},
        "recomputed": {"mean": None if mean is None else format_rational(mean)},
        "subclaims": [{"id": "mean", "verdict": verdict.value, "detail": f"{len(values)} readings"}],
        "assumptions": [],
        "tolerances_applied": [],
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
    """One synthetic unit for run_synthetic: the contract, the reported observation, the unit's records and the
    claim to check.
    """

    contract: dict[str, Any]
    reported: dict[str, Any]
    records: list[dict[str, Any]]
    claim_id: str


def _synthetic(published: str | None, readings: Sequence[str]) -> SyntheticCase:
    rows = observations(published, readings)
    return SyntheticCase(exploratory_contract(), rows[0], rows[1:], "mean")


# The built-in cases, by name; their names are the keys of SYNTHETIC_EXPECTED.
SYNTHETIC_CASES: dict[str, SyntheticCase] = {
    "feasible": _synthetic(*FEASIBLE),
    "infeasible": _synthetic(*INFEASIBLE),
    "empty": _synthetic(*EMPTY),
}


def run_synthetic(
    checker: CheckerAdapter,
    solver: Solver = run_solver,
    cases: Mapping[str, SyntheticCase] = SYNTHETIC_CASES,
    replay: ReplayAdapter | None = None,
) -> dict[str, str]:
    """Run a lab's checker on each synthetic case and return each case's verdict.

    Params: checker is the lab's CheckerAdapter; solver re-derives "smtlib" derivations (run_solver by default);
    replay is the lab's adapter for "lean-input" and "exact" derivations, as Adapters.replay; cases maps a name to
    its SyntheticCase, and the names are those of SYNTHETIC_EXPECTED, so a lab gives its own claim's shape under the
    same names. SYNTHETIC_CASES holds the built-in mean cases.

    As in the pipeline, each result goes through build_evidence, which refuses a malformed result, or one that
    names another claim or unit than the case's, and applies the population rule. Each decisive verdict is then derived again by replay_evidence, with the solver and the replay
    adapter. A decisive verdict that is not verified gives ERROR, so it is never reported as the expected verdict.
    A verdict that replay_evidence refuses (verdict_mismatch, for example) is raised as the BettongError it is.
    Nothing is written.

    Returns {case name: verdict value}. A BettongError from the checker, the solver, the adapter or build_evidence
    passes through unchanged. Side effects: whatever the checker, solver and adapter do.
    """
    actor = Actor("operator", "synthetic-operator", "synthetic-session")
    verdicts: dict[str, str] = {}
    for name, case in cases.items():
        checked = deepcopy(case)  # the checker may change what it is given
        claim = checker.check(case.claim_id, checked.records, checked.reported, checked.contract)
        record = build_evidence(
            contract=case.contract,
            claim=claim,
            source={
                "id": "synthetic-readings",
                "url": "https://widgets.example/readings",
                "sha256": "a" * 64,
                "ref": "row 1",
            },
            subject={"ref": case.reported["unit_ref"], "grain": {"claim_id": case.claim_id}},
            actor=actor,
            git_revision="synthetic",
        )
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
