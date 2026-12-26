"""Several claims per unit: one record, row and table line for each pair (claim_id, unit_ref).

The lab has two claims that share units and list different ones: "average" (published mean) on w1, w2 and w3,
"extreme" (published maximum) on w2, w3 and w4. w2 is SAT for one claim and UNSAT for the other. The pairs
(average, w1) and (extreme, w4) have the same verdict, so exchanging them leaves every count as it was. The
contract lists "extreme" first, so the order of pairs cannot come from the contract.
"""

import copy
import hashlib
import json
from collections.abc import Callable, Iterator, Mapping
from dataclasses import replace
from itertools import groupby
from pathlib import Path
from typing import Any

import pytest
from lab import VERIFIER, Lab, asset, missing_pairs, refused, remembered_events, write_json

from bettong.audit import audit_failures, check_coverage, recount_frame
from bettong.canonical import canonical_json_bytes, digest_of, seal_record, sha256_hex
from bettong.contracts import validate_contract
from bettong.errors import BettongError
from bettong.evidence import check_evidence, checked_packs
from bettong.exact import format_rational, parse_rational, smt_real
from bettong.ledger import STATEMENTS, Actor, build_attestation
from bettong.policy import Policy, can_promote
from bettong.publication import (
    build_manifest,
    claim_digest_for,
    derive_publication,
    evidence_rows,
    validate_manifest,
)
from bettong.regression import NegativeControl
from bettong.replaykit import build_replay_kit, verify_replay_kit
from bettong.schemas import validate_instance
from bettong.solver import Verdict, run_solver
from bettong.testing import exploratory_contract, unit_rows

AVG, TOP = "average", "extreme"
FIELD = {AVG: "mean", TOP: "max"}
PAIRS = [(AVG, "w3"), (TOP, "w4"), (AVG, "w1"), (TOP, "w2"), (AVG, "w2"), (TOP, "w3")]  # not in order
VERDICTS = {  # in the order every table must have: by claim, then unit
    (AVG, "w1"): "UNSAT",
    (AVG, "w2"): "SAT",
    (AVG, "w3"): "SAT",
    (TOP, "w2"): "UNSAT",
    (TOP, "w3"): "SAT",
    (TOP, "w4"): "UNSAT",
}


def unit(mean: str | None, maximum: str | None, *readings: str) -> list[Any]:
    return [{"mean": mean, "max": maximum}, list(readings)]


# {unit: [published values, or None for a unit without a reported row, readings]}
DATA = {
    "w1": unit("1", "9", "1", "3"),
    "w2": unit("2", "4", "1", "3"),
    "w3": unit("3", "4", "2", "4"),
    "w4": unit("1", "6", "5"),
}
GOLDEN = {"g1": unit("2", "4", "1", "3"), "g2": unit("1", "3", "1", "3")}
EXPECTED = {AVG: {"g1": "SAT", "g2": "UNSAT"}, TOP: {"g1": "UNSAT", "g2": "SAT"}}
RECOUNT = {
    AVG: {"expected": 3, "compatible": 2, "contradictory": 1},
    TOP: {"expected": 3, "compatible": 1, "contradictory": 2},
}
COLUMNS = ["claim_id", "unit_ref", "verdict", "reported.published.mean", "reported.published.max"]
CSV = b"""claim_id,unit_ref,verdict,reported.published.mean,reported.published.max
average,w1,UNSAT,1,not used
average,w2,SAT,2,not used
average,w3,SAT,3,not used
extreme,w2,UNSAT,not used,4
extreme,w3,SAT,not used,4
extreme,w4,UNSAT,not used,6
"""


def observe(name: str, entry: list[Any]) -> list[dict[str, Any]]:
    published, readings = entry
    rows = [] if published is None else [("published", {k: v or "" for k, v in published.items()})]
    rows += [("readings", {"n": str(at), "reading": reading}) for at, reading in enumerate(readings, 1)]
    return [
        {"unit_ref": name, "table": table, "ref": f"{name} row {number}", "values": values}
        for number, (table, values) in enumerate(rows)
    ]


class Reader:
    def __init__(self, pairs: Any = PAIRS, change: Callable[[list[Any]], list[Any]] = list) -> None:
        self.pairs, self.change = pairs, change

    def expected_units(self, contract: dict[str, Any]) -> Any:
        return (pair for pair in self.pairs)  # an Iterable, not a list

    def decode(self, raw_path: Path, contract: dict[str, Any]) -> list[Any]:
        data = json.loads(raw_path.read_text(encoding="utf-8"))
        return self.change([row for name in data for row in observe(name, data[name])])


class Checker:
    """A correct checker of both claims. It empties its inputs afterwards: every call must get fresh copies."""

    def __init__(
        self,
        forced: Mapping[tuple[str, str], str] | None = None,
        only: tuple[str, str] | None = None,
        **result: Any,
    ) -> None:
        self.forced = forced or {}
        self.only, self.result = only, result  # result replaces parts of every answer, or of one pair's
        self.calls: list[tuple[str, str]] = []

    def check(self, claim_id: str, name: str, rows: Any, contract: Any) -> Any:
        field = FIELD[claim_id]
        self.calls.append((claim_id, name))
        said = rows["published"][0]["values"][field]["value"]
        given = [item["values"]["reading"]["value"] for item in rows["readings"]]
        readings = [parse_rational(reading) for reading in given if reading is not None]
        verdict, payload, found = "UNAVAILABLE", "", None
        if readings:
            found = sum(readings) / len(readings) if claim_id == AVG else max(readings)
        if said is not None and found is not None:
            published = parse_rational(said)
            verdict = "SAT" if published == found else "UNSAT"
            terms = [smt_real(reading) for reading in readings]
            if claim_id == AVG:
                total = f"(+ 0.0 {' '.join(terms)})"
                payload = f"(assert (= {smt_real(published)} (/ {total} {len(terms)}.0)))"
            else:
                above = " ".join(f"(>= {smt_real(published)} {term})" for term in terms)
                equal = " ".join(f"(= {smt_real(published)} {term})" for term in terms)
                payload = f"(assert (and true {above} (or false {equal})))"
        verdict = self.forced.get((claim_id, name), verdict)
        rows["readings"].clear()
        rows["published"][0]["values"].clear()
        return {
            "unit_ref": name,
            "claim_id": claim_id,
            "verdict": verdict,
            "recomputed": {field: None if found is None else format_rational(found)},
            "subclaims": [{"id": field, "verdict": verdict, "detail": ""}],
            "assumptions": [],
            "derivation": {"kind": "smtlib", "payload": payload},
            "population": {"expected": len(readings), "observed": len(readings)},
            **(self.result if self.only in (None, (claim_id, name)) else {}),
        }


class Recount:
    """Counts straight from the source files, without Reader or Checker. says replaces what it finds."""

    def __init__(self, says: Any = None, pairs: Any = PAIRS) -> None:
        self.says, self.pairs = says, pairs

    def recompute(self, source_refs: list[dict[str, str]], contract: Any) -> Any:
        if self.says is not None:
            return copy.deepcopy(self.says)
        data = {}
        for ref in source_refs:
            data |= json.loads(Path(ref["path"]).read_text(encoding="utf-8"))
        counts = {claim: {"expected": 0, "compatible": 0, "contradictory": 0} for claim in (AVG, TOP)}
        for claim, name in self.pairs:
            counts[claim]["expected"] += 1
            published, readings = data.get(name, (None, []))
            said = None if published is None else published[FIELD[claim]]
            if said is not None and readings:
                numbers = [parse_rational(reading) for reading in readings]
                found = sum(numbers) / len(numbers) if claim == AVG else max(numbers)
                counts[claim]["compatible" if parse_rational(said) == found else "contradictory"] += 1
        return counts


class Formatter:
    def derive_fields(self, rows: Iterator[dict[str, str]]) -> dict[str, str]:
        wrong = [f"{row['claim_id']}/{row['unit_ref']}" for row in rows if row["verdict"] == "UNSAT"]
        return {"result": " ".join(wrong)}


def control(claim_id: str, verdict: str) -> NegativeControl:
    # Of the readings 1 and 3 the mean is 2 and the maximum 3: run as the other claim, the verdict is reversed.
    said = {(AVG, "SAT"): "2", (AVG, "UNSAT"): "3", (TOP, "SAT"): "3", (TOP, "UNSAT"): "2"}[claim_id, verdict]
    return NegativeControl(
        name=f"{claim_id} {verdict}",
        unit_ref="control",
        rows=unit_rows(observe("control", unit(said, said, "1", "3"))),
        expected=Verdict(verdict),
        claim_id=claim_id,
    )


def tables() -> list[dict[str, Any]]:
    """The tables of exploratory_contract(), with a published maximum beside the mean."""
    published, readings = exploratory_contract()["tables"]
    (mean,) = published["fields"]
    return [{**published, "fields": [mean, {**mean, "id": "max", "meaning": "published maximum"}]}, readings]


def two(
    root: Path,
    *,
    data: Mapping[str, Any] = DATA,
    golden: Mapping[str, Any] = GOLDEN,
    expected: Any = EXPECTED,
    columns: list[str] = COLUMNS,
    minimum: str = "1/2",
    inconclusive: int = 0,
    **adapters: Any,
) -> Lab:
    """A frozen lab with the two claims. adapters replace the lab's own."""
    root.mkdir(exist_ok=True)
    lab = Lab(
        root,
        tables=tables(),
        claims=[
            {
                "id": claim,
                "description": f"Published {FIELD[claim]}.",
                "population_id": "widgets",
                "check": "lab",
                "fields": [f"published.{FIELD[claim]}", "readings.reading"],
            }
            for claim in (TOP, AVG)
        ],
        regression={
            "golden_ref": "golden.json",
            "golden_sha256": sha256_hex(json.dumps(golden).encode()),
            "expected": expected,
        },
        promotion={
            "min_coverage": minimum,
            "max_inconclusive": inconclusive,
            "require_independent_replication": True,
        },
        publication={"csv_columns": columns, "allow_preliminary": False},
    )
    write_json(lab.golden_path, golden)
    write_json(lab.archive_path, data)
    lab.requests = [{"source_id": "archive", "path": str(lab.archive_path)}]
    lab.adapters = {
        "reader": Reader(),
        "checker": Checker(),
        "independent": Recount(),
        "formatter": Formatter(),
        "solver": run_solver,
        "controls": (control(AVG, "UNSAT"),),
        **adapters,
    }
    return lab


def stored(lab: Lab) -> dict[str, Any]:
    """Every asset the run's state names, and the evidence records in the order of the evidence asset."""
    with lab.open("session-check") as run:
        found = {name: run.store.get_asset(digest) for name, digest in assets(run)}
        index = found.get("evidence", {"packs": []})
        found["packs"] = [run.store.get_pack(entry["sha256"]) for entry in index["packs"]]
        found["records"] = [record for pack in found["packs"] for record in pack]
        found["contract"] = run.contract
        if "edition" in found:
            found["csv"] = run.store.get_asset_bytes(found["edition"]["files"]["evidence.csv"])
    return found


def assets(run: Any) -> Iterator[tuple[str, str]]:
    for name, digest in run.state.digests.items():
        if name not in ("claim", "supersedes"):
            yield name, digest


def qualification(lab: Lab) -> set[str]:
    """Run up to the audit, then qualify, which must be blocked. Return the failed codes."""
    with lab.open() as run:
        lab.advance(run, "build_audit_report")
        refused("not_qualified", lab.phase, run, "qualify_investigation")
        results = run.store.get_asset(lab.ledger.events()[-1]["outputs"]["qualification"])
    return {failure["code"] for failure in results["failures"]}


def pair(row: Mapping[str, Any]) -> tuple[str, str]:
    return row["claim_id"], row["unit_ref"]


def grain(record: Mapping[str, Any]) -> tuple[str, str]:
    return record["subject"]["grain"]["claim_id"], record["subject"]["ref"]


def by_claim(records: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
    """The records in one pack per claim, in order, as the pipeline would store them."""
    ordered = sorted(records, key=grain)
    return [list(found) for _, found in groupby(ordered, key=lambda record: grain(record)[0])]


def pack_bytes(pack: list[dict[str, Any]]) -> bytes:
    return b"".join(canonical_json_bytes(record) + b"\n" for record in pack)


def entry(pack: list[dict[str, Any]]) -> dict[str, Any]:
    """What an index says of a pack, without checking it."""
    return {
        "claim_id": grain(pack[0])[0],
        "first": pack[0]["subject"]["ref"],
        "last": pack[-1]["subject"]["ref"],
        "records": len(pack),
        "sha256": sha256_hex(pack_bytes(pack)),
    }


def relabel(record: Mapping[str, Any], claim_id: str) -> dict[str, Any]:
    """The record as evidence of another claim, sealed again. It reports that claim's value of its own rows, so that
    nothing in it says otherwise.
    """
    subject = {**record["subject"], "grain": {"claim_id": claim_id}}
    reported = record["reported"]
    if claim_id in FIELD:
        text = record["rows"]["published"][0]["values"][FIELD[claim_id]]
        value = format_rational(parse_rational(text)) if text else None
        reported = {f"published.{FIELD[claim_id]}": value}
    return seal_record({**record, "subject": subject, "reported": reported})


@pytest.fixture(scope="module", autouse=True)
def quick_ledger() -> Iterator[None]:
    with remembered_events():
        yield


@pytest.fixture(scope="module")
def promoted(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
    """The stored assets of one promoted run. Tests must copy before they change anything."""
    lab = two(tmp_path_factory.mktemp("promoted") / "lab")
    lab.reach("promote_publication")
    return stored(lab)


@pytest.fixture(scope="module")
def checked(tmp_path_factory: pytest.TempPathFactory) -> Lab:
    """A lab up to check_population. Use copies."""
    lab = two(tmp_path_factory.mktemp("checked") / "lab")
    with lab.open() as run:
        lab.advance(run, "check_population")
    return lab


# From freeze to a verified kit


def test_two_claims_from_freeze_to_a_verified_kit(tmp_path: Path) -> None:
    checker = Checker()
    lab = two(tmp_path / "lab", checker=checker)
    with lab.open() as run:
        lab.advance(run, "validate_population")
        assert missing_pairs(run) == []
        lab.advance(run, "check_population")
    assert sorted(checker.calls) == list(VERDICTS)  # once for each expected pair, and for no other

    lab.reach("promote_publication")
    made = stored(lab)
    records, index, audit = made["records"], made["evidence"], made["audit"]
    assert index["packs"] == [entry(pack) for pack in made["packs"]] == audit["packs"]
    assert [(e["claim_id"], e["first"], e["last"], e["records"]) for e in index["packs"]] == [
        (AVG, "w1", "w3", 3),
        (TOP, "w2", "w4", 3),
    ]
    assert [grain(record) for record in records] == list(VERDICTS)
    assert [record["verdict"] for record in records] == list(VERDICTS.values())

    assert audit["schema"] == "bettong.audit-report/4"
    assert audit["made_by"] == index["made_by"]
    assert "rows" not in audit
    zero = dict.fromkeys(("inconclusive", "unavailable", "missing", "blocked"), 0)
    assert audit["counts"] == {"expected": 6, "processed": 6, "compatible": 3, "contradictory": 3, **zero}
    lab = {"processed": 3, "check": "lab", **zero}
    assert audit["claims"] == {claim: {**counts, **lab} for claim, counts in RECOUNT.items()}
    assert audit["frame"]["expected"] == {AVG: 3, TOP: 3}
    assert "expected_units" not in audit["frame"]

    assert made["csv"] == CSV
    assert made["edition"]["result"] == "average/w1 extreme/w2 extreme/w4"

    kit = tmp_path / "kit"
    build_replay_kit(
        kit,
        contract=made["contract"],
        audit=audit,
        evidence=made["packs"],
        manifest=made["edition"],
        attestation=made["attestation"],
    )
    result = verify_replay_kit(kit, solver=run_solver)
    assert (result.verified, result.inconclusive, result.fully_replayed) == (6, 0, True)
    assert (result.claims, result.unverified) == (audit["claims"], ())
    assert result.claim_digest == made["edition"]["claim_digest"]


@pytest.mark.parametrize("wrong", [{"claim_id": TOP}, {"claim_id": "ghost"}, {"unit_ref": "w2"}])
def test_a_result_that_names_another_claim_or_unit_is_refused(tmp_path: Path, wrong: dict[str, str]) -> None:
    lab = two(tmp_path, checker=Checker(**wrong))
    with lab.open() as run:
        lab.advance(run, "validate_population")
        refused("claim_invalid", lab.phase, run, "check_population")


# A claim whose own published field is blank


def one_weak_claim(**maximum: str | None) -> dict[str, Any]:
    """DATA with other published maxima, by unit."""
    return DATA | {name: [{**DATA[name][0], "max": said}, DATA[name][1]] for name, said in maximum.items()}


ONE_BLANK_MAXIMUM = one_weak_claim(w2=None)
NO_READING = DATA | {"w2": [DATA["w2"][0], ["", ""]]}


class Hostile(Checker):
    """Decides every unit whose published field is blank, with a payload that Z3 confirms."""

    def __init__(self, verdict: str) -> None:
        super().__init__()
        self.verdict = verdict

    def check(self, claim_id: str, name: str, rows: Any, contract: Any) -> Any:
        blank = rows["published"][0]["values"][FIELD[claim_id]]["value"] is None
        result = super().check(claim_id, name, rows, contract)
        if not blank:
            return result
        payload = "(assert true)" if self.verdict == "SAT" else "(assert false)"
        subclaims = [{"id": FIELD[claim_id], "verdict": self.verdict, "detail": ""}]
        derivation = {"kind": "smtlib", "payload": payload}
        return result | {"verdict": self.verdict, "subclaims": subclaims, "derivation": derivation}


@pytest.mark.parametrize("verdict", ["SAT", "UNSAT"])
def test_a_blank_field_is_never_decided_though_the_other_claims_is_filled(
    tmp_path: Path, verdict: str
) -> None:
    lab = two(tmp_path, data=one_weak_claim(w2=None, w3=None), checker=Hostile(verdict))
    assert qualification(lab) == {"claim_coverage_below_minimum"}
    made = stored(lab)
    verdicts = {grain(record): record["verdict"] for record in made["records"]}
    assert verdicts == VERDICTS | {(TOP, "w2"): "UNAVAILABLE", (TOP, "w3"): "UNAVAILABLE"}
    top = made["audit"]["claims"][TOP]
    assert (top["unavailable"], top["compatible"], top["contradictory"]) == (2, 0, 1)


def answering(verdict: str, **says: Any) -> Checker:
    """A correct checker, but for (TOP, "w2"): that verdict, a payload Z3 confirms, and says."""
    payload = {"SAT": "(assert true)", "UNSAT": "(assert false)"}.get(verdict, "")
    derivation = {"kind": "smtlib", "payload": payload}
    return Checker(only=(TOP, "w2"), verdict=verdict, derivation=derivation, **says)


@pytest.mark.parametrize("verdict", ["SAT", "UNSAT", "UNKNOWN", "TIMEOUT"])
@pytest.mark.parametrize(
    "says",
    [{"recomputed": {"max": None}}, {"recomputed": {}}],
    ids=["recomputed null", "recomputed nothing"],
)
def test_only_a_decision_needs_values_to_show(tmp_path: Path, verdict: str, says: dict[str, Any]) -> None:
    """The unit is healthy. UNKNOWN and TIMEOUT stay, so max_inconclusive still counts them."""
    decisive = verdict in ("SAT", "UNSAT")
    found = {TOP: {"expected": 3, "compatible": 1, "contradictory": 1}}  # without w2
    lab = two(tmp_path, checker=answering(verdict, **says), independent=Recount(RECOUNT | found))
    with lab.open() as run:
        lab.advance(run, "build_audit_report")
        if decisive:
            lab.phase(run, "qualify_investigation")
        else:
            refused("not_qualified", lab.phase, run, "qualify_investigation")
            results = run.store.get_asset(lab.ledger.events()[-1]["outputs"]["qualification"])
            assert {failure["code"] for failure in results["failures"]} == {"inconclusive_overrun"}
    verdicts = {grain(record): record["verdict"] for record in stored(lab)["records"]}
    assert verdicts == VERDICTS | {(TOP, "w2"): "UNAVAILABLE" if decisive else verdict}


@pytest.mark.parametrize("verdict", ["SAT", "UNSAT", "UNKNOWN", "TIMEOUT", "ERROR"])
@pytest.mark.parametrize(
    ("data", "says"),
    [
        (ONE_BLANK_MAXIMUM, {"recomputed": {"max": "4"}}),
        (NO_READING, {"recomputed": {"max": "4"}, "population": {"expected": 2, "observed": 2}}),
    ],
    ids=["own field blank", "no usable record"],
)
def test_without_data_any_verdict_but_error_is_unavailable(
    tmp_path: Path, verdict: str, data: dict[str, Any], says: dict[str, Any]
) -> None:
    lab = two(tmp_path, data=data, checker=answering(verdict, **says))
    with lab.open() as run:
        lab.advance(run, "check_population")
    verdicts = {grain(record): record["verdict"] for record in stored(lab)["records"]}
    assert verdicts[TOP, "w2"] == ("ERROR" if verdict == "ERROR" else "UNAVAILABLE")


@pytest.mark.parametrize("value", [None, "4"])
def test_a_checker_cannot_state_a_reported_value(tmp_path: Path, value: str | None) -> None:
    lab = two(tmp_path, checker=Checker(reported={"median": value}))
    with lab.open() as run:
        lab.advance(run, "validate_population")
        refused("claim_invalid", lab.phase, run, "check_population")


# The reader and the population


@pytest.mark.parametrize(
    ("extra", "code"),
    [
        (("ghost", "w1"), "expected_units_invalid"),
        (("", "w1"), "expected_units_invalid"),
        ((AVG, ""), "expected_units_invalid"),
        ((AVG, 1), "expected_units_invalid"),
        ((None, "w1"), "expected_units_invalid"),
        ((AVG, " "), "expected_units_invalid"),
        ("w1", "expected_units_invalid"),  # the shape of 1.x
        ((AVG, "w1", "w1"), "expected_units_invalid"),
        ((AVG, "w1"), "duplicate_unit"),
    ],
)
def test_expected_pairs_are_checked(tmp_path: Path, extra: Any, code: str) -> None:
    lab = two(tmp_path, reader=Reader([*PAIRS, extra]))
    with lab.open() as run:
        lab.advance(run, "decode_population")
        refused(code, lab.phase, run, "validate_population")


@pytest.mark.parametrize(
    ("change", "phase", "code"),
    [
        (lambda rows: [{**rows[0], "claim_id": AVG}, *rows[1:]], "decode_population", "observation_invalid"),
        (lambda rows: [*rows, rows[0]], "decode_population", "duplicate_record"),
        (lambda rows: [*rows, rows[1]], "decode_population", "duplicate_record"),
        (lambda rows: rows + observe("w5", DATA["w1"]), "validate_population", "out_of_frame"),
    ],
)
def test_observations_name_no_claim_and_stay_in_the_frame(
    tmp_path: Path, change: Any, phase: str, code: str
) -> None:
    lab = two(tmp_path, reader=Reader(change=change))
    with lab.open() as run:
        lab.advance(run, "acquire_sources" if phase == "decode_population" else "decode_population")
        refused(code, lab.phase, run, phase)


def test_missing_is_counted_by_pair(tmp_path: Path) -> None:
    checker = Checker()
    data = {"w1": DATA["w1"], "w2": [None, ["1", "3"]], "w3": DATA["w3"]}  # w2: no reported row; w4: no row
    lab = two(tmp_path, data=data, checker=checker)
    with lab.open() as run:
        lab.advance(run, "validate_population")
        assert missing_pairs(run) == [
            [AVG, "w2"],
            [TOP, "w2"],
            [TOP, "w4"],
        ]
        lab.advance(run, "check_population")
    assert sorted(checker.calls) == [(AVG, "w1"), (AVG, "w3"), (TOP, "w3")]
    codes = qualification(lab)
    audit = stored(lab)["audit"]
    assert audit["frame"]["expected"] == {AVG: 3, TOP: 3}
    assert (audit["claims"][AVG]["missing"], audit["claims"][TOP]["missing"]) == (1, 2)
    assert (audit["counts"]["missing"], audit["counts"]["processed"]) == (3, 3)
    assert codes == {"missing_units", "claim_coverage_below_minimum"}


def test_the_recount_counts_pairs(promoted: dict[str, Any]) -> None:
    contract, packs = promoted["contract"], promoted["packs"]

    def counted(expected: list[tuple[str, str]]) -> dict[str, dict[str, int]]:
        return recount_frame(contract, checked_packs(packs, contract=contract), expected)

    counts = counted(PAIRS)
    assert {claim: (found["expected"], found["compatible"]) for claim, found in counts.items()} == {
        AVG: (3, 2),
        TOP: (3, 1),
    }
    refused("duplicate_unit", counted, [*PAIRS, PAIRS[0]])
    refused("out_of_frame", counted, [item for item in PAIRS if item != (TOP, "w4")])
    refused("duplicate_unit", list, checked_packs([[*packs[0], packs[0][-1]]]))


# The frame that validation judged holds to the end

FRAME_CODE = "frame_mismatch"


@pytest.mark.parametrize("phase", ["replicate_independent", "build_audit_report", "qualify_investigation"])
@pytest.mark.parametrize(
    "later",
    [[item for item in PAIRS if item != (TOP, "w4")], [*PAIRS, (TOP, "w1")]],
    ids=["missing pair dropped", "pair added"],
)
def test_the_reader_cannot_change_the_frame(tmp_path: Path, phase: str, later: list[Any]) -> None:
    data = {name: entry for name, entry in DATA.items() if name != "w4"}  # (TOP, "w4") is missing
    lab = two(tmp_path, data=data)
    order = ["check_population", "replicate_independent", "build_audit_report", "qualify_investigation"]
    with lab.open() as run:
        lab.advance(run, order[order.index(phase) - 1])
    # The recount expects what the reader now does, so only the frame of validation can tell.
    with lab.open(reader=Reader(later), independent=Recount(pairs=later)) as run:
        refused(FRAME_CODE, lab.phase, run, phase)


@pytest.mark.parametrize(
    "later",
    [[item for item in PAIRS if item != (TOP, "w4")], [*PAIRS, (TOP, "w1")]],
    ids=["pair dropped", "pair added"],
)
def test_the_verifiers_reader_cannot_change_the_frame(tmp_path: Path, later: list[Any]) -> None:
    lab = two(tmp_path)
    lab.reach("build_publication_candidate")
    with lab.open(**VERIFIER, reader=Reader(later), independent=Recount(pairs=later)) as run:
        refused(FRAME_CODE, lab.phase, run, "attest_publication")


def test_the_audit_names_the_frame_it_was_held_against(promoted: dict[str, Any]) -> None:
    assert promoted["audit"]["inputs"]["frame"] == digest_of(promoted["frame"])


# Gates


def test_one_claim_cannot_hide_the_low_coverage_of_the_other(tmp_path: Path) -> None:
    weak = one_weak_claim(w2=None, w3=None)  # 4 of 6 decided, above 1/2, but only 1 of 3 of "extreme"
    lab = two(tmp_path, data=weak)
    assert qualification(lab) == {"claim_coverage_below_minimum"}
    made = stored(lab)
    (failure,) = audit_failures(made["audit"], made["contract"], made["packs"])
    assert failure["code"] == "claim_coverage_below_minimum"
    assert TOP in failure["next_action"] and AVG not in failure["next_action"]


def test_each_claim_at_the_minimum_passes(tmp_path: Path) -> None:
    lab = two(tmp_path, data=one_weak_claim(w2=None, w3=None), minimum="1/3")
    lab.reach("qualify_investigation")


def test_a_claim_without_a_decided_unit_fails_any_minimum(tmp_path: Path) -> None:
    lab = two(tmp_path, data=one_weak_claim(w2=None, w3=None, w4=None), minimum="0")
    assert qualification(lab) == {"claim_coverage_below_minimum"}


def test_a_claim_with_no_expected_pair_fails(tmp_path: Path) -> None:
    pairs = [item for item in PAIRS if item[0] == AVG]
    data = {name: entry for name, entry in DATA.items() if name != "w4"}
    lab = two(tmp_path, data=data, reader=Reader(pairs), minimum="0", independent=Recount(pairs=pairs))
    assert qualification(lab) == {"claim_coverage_below_minimum"}
    assert stored(lab)["audit"]["frame"]["expected"].get(TOP, 0) == 0


@pytest.mark.parametrize(
    ("verdict", "allowed", "code"),
    [("UNKNOWN", 1, "inconclusive_overrun"), ("ERROR", 0, "blocked_units")],
)
def test_inconclusive_and_blocked_stay_totals(tmp_path: Path, verdict: str, allowed: int, code: str) -> None:
    forced = {(AVG, "w2"): verdict, (TOP, "w3"): verdict}  # one of each claim
    recount = Recount(
        {
            AVG: {"expected": 3, "compatible": 1, "contradictory": 1},
            TOP: {"expected": 3, "compatible": 0, "contradictory": 2},
        }
    )
    lab = two(tmp_path, checker=Checker(forced), inconclusive=allowed, independent=recount)
    assert qualification(lab) == {code}


# The audit


def edit(document: dict[str, Any], change: Callable[[dict[str, Any]], Any]) -> dict[str, Any]:
    document = copy.deepcopy(document)
    change(document)
    return document


def swap(mapping: dict[str, Any], first: str = AVG, second: str = TOP) -> None:
    mapping[first], mapping[second] = mapping[second], mapping[first]


def shift(audit: dict[str, Any], name: str) -> None:
    """Move one count from one claim to the other. The totals stay."""
    audit["claims"][AVG][name] += 1
    audit["claims"][TOP][name] -= 1


def drop_claim(audit: dict[str, Any]) -> None:
    """Take every pack of TOP out of the audit, with all its counts."""
    audit["packs"] = [item for item in audit["packs"] if item["claim_id"] != TOP]
    audit["counts"] = dict(audit["claims"][AVG])
    audit["claims"][TOP] = dict.fromkeys(audit["claims"][TOP], 0)
    audit["frame"]["expected"][TOP] = 0


def swap_pack_claims(audit: dict[str, Any]) -> None:
    first, second = audit["packs"]
    first["claim_id"], second["claim_id"] = second["claim_id"], first["claim_id"]


FORGED_AUDITS: dict[str, tuple[Callable[[dict[str, Any]], Any], str]] = {
    "claims swapped": (lambda a: swap(a["claims"]), "count_mismatch"),
    "compatible moved": (lambda a: shift(a, "compatible"), "count_mismatch"),
    "expected moved": (lambda a: shift(a, "expected"), "count_mismatch"),
    "frame moved": (lambda a: a["frame"]["expected"].update({AVG: 4, TOP: 2}), "count_mismatch"),
    "pack claims exchanged": (swap_pack_claims, "evidence_mismatch"),
    "claim without counts": (lambda a: a["claims"].pop(TOP), "count_mismatch"),
    "pack listed twice": (lambda a: a["packs"].append(dict(a["packs"][0])), "evidence_mismatch"),
    "claim dropped": (drop_claim, "claim_coverage_below_minimum"),
    "counts of an unknown claim": (
        lambda a: a["claims"].update(ghost=dict.fromkeys(a["counts"], 0)),
        "count_mismatch",
    ),
    "frame of an unknown claim": (lambda a: a["frame"]["expected"].update(ghost=5), "count_mismatch"),
}


@pytest.mark.parametrize("name", FORGED_AUDITS)
def test_a_forged_audit_fails_its_gates(promoted: dict[str, Any], name: str) -> None:
    change, code = FORGED_AUDITS[name]
    contract, packs = promoted["contract"], promoted["packs"]
    assert audit_failures(promoted["audit"], contract, packs) == []
    forged = edit(promoted["audit"], change)
    listed = {item["claim_id"] for item in forged["packs"]}
    given = [pack for pack in packs if grain(pack[0])[0] in listed]
    assert code in {failure["code"] for failure in audit_failures(forged, contract, given)}


def test_a_record_of_an_unknown_claim_fails_the_gates(promoted: dict[str, Any]) -> None:
    contract, packs = promoted["contract"], promoted["packs"]
    ghost = [relabel(packs[0][0], "ghost")]
    audit = edit(promoted["audit"], lambda a: a["packs"].append(entry(ghost)))
    (failure,) = audit_failures(audit, contract, [*packs, ghost])
    assert failure["code"] == "out_of_frame"


def test_the_frame_is_held_against_the_expected_pairs(promoted: dict[str, Any]) -> None:
    contract, audit, packs = promoted["contract"], promoted["audit"], promoted["packs"]
    check_coverage(audit, contract, packs, PAIRS)
    moved = edit(audit, lambda a: a["frame"]["expected"].update({AVG: 4, TOP: 2}))  # the total stays
    refused("count_mismatch", check_coverage, moved, contract, packs, PAIRS)


@pytest.mark.parametrize(
    "change",
    [
        lambda a: a.update(schema="bettong.audit-report/2"),
        lambda a: a.pop("claims"),
        lambda a: a.pop("made_by"),
        lambda a: a.update(rows=[]),
        lambda a: a["packs"][0].pop("claim_id"),
        lambda a: a["claims"][AVG].pop("missing"),
        lambda a: a["frame"].update(expected_units=6),
    ],
)
def test_old_and_partial_audits_are_refused(promoted: dict[str, Any], change: Any) -> None:
    refused("schema_invalid", validate_instance, "audit-report", edit(promoted["audit"], change))


# Dishonest sessions: stored assets replaced, with a ledger event and state that fit


def forge(run: Any, phase: str, **payloads: Any) -> None:
    outputs = {name: run.store.put_asset(payload) for name, payload in payloads.items()}
    kept = {name: digest for name, digest in run.state.digests.items() if name not in outputs}
    event = run.ledger.append(
        {
            "investigation": run.contract["investigation"],
            "phase": phase,
            "actor": run.actor.to_dict(),
            "action": "run frozen",
            "status": "ok",
            "inputs": {"contract": run.state.contract_content_sha256, **kept},
            "outputs": outputs,
        }
    )
    head = {"seq": event["seq"], "hash": event["hash"]}
    run.state = replace(run.state, phase=phase, digests={**kept, **outputs}, ledger_head=head)
    run.state.save(run.state_path)


def forge_evidence(run: Any, change: Callable[[list[dict[str, Any]]], list[dict[str, Any]]]) -> None:
    index = asset(run, "evidence")
    records = change([record for item in index["packs"] for record in run.store.get_pack(item["sha256"])])
    packs = by_claim(records)
    for pack in packs:
        run.store.put_pack(canonical_json_bytes(record) for record in pack)
    forge(run, "check_population", evidence={**index, "packs": [entry(pack) for pack in packs]})


def claims_of(records: list[dict[str, Any]], **claims: str) -> list[dict[str, Any]]:
    """Records with another claim, given as {"<claim>_<unit>": new claim}."""
    return [
        relabel(record, claims["_".join(grain(record))]) if "_".join(grain(record)) in claims else record
        for record in records
    ]


def test_evidence_exchanged_within_a_unit_fails_the_recount(checked: Lab, tmp_path: Path) -> None:
    """Every pair and every total is as before. Only the recount by claim can tell."""
    lab = checked.copy(tmp_path / "lab")
    with lab.open() as run:
        forge_evidence(run, lambda records: claims_of(records, average_w2=TOP, extreme_w2=AVG))
        error = refused("replication_mismatch", lab.phase, run, "replicate_independent")
    assert all(word in str(error) for word in (AVG, TOP, "compatible", "contradictory"))


def test_evidence_moved_to_a_claim_that_does_not_list_the_unit(checked: Lab, tmp_path: Path) -> None:
    lab = checked.copy(tmp_path / "lab")
    with lab.open() as run:
        forge_evidence(run, lambda records: claims_of(records, average_w1=TOP, extreme_w4=AVG))
        # The recount or the audit, whichever first holds the rows against the frame.
        refused("out_of_frame", lab.advance, run, "build_audit_report")


@pytest.mark.parametrize(
    ("change", "code"),
    [
        (lambda records: records[:-1], "replication_mismatch"),
        (lambda records: [*records, records[0]], "duplicate_unit"),
    ],
)
def test_a_pair_removed_or_doubled_in_the_evidence(
    checked: Lab, tmp_path: Path, change: Any, code: str
) -> None:
    lab = checked.copy(tmp_path / "lab")
    with lab.open() as run:
        forge_evidence(run, change)
        refused(code, lab.phase, run, "replicate_independent")


def test_a_forged_audit_is_rebuilt_at_qualification(checked: Lab, tmp_path: Path) -> None:
    lab = checked.copy(tmp_path / "lab")
    with lab.open() as run:
        lab.advance(run, "build_audit_report")
        forge(run, "build_audit_report", audit=edit(asset(run, "audit"), lambda a: swap(a["claims"])))
        refused("audit_mismatch", lab.phase, run, "qualify_investigation")


# The verifier and the promotion hold each claim to the minimum, on their own


@pytest.mark.parametrize("minimum", ["1/2", "1/3"], ids=["below", "met"])
def test_attestation_and_promotion_each_apply_the_coverage_of_each_claim(
    tmp_path: Path, minimum: str
) -> None:
    """The operator skips qualification, then the verifier skips its gates. Only one claim's coverage is short,
    and at the lower minimum the same steps are all accepted.
    """
    lab = two(tmp_path, data=one_weak_claim(w2=None, w3=None), minimum=minimum)
    with lab.open() as run:
        lab.advance(run, "build_audit_report")
        forge(run, "qualify_investigation", qualification={})
        lab.phase(run, "build_publication_candidate")
    with lab.open(**VERIFIER) as run:
        if minimum == "1/3":
            lab.phase(run, "attest_publication")
        else:
            refused("not_qualified", lab.phase, run, "attest_publication")
            results = run.store.get_asset(lab.ledger.events()[-1]["outputs"]["verification"])
            assert {failure["code"] for failure in results["failures"]} == {"claim_coverage_below_minimum"}
            manifest = asset(run, "manifest")
            attestation = build_attestation(
                subject_digest=manifest["claim_digest"],
                actor=run.actor,
                statements=STATEMENTS,
                ledger_ref=next(
                    event["hash"]
                    for event in lab.ledger.events()
                    if event["phase"] == "build_publication_candidate"
                ),
            )
            forge(
                run,
                "attest_publication",
                verification=results,
                attestation=attestation,
                attested={**manifest, "status": "attested", "attestation": digest_of(attestation)},
            )
    with lab.open() as run:
        if minimum == "1/3":
            lab.phase(run, "promote_publication")
        else:
            error = refused("not_promotable", lab.phase, run, "promote_publication")
            assert "claim_coverage_below_minimum" in str(error)
            assert not list(lab.publication_dir.iterdir())


# The recount


@pytest.mark.parametrize(
    ("counts", "named"),
    [
        ({AVG: RECOUNT[TOP], TOP: RECOUNT[AVG]}, (AVG, TOP, "compatible", "contradictory")),
        ({AVG: {**RECOUNT[AVG], "expected": 4}, TOP: {**RECOUNT[TOP], "expected": 2}}, ("expected",)),
        ({AVG: RECOUNT[AVG]}, (TOP,)),
        ({**RECOUNT, "ghost": RECOUNT[AVG]}, ()),
        ({AVG: RECOUNT[AVG], TOP: {"expected": 3, "compatible": 1}}, (TOP, "contradictory")),
        ({"expected": 6, "compatible": 3, "contradictory": 3}, ()),  # the shape of 1.x
    ],
)
def test_a_recount_must_agree_claim_by_claim(
    checked: Lab, tmp_path: Path, counts: Any, named: tuple[str, ...]
) -> None:
    lab = checked.copy(tmp_path / "lab")
    with lab.open(independent=Recount(counts)) as run:
        error = refused("replication_mismatch", lab.phase, run, "replicate_independent")
    assert all(word in str(error) for word in named), error


def test_the_verifier_recounts_claim_by_claim(tmp_path: Path) -> None:
    lab = two(tmp_path)
    lab.reach("build_publication_candidate")
    with lab.open(**VERIFIER, independent=Recount({AVG: RECOUNT[TOP], TOP: RECOUNT[AVG]})) as run:
        refused("replication_mismatch", lab.phase, run, "attest_publication")


# Golden units and controls


def test_golden_checks_exactly_the_listed_pairs(tmp_path: Path) -> None:
    checker = Checker()
    expected = {AVG: EXPECTED[AVG], TOP: {"g1": "UNSAT"}}
    controls = (control(AVG, "UNSAT"), control(TOP, "SAT"))
    lab = two(tmp_path, expected=expected, checker=checker, controls=controls)
    lab.reach("qualify_investigation")
    golden = {(c, name) for c, name in checker.calls if name.startswith("g")}
    assert golden == {(AVG, "g1"), (AVG, "g2"), (TOP, "g1")}
    cases = stored(lab)["qualification"]["golden"]
    assert sorted(cases, key=pair) == [
        {"claim_id": claim, "unit_ref": name, "expected": verdict, "actual": verdict}
        for claim in (AVG, TOP)
        for name, verdict in expected[claim].items()
    ]


@pytest.mark.parametrize(
    "golden",
    [{"g1": GOLDEN["g1"]}, {"g1": GOLDEN["g1"], "g2": [None, ["1", "3"]]}],
    ids=["no row", "no reported row"],
)
def test_a_listed_golden_unit_without_a_reported_row_is_missing(tmp_path: Path, golden: Any) -> None:
    lab = two(tmp_path, golden=golden)
    assert "golden_regression" in qualification(lab)
    with lab.open() as run:
        results = run.store.get_asset(lab.ledger.events()[-1]["outputs"]["qualification"])
    actual = {pair(case): case["actual"] for case in results["golden"]}
    assert actual == {
        (AVG, "g1"): "SAT",
        (AVG, "g2"): "MISSING",
        (TOP, "g1"): "UNSAT",
        (TOP, "g2"): "MISSING",
    }


def test_a_golden_unit_that_no_claim_lists_is_refused(tmp_path: Path) -> None:
    lab = two(tmp_path, golden={**GOLDEN, "g3": GOLDEN["g1"]})
    with lab.open() as run:
        lab.advance(run, "build_audit_report")
        refused("unexpected_unit", lab.phase, run, "qualify_investigation")


def test_golden_verdicts_of_one_claim_do_not_serve_the_other(tmp_path: Path) -> None:
    lab = two(tmp_path, expected={AVG: EXPECTED[TOP], TOP: EXPECTED[AVG]})
    assert qualification(lab) == {"golden_regression"}


@pytest.mark.parametrize(
    "change",
    [
        lambda cases: cases.pop(),
        lambda cases: cases.append(dict(cases[0])),
        lambda cases: cases[0].update(claim_id=TOP if cases[0]["claim_id"] == AVG else AVG),
        lambda cases: cases[0].update(unit_ref="g9"),
    ],
    ids=["dropped", "doubled", "other claim", "other unit"],
)
def test_promotion_needs_exactly_the_golden_pairs(promoted: dict[str, Any], change: Any) -> None:
    contract, audit = promoted["contract"], promoted["audit"]
    results = {name: copy.deepcopy(promoted["qualification"][name]) for name in ("golden", "controls")}
    policy, attestation = Policy.from_contract(contract), promoted["attestation"]
    packs = promoted["packs"]
    assert can_promote(contract, audit, results, attestation, policy, evidence=packs).failures == ()
    change(results["golden"])
    gate = can_promote(contract, audit, results, attestation, policy, evidence=packs)
    assert "golden_regression" in {failure["code"] for failure in gate.failures}


@pytest.mark.parametrize(
    ("unit_of_top", "lacking", "other"),
    [({"g2": "SAT"}, "UNSAT", "SAT"), ({"g1": "UNSAT"}, "SAT", "UNSAT")],
)
def test_each_claim_needs_both_verdicts_of_its_own(
    tmp_path: Path, unit_of_top: dict[str, str], lacking: str, other: str
) -> None:
    expected = {AVG: EXPECTED[AVG], TOP: unit_of_top}
    theirs = (control(AVG, "UNSAT"), control(AVG, "SAT"), control(TOP, other))
    lab = two(tmp_path / "without", expected=expected, controls=theirs)
    assert qualification(lab) == {"negative_control_failed"}
    both = (*theirs, control(TOP, lacking))
    two(tmp_path / "with", expected=expected, controls=both).reach("qualify_investigation")


@pytest.mark.parametrize(
    "expected",
    [
        {AVG: EXPECTED[AVG]},
        {AVG: EXPECTED[AVG], TOP: {}},
        {AVG: "SAT,UNSAT", TOP: "UNSAT,SAT"},  # the shape of 1.x
    ],
    ids=["claim left out", "no unit", "joined text"],
)
def test_the_contract_lists_golden_units_for_every_claim(tmp_path: Path, expected: Any) -> None:
    controls = tuple(control(claim, verdict) for claim in (AVG, TOP) for verdict in ("SAT", "UNSAT"))
    with pytest.raises(BettongError):
        two(tmp_path, expected=expected, controls=controls).reach("qualify_investigation")


# Publication


@pytest.mark.parametrize(
    "columns", [["unit_ref", "verdict"], ["claim_id", "verdict"], ["verdict", "reported.published.mean"]]
)
def test_columns_must_tell_the_pairs_of_two_claims_apart(
    promoted: dict[str, Any], columns: list[str]
) -> None:
    contract = promoted["contract"]
    validate_contract(contract)
    publication = {**contract["publication"], "csv_columns": columns}
    changed = exploratory_contract(
        **{name: contract[name] for name in ("claims", "tables", "regression")}, publication=publication
    )
    refused("contract_invalid", validate_contract, changed)


def test_one_claim_needs_the_unit_column_only() -> None:
    def contract(*columns: str) -> dict[str, Any]:
        return exploratory_contract(publication={"csv_columns": list(columns), "allow_preliminary": False})

    validate_contract(contract("unit_ref", "verdict"))
    refused("contract_invalid", validate_contract, contract("claim_id", "verdict"))


def test_a_lab_with_ambiguous_columns_cannot_be_frozen(tmp_path: Path) -> None:
    refused("contract_invalid", two, tmp_path, columns=["unit_ref", "verdict"])


def republished(made: dict[str, Any], table: bytes) -> dict[str, Any]:
    """The edition with another table, its digests made to fit."""
    manifest = {**made["edition"], "files": {"evidence.csv": sha256_hex(table)}}
    return {**manifest, "claim_digest": claim_digest_for(manifest)}


@pytest.mark.parametrize(
    "change",
    [
        lambda lines: [line.replace(b"average", b"extreme") for line in lines],
        lambda lines: lines[:-1],
        lambda lines: [*lines, lines[-1]],
        lambda lines: [lines[0], *reversed(lines[1:])],
    ],
    ids=["claims renamed", "pair removed", "pair doubled", "other order"],
)
def test_a_forged_table_is_refused(promoted: dict[str, Any], change: Any) -> None:
    contract, packs, audit = promoted["contract"], promoted["packs"], promoted["audit"]
    validate_manifest(promoted["edition"], contract=contract, evidence=packs, audit=audit)
    table = b"".join(change(promoted["csv"].splitlines(keepends=True)))
    forged = republished(promoted, table)
    refused("csv_mismatch", validate_manifest, forged, contract=contract, evidence=packs, audit=audit)


def test_the_claim_digest_covers_the_counts_of_each_claim(promoted: dict[str, Any]) -> None:
    other = edit(promoted["audit"], lambda a: swap(a["claims"]))
    refused("audit_mismatch", validate_manifest, promoted["edition"], audit=other)


def test_records_and_manifests_of_1x_are_refused(promoted: dict[str, Any]) -> None:
    refused("schema_invalid", validate_manifest, {**promoted["edition"], "schema": "bettong.manifest/3"})
    record = seal_record({**promoted["records"][0], "schema": "bettong.evidence/3"})
    refused("schema_invalid", check_evidence, record)


# Kits, written by hand so that SHA256SUMS fits and only the inner checks can refuse


def write_kit(folder: Path, parts: Mapping[str, Any]) -> Path:
    named = {f"{name}.json": canonical_json_bytes(parts[name]) for name in parts if name != "evidence"}
    named |= {f"evidence/{sha256_hex(data)}.jsonl": data for data in map(pack_bytes, parts["evidence"])}
    (folder / "evidence").mkdir(parents=True)
    sums = ""
    for name, data in sorted(named.items()):
        (folder / name).write_bytes(data)
        sums += f"{hashlib.sha256(data).hexdigest()}  {name}\n"
    (folder / "SHA256SUMS").write_bytes(sums.encode())
    return folder


def kit_parts(made: Mapping[str, Any], *, bare: bool) -> dict[str, Any]:
    parts = {"contract": made["contract"], "audit": made["audit"], "evidence": made["packs"]}
    if not bare:
        parts |= {"manifest": made["edition"], "attestation": made["attestation"]}
    return copy.deepcopy(parts)


def records_of(parts: Mapping[str, Any]) -> list[dict[str, Any]]:
    return [record for pack in parts["evidence"] for record in pack]


def relist(parts: dict[str, Any], records: list[dict[str, Any]], *, audit_too: bool = True) -> None:
    """Pack the records again, and list the packs in the audit as a careful forger would."""
    parts["evidence"] = by_claim(records)
    if audit_too:
        parts["audit"]["packs"] = [entry(pack) for pack in parts["evidence"]]


def resealed(parts: dict[str, Any], claims: Mapping[tuple[str, str], str]) -> None:
    """Give records another claim, and list the packs that result. Counts are left as they are."""
    relist(parts, [relabel(r, claims[grain(r)]) if grain(r) in claims else r for r in records_of(parts)])


def recounted(parts: dict[str, Any]) -> None:
    """Make every count fit the records, keeping frame.expected."""
    audit = parts["audit"]
    for claim, counts in audit["claims"].items():
        verdicts = [r["verdict"] for r in records_of(parts) if grain(r)[0] == claim]
        counts.update(processed=len(verdicts), compatible=verdicts.count("SAT"))
        counts.update(contradictory=verdicts.count("UNSAT"))
        counts["missing"] = audit["frame"]["expected"][claim] - len(verdicts)
    for name in audit["counts"]:
        audit["counts"][name] = sum(counts[name] for counts in audit["claims"].values())


def remove(parts: dict[str, Any], claim_id: str, name: str, *, listed_too: bool = True) -> None:
    left = [record for record in records_of(parts) if grain(record) != (claim_id, name)]
    relist(parts, left, audit_too=listed_too)


def double(parts: dict[str, Any], claim_id: str, name: str) -> None:
    """Add a second record of a pair, with its place in the counts."""
    record = next(item for item in records_of(parts) if grain(item) == (claim_id, name))
    second = seal_record({**record, "assumptions": ["a second look"]})
    relist(parts, [*records_of(parts), second])
    parts["audit"]["frame"]["expected"][claim_id] += 1
    recounted(parts)


# Each exchange or removal below leaves the kit's own counts consistent unless its name says otherwise.
ENDS = {(AVG, "w1"): TOP, (TOP, "w4"): AVG}  # two UNSAT pairs: every count stays


def pack_claims_exchanged(parts: dict[str, Any]) -> None:
    swap_pack_claims(parts["audit"])


def records_exchanged(parts: dict[str, Any]) -> None:
    resealed(parts, ENDS)


def shown_as_the_other_claims(parts: dict[str, Any]) -> None:
    remove(parts, AVG, "w2")
    resealed(parts, {(TOP, "w2"): AVG})
    recounted(parts)


def record_of_an_unknown_claim(parts: dict[str, Any]) -> None:
    """One more record, of a claim the contract lacks, so that no count of a real claim changes."""
    relist(parts, [*records_of(parts), relabel(records_of(parts)[0], "ghost")])


def pair_removed(parts: dict[str, Any]) -> None:
    remove(parts, TOP, "w4")
    recounted(parts)


@pytest.mark.parametrize(
    ("change", "bare", "code"),
    [
        (record_of_an_unknown_claim, True, "kit_audit_mismatch"),
        (pack_claims_exchanged, True, "kit_audit_mismatch"),
        (pack_claims_exchanged, False, "kit_audit_mismatch"),
        (records_exchanged, False, "audit_mismatch"),
        (shown_as_the_other_claims, False, "audit_mismatch"),
        (pair_removed, False, "audit_mismatch"),
        (lambda p: remove(p, TOP, "w4"), True, "kit_audit_mismatch"),
        (lambda p: remove(p, TOP, "w4", listed_too=False), True, "kit_audit_mismatch"),
        (lambda p: double(p, TOP, "w2"), True, "duplicate_unit"),
        (lambda p: double(p, TOP, "w2"), False, "duplicate_unit"),
        (lambda p: p["audit"]["packs"].append(dict(p["audit"]["packs"][0])), True, "kit_audit_mismatch"),
        (lambda p: swap(p["audit"]["claims"]), True, "kit_audit_mismatch"),
        (lambda p: shift(p["audit"], "compatible"), True, "kit_audit_mismatch"),
        (lambda p: p["audit"]["frame"]["expected"].update({AVG: 4, TOP: 2}), True, "kit_audit_mismatch"),
    ],
)
def test_a_tampered_kit_is_refused(
    promoted: dict[str, Any], tmp_path: Path, change: Any, bare: bool, code: str
) -> None:
    verify_replay_kit(write_kit(tmp_path / "honest", kit_parts(promoted, bare=bare)), solver=run_solver)
    parts = kit_parts(promoted, bare=bare)
    change(parts)
    refused(code, verify_replay_kit, write_kit(tmp_path / "kit", parts))


@pytest.mark.parametrize(
    ("data", "pairs"),
    [
        (one_weak_claim(w2=None, w3=None), PAIRS),
        ({name: DATA[name] for name in ("w1", "w2", "w3")}, [item for item in PAIRS if item[0] == AVG]),
    ],
    ids=["low coverage", "claim without pairs"],
)
def test_an_attested_kit_needs_every_claim_covered(tmp_path: Path, data: Any, pairs: Any) -> None:
    """The publication is made with the public builders, past the gates that the pipeline would apply."""
    lab = two(tmp_path / "lab", data=data, reader=Reader(pairs), independent=Recount(pairs=pairs))
    with lab.open() as run:
        lab.advance(run, "build_audit_report")
    made = stored(lab)
    contract, packs, audit = made["contract"], made["packs"], made["audit"]
    _, files = derive_publication(evidence_rows(packs), COLUMNS)
    manifest = build_manifest(
        contract=contract,
        status="candidate",
        fields={},
        sources=made["sources"],
        files={"evidence.csv": sha256_hex(files["evidence.csv"])},
        audit=audit,
    )
    parts = {"contract": contract, "audit": audit, "evidence": packs, "manifest": manifest}
    verify_replay_kit(write_kit(tmp_path / "candidate", parts), solver=run_solver)

    attestation = build_attestation(
        subject_digest=manifest["claim_digest"],
        actor=Actor("verifier", "agent-verifier", "session-verifier"),
        statements=STATEMENTS,
        ledger_ref="seq:1",
    )
    parts["manifest"] = {**manifest, "status": "promoted", "attestation": digest_of(attestation)}
    parts["attestation"] = attestation
    refused("kit_not_qualified", build_replay_kit, tmp_path / "built", **parts)
    refused("kit_not_qualified", verify_replay_kit, write_kit(tmp_path / "attested", parts))
