"""Raw text tables and contract 2: the reader hands over text, and Bettong reads it with the contract's tables."""

import json
from collections.abc import Callable
from copy import deepcopy
from pathlib import Path
from typing import Any

import pytest
from lab import Killed, kill_at, missing_pairs, refused, registry, second_reader, sourced, stored_rows

from bettong import pipeline
from bettong.canonical import canonical_json_bytes, seal_record, sha256_hex
from bettong.contracts import validate_contract
from bettong.errors import BettongError
from bettong.evidence import build_evidence, replay_evidence
from bettong.ledger import Actor
from bettong.pipeline import Adapters, Run
from bettong.regression import NegativeControl, run_negative_controls
from bettong.rules import compile_rules
from bettong.solver import Verdict
from bettong.testing import SyntheticCase, exploratory_contract, run_synthetic

Row = dict[str, Any]
# Every unit name, ref and free text of the data holds one of these, so a leak is visible.
MARKS = ("MARK", "918273645")
U, V = "MARKunit-u", "MARKunit-v"


def number(name: str, *missing: str, unit: str = "ppb", **limits: Any) -> Row:
    return {
        "id": name,
        "kind": "number",
        "meaning": name,
        "unit": unit,
        "missing": [*missing],
        "whole": False,
        **limits,
    }


def text(name: str, *missing: str) -> Row:
    return {"id": name, "kind": "text", "meaning": name, "missing": [*missing]}


def table(name: str, *fields: Row, key: tuple[str, ...] = ()) -> Row:
    role = {"role": "record", "row_unit": "hours"} if key else {"role": "reported"}
    return {"id": name, **role, "description": name, "key": [*key], "fields": [*fields]}


def lab_claim(name: str, *fields: str) -> Row:
    return {
        "id": name,
        "description": name,
        "population_id": "widgets",
        "check": "lab",
        "fields": [*fields],
    }


DAYS = table("days", number("mean", "", "-999"), text("note", ""))
HOURS = table("hours", text("hour", ""), number("ozone", "-999"), text("flag", ""), key=("hour",))
TOPS = table("tops", number("peak", ""))  # serves the claim "peak" only; -999 is a number here
TABLES = [DAYS, HOURS, TOPS]
CLAIMS = [lab_claim("mean", "days.mean", "hours.ozone"), lab_claim("peak", "tops.peak", "hours.ozone")]
LINEAR = {
    "id": "line",
    "description": "line",
    "population_id": "widgets",
    "check": "linear",
    "expect": {"hours": {"unstated": "synthetic"}},
    "readings": [
        {
            "id": "all",
            "description": "all",
            "uses": {
                "days.mean": {"radius": {"constant": "0"}},
                "hours.ozone": {"radius": {"constant": "0"}},
            },
            "unknowns": {},
            "equations": [{"left": [{"field": "days.mean"}], "is": "=", "right": [{"mean": "hours.ozone"}]}],
        }
    ],
}


def contract(tables: list[Row] = TABLES, claims: list[Row] = CLAIMS, **changes: Any) -> Row:
    base = exploratory_contract()
    base.pop("tolerances", None)
    base.pop("rules", None)
    columns = ["claim_id", "unit_ref", "verdict"]
    published = {item["id"] for item in tables if item["role"] == "reported"}
    columns += sorted(
        {f"reported.{n}" for c in claims for n in c.get("fields", []) if n.split(".")[0] in published}
    )
    base |= {
        "schema": "bettong.contract/4",
        "tables": tables,
        "claims": claims,
        "regression": {
            "golden_ref": "golden.json",
            "golden_sha256": "0" * 64,
            "expected": {c["id"]: {"MARKunit-u": "SAT"} for c in claims},
        },
        "publication": {"csv_columns": columns, "allow_preliminary": True},
    }
    made = deepcopy(base | changes)
    for claim in made["claims"]:
        if claim.get("check") == "lab":
            claim.setdefault("checker_files", exploratory_contract()["claims"][0]["checker_files"])
    return made


def row(unit: str, name: str, ref: str, **values: Any) -> Row:
    return {"unit_ref": unit, "table": name, "ref": ref, "values": values}


def day(unit: str = U, mean: str = "2", *, ref: str = "MARKref-day", note: str = "MARKnote") -> Row:
    return row(unit, "days", ref, mean=mean, note=note)


def hour(unit: str = U, at: str = "0", ozone: str = "2", *, ref: str = "", flag: str = "MARKflag") -> Row:
    return row(unit, "hours", ref or f"MARKref-h{at}", hour=at, ozone=ozone, flag=flag)


def top(unit: str = U, peak: str = "3") -> Row:
    return row(unit, "tops", "MARKref-top", peak=peak)


def pairs(*units: str, claims: tuple[str, ...] = ("mean", "peak")) -> list[tuple[str, str]]:
    return [(claim, unit) for claim in claims for unit in units]


class Reader:
    """A source file is a JSON list of rows as the reader yields them. turn changes what is yielded."""

    def __init__(self, expected: list[tuple[str, str]], turn: Callable[[list[Row]], Any]) -> None:
        self.expected, self.turn = expected, turn

    def expected_units(self, contract: Row) -> list[tuple[str, str]]:
        return [*self.expected]

    def decode(self, raw_path: Path, contract: Row) -> Any:
        return self.turn(json.loads(raw_path.read_text(encoding="utf-8")))


def answer(claim_id: str, unit_ref: str, verdict: str) -> Row:
    """A well-formed ClaimResult. The replay adapter of Study agrees with its payload."""
    return {
        "unit_ref": unit_ref,
        "claim_id": claim_id,
        "verdict": verdict,
        "recomputed": {"seen": "1"},
        "subclaims": [],
        "assumptions": [],
        "derivation": {"kind": "exact", "payload": verdict},
        "population": {"expected": 1, "observed": 1},
    }


class Checker:
    """Says verdict(claim_id, unit_ref, rows), after keeping a copy of what it was given."""

    def __init__(self, verdict: str | Callable[..., str] = "SAT", **extra: Any) -> None:
        self.verdict, self.extra, self.calls = verdict, extra, []

    def check(self, claim_id: str, unit_ref: str, rows: Row, contract: Row) -> Row:
        self.calls.append((claim_id, unit_ref, deepcopy(rows)))
        verdict = self.verdict if isinstance(self.verdict, str) else self.verdict(claim_id, unit_ref, rows)
        return {**answer(claim_id, unit_ref, verdict), **self.extra}

    def saw(self, claim_id: str, unit_ref: str) -> Row:
        (found,) = [rows for claim, unit, rows in self.calls if (claim, unit) == (claim_id, unit_ref)]
        return found


PHASES = list(pipeline.PHASES)[1:]


class Study:
    """One exploratory investigation in a folder. files are source files, each a list of rows."""

    def __init__(
        self,
        root: Path,
        *files: list[Row],
        expected: list[tuple[str, str]] | None = None,
        turn: Callable[[list[Row]], Any] = lambda rows: rows,
        checker: Any = None,
        controls: tuple[NegativeControl, ...] = (),
        workers: int | None = None,
        **changes: Any,
    ) -> None:
        root.mkdir(exist_ok=True)
        self.workers = workers
        self.root, self.checker, self.controls = root, checker or Checker(), controls
        self.contract = sourced(root, contract(**changes))
        if expected is None:
            units = sorted({item["unit_ref"] for rows in files for item in rows})
            expected = pairs(*units, claims=tuple(c["id"] for c in self.contract["claims"]))
        self.reader = Reader(expected, turn)
        self.contract_path = root / "contract.json"
        self.contract_path.write_text(json.dumps(self.contract), encoding="utf-8")
        (root / "registry.json").write_text(json.dumps(registry()), encoding="utf-8")
        self.requests = []
        for at, rows in enumerate(files):
            path = root / f"source-{at}.json"
            path.write_text(json.dumps(rows), encoding="utf-8")
            self.requests.append({"source_id": "archive", "path": str(path)})
        self.ledger = root / "ledger.jsonl"
        self.run: Run

    def go(self, last: str = "check_population", **options: Any) -> "Study":
        adapters = Adapters(
            reader=self.reader,
            checker=self.checker,
            controls=self.controls,
            replay=lambda record: Verdict(record["derivation"]["payload"]),
        )
        actor = Actor("operator", "agent-operator", "session-1")
        with Run.open(
            self.contract_path,
            data_root=self.root / "data",
            ledger_path=self.ledger,
            actor=actor,
            adapters=adapters,
            git_revision="synthetic",
            workers=self.workers,
        ) as run:
            self.run = run
            arguments = {
                "register_sources": {"registry_path": self.root / "registry.json"},
                "acquire_sources": {"requests": self.requests},
                "build_audit_report": {"window": "synthetic window"},
                "qualify_investigation": options,
            }
            for name in PHASES[: PHASES.index(last) + 1]:
                if run.contract["mode"] == "exploratory" and name in (
                    "qualify_investigation",
                    "review_contradictions",
                ):
                    continue
                getattr(pipeline, name)(run, **arguments.get(name, {}))
        return self

    def asset(self, name: str) -> Any:
        return self.run.store.get_asset(self.run.state.digests[name])

    def records(self) -> dict[tuple[str, str], Row]:
        return {
            (record["subject"]["grain"]["claim_id"], record["subject"]["ref"]): record
            for pack in self.asset("evidence")["packs"]
            for record in self.run.store.get_pack(pack["sha256"])
        }


def data_reasons(record: Row) -> list[str]:
    return [item["id"] for item in record["subclaims"] if item["id"].startswith("data:")]


def assert_clean(*texts: str) -> None:
    for found in texts:
        assert not [mark for mark in MARKS if mark in found], found


def refusal(study: Study, code: str, last: str = "check_population", **options: Any) -> BettongError:
    """The run fails with code, and neither the error nor the ledger holds any of the data."""
    error = refused(code, study.go, last, **options)
    assert_clean(
        str(error), json.dumps(error.to_dict()), *getattr(error, "__notes__", []), study.ledger.read_text()
    )
    assert error.__cause__ is None and error.__context__ is None
    assert f'"{code}"' in study.ledger.read_text()
    return error


# Contract.


def edited(change: Callable[[Row], Any], **changes: Any) -> Row:
    made = contract(**changes)
    change(made)
    return made


def test_contract_2_with_lab_and_linear_claims_is_valid() -> None:
    validate_contract(contract())
    validate_contract(contract(tables=[DAYS, HOURS], claims=[LINEAR]))
    validate_contract(contract(tables=TABLES, claims=[LINEAR, CLAIMS[1]]))


EITHER = ("schema_invalid", "rules_invalid")  # the text does not say which of the two refuses these
REFUSED = {
    "contract 1": (lambda c: c.update(schema="bettong.contract/1"), ("schema_invalid",)),
    "tolerances kept": (lambda c: c.update(tolerances=[]), ("schema_invalid",)),
    "rules kept": (lambda c: c.update(rules=[]), ("schema_invalid",)),
    "no tables": (lambda c: c.pop("tables"), ("schema_invalid",)),
    "number without unit": (lambda c: c["tables"][0]["fields"][0].pop("unit"), ("schema_invalid",)),
    "lab claim without fields": (lambda c: c["claims"][0].pop("fields"), EITHER),
    "no fields": (lambda c: c["claims"][0].update(fields=[]), EITHER),
    "a field twice": (lambda c: c["claims"][0]["fields"].append("days.mean"), EITHER),
    "unknown field": (lambda c: c["claims"][0]["fields"].append("days.other"), ("rules_invalid",)),
    "unknown table": (lambda c: c["claims"][0]["fields"].append("other.mean"), ("rules_invalid",)),
    "no table named": (lambda c: c["claims"][0]["fields"].append("mean"), EITHER),
    "record numbers only": (lambda c: c["claims"][0].update(fields=["hours.ozone"]), ("rules_invalid",)),
    "reported text only": (
        lambda c: c["claims"][0].update(fields=["days.note", "hours.ozone"]),
        ("rules_invalid",),
    ),
    "unused table": (lambda c: c["tables"].append(table("spare", number("x", ""))), ("rules_invalid",)),
    "a table twice": (lambda c: c["tables"].append(deepcopy(TOPS)), ("rules_invalid",)),
    "record without key": (lambda c: c["tables"][1].update(key=["nothing"]), ("rules_invalid",)),
}


@pytest.mark.parametrize("name", REFUSED)
def test_contract_refusals(name: str) -> None:
    change, codes = REFUSED[name]
    with pytest.raises(BettongError) as caught:
        validate_contract(edited(change))
    assert caught.value.code in codes, caught.value


def test_linear_claim_that_also_gives_fields_is_refused() -> None:
    both = {**LINEAR, "fields": ["days.mean", "hours.ozone"]}
    with pytest.raises(BettongError) as caught:
        validate_contract(contract(tables=[DAYS, HOURS], claims=[both]))
    assert caught.value.code in EITHER


def test_rules_tell_the_tables_of_a_claim_of_both_kinds() -> None:
    rules = compile_rules(deepcopy(TABLES), deepcopy([LINEAR, CLAIMS[1]]))
    assert rules.claim_tables("line") == ("days", "hours")
    assert rules.claim_tables("peak") == ("hours", "tops")
    with pytest.raises(BettongError) as caught:
        rules.claim_tables("other")
    assert caught.value.code == "claim_unknown"


def test_linear_claim_freezes_and_check_population_decides_it_without_lab_code(tmp_path: Path) -> None:
    study = Study(
        tmp_path,
        [day(), hour()],
        tables=[DAYS, HOURS],
        claims=[LINEAR],
        second_reader=second_reader(tmp_path, pairs=pairs(U, claims=(LINEAR["id"],))),
    )
    actor = Actor("operator", "agent-operator", "session-freeze")
    pipeline.freeze_contract(study.contract_path, ledger=pipeline.Ledger(study.ledger), actor=actor)
    study.go()
    (record,) = study.records().values()
    assert (record["derivation"]["kind"], record["verdict"]) == ("declared", "SAT")
    assert not study.checker.calls


def linear(root: Path, *files: list[Row], **changes: Any) -> Study:
    """A Study of the claim LINEAR alone."""
    return Study(root, *(files or ([day(), hour()],)), tables=[DAYS, HOURS], claims=[LINEAR], **changes)


def resealed(record: Row, change: Callable[[Row], Any]) -> Row:
    record = deepcopy(record)
    del record["digest"]
    change(record)
    return seal_record(record)


def payload(record: Row, decision: Row) -> None:
    text = canonical_json_bytes(decision).decode()
    record["derivation"] |= {"payload": text, "payload_ref": sha256_hex(text.encode())}


FORGED: dict[str, tuple[str, Callable[[Row], Any]]] = {
    "verdict": ("verdict_mismatch", lambda r: r.update(verdict="UNSAT")),
    "reported value": ("verdict_mismatch", lambda r: r["reported"].update({"days.mean": "3"})),
    "a row": ("verdict_mismatch", lambda r: r["rows"]["hours"][0]["values"].update(ozone="7")),
    "decision": (
        "verdict_mismatch",
        lambda r: payload(r, {**json.loads(r["derivation"]["payload"]), "review": ["all"]}),
    ),
    "a subclaim": (
        "verdict_mismatch",
        lambda r: r.update(subclaims=[{"id": "x", "verdict": "SAT", "detail": ""}]),
    ),
    "a table left out": ("rows_invalid", lambda r: r["rows"].pop("hours")),
    "another source": ("evidence_inconsistent", lambda r: r["source"].update(ref="other")),
    "another kind": ("evidence_inconsistent", lambda r: r["derivation"].update(kind="exact")),
    "another version": ("contract_mismatch", lambda r: r["contract"].update(version=2)),
}


@pytest.mark.parametrize(("code", "change"), FORGED.values(), ids=FORGED)
def test_a_declared_record_must_follow_from_its_rows(
    tmp_path: Path, code: str, change: Callable[[Row], Any]
) -> None:
    study = linear(tmp_path).go()
    (record,) = study.records().values()
    assert replay_evidence(record, contract=study.contract).status == "verified"
    assert replay_evidence(record).status == "inconclusive"  # without the contract nothing is judged
    refused(code, replay_evidence, resealed(record, change), contract=study.contract)


def test_a_lab_result_is_never_declared(tmp_path: Path) -> None:
    study = linear(tmp_path).go()
    (record,) = study.records().values()
    arguments: Row = {
        "reported": record["reported"],
        "source": record["source"],
        "subject": record["subject"],
    }
    refused(
        "claim_invalid",
        build_evidence,
        contract=study.contract,
        claim=answer("line", U, "SAT"),
        **arguments,
    )


def test_a_lab_claim_without_a_checker_is_refused(tmp_path: Path) -> None:
    study = Study(tmp_path, [day(), hour(), top()])
    study.checker = None
    refusal(study, "checker_missing")
    refused("checker_missing", run_synthetic, None)
    control = NegativeControl("c", "mean", U, {}, Verdict.UNSAT)
    refused("checker_missing", run_negative_controls, None, [control], study.contract)


def test_linear_records_are_the_same_for_any_number_of_workers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(pipeline, "PACK_UNITS", 1)  # a job for each unit, enough to start workers
    rows = [
        item
        for n in range(8)
        for item in (day(f"{U}{n}", "2" if n % 3 else "5"), hour(f"{U}{n}", ref=f"r{n}"))
    ]
    found = []
    for workers in (1, 2, 8):
        study = linear(tmp_path / str(workers), rows, workers=workers).go()
        found.append(
            ([pack["sha256"] for pack in study.asset("evidence")["packs"]], study.run.usage.solver_calls)
        )
    assert found[0] == found[1] == found[2]
    assert len(found[0][0]) == 8


def test_a_unit_that_timed_out_is_decided_again_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    decided: list[str] = []
    decide_record, solver_work = pipeline.decide_record, pipeline.solver_work

    def counted(under: Any, claim_id: str, unit_ref: str, *args: Any, **options: Any) -> Any:
        decided.append(unit_ref)
        return decide_record(under, claim_id, unit_ref, *args, **options)

    plain = linear(tmp_path / "plain").go()
    monkeypatch.setattr(pipeline, "decide_record", counted)
    monkeypatch.setattr(pipeline, "solver_work", lambda decision: (solver_work(decision)[0], True))
    slow = linear(tmp_path / "slow").go()
    assert decided == [U, U]
    assert slow.asset("evidence")["packs"] == plain.asset("evidence")["packs"]
    assert slow.run.usage.solver_calls == 2 * plain.run.usage.solver_calls


def test_the_solver_budget_is_reserved_before_a_job(tmp_path: Path) -> None:
    budgets = exploratory_contract()["budgets"]
    refusal(linear(tmp_path / "over", budgets={**budgets, "max_solver_calls": 1}), "budget_exceeded")
    study = linear(tmp_path / "enough", budgets={**budgets, "max_solver_calls": 2}).go()
    assert study.run.usage.solver_calls == 1  # settled: one problem went to the solver


def test_a_killed_process_leaves_the_reservation_charged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    study = linear(tmp_path)
    with monkeypatch.context() as patch, pytest.raises(Killed):
        kill_at(patch, pipeline, "decide_record")  # nothing is written after it
        study.go()
    saved = json.loads(study.run.state_path.read_text())
    assert saved["counters"]["solver_calls"] == 2  # two for the one reading and unit


def test_a_linear_claim_without_a_published_row_has_no_record(tmp_path: Path) -> None:
    study = Study(tmp_path, [hour()], tables=[DAYS, HOURS], claims=[LINEAR])
    study.go()
    assert study.records() == {}


# Reader rows.


def with_row(change: Callable[[Row], Any]) -> list[Row]:
    bad = hour(at="1")
    change(bad)
    return [day(), hour(), bad]


BAD_ROWS: dict[str, Callable[[Row], Any]] = {
    "no ref": lambda r: r.pop("ref"),
    "no table": lambda r: r.pop("table"),
    "names its source": lambda r: r.update(source_sha256="a" * 64),
    "old kind": lambda r: r.update(kind="record"),
    "unknown table": lambda r: r.update(table="MARKtable"),
    "table is no text": lambda r: r.update(table=["MARKtable"]),
    "values no object": lambda r: r.update(values=[["MARKcell"]]),
    "field left out": lambda r: r["values"].pop("flag"),
    "field added": lambda r: r["values"].update(MARKfield="MARKcell"),
    "field renamed": lambda r: r["values"].update(MARKfield=r["values"].pop("flag")),
    "null cell": lambda r: r["values"].update(ozone=None),
    "number cell": lambda r: r["values"].update(ozone=918273645),
    "read cell": lambda r: r["values"].update(
        ozone={"raw": "918273645", "value": "918273645", "status": "ok", "reason": ""}
    ),
    "list cell": lambda r: r["values"].update(flag=["MARKcell"]),
    "empty unit": lambda r: r.update(unit_ref=""),
    "number unit": lambda r: r.update(unit_ref=918273645),
    "empty ref": lambda r: r.update(ref=""),
    "number ref": lambda r: r.update(ref=918273645),
    "null ref": lambda r: r.update(ref=None),
}


@pytest.mark.parametrize("name", BAD_ROWS)
def test_reader_row_of_the_wrong_shape_is_refused(tmp_path: Path, name: str) -> None:
    study = Study(tmp_path, with_row(BAD_ROWS[name]), expected=pairs(U, claims=("mean",)))
    error = refusal(study, "observation_invalid")
    assert "2" in error.message  # the position of the bad row, counted from 0
    assert not study.checker.calls


def test_reader_row_that_is_no_object_is_refused(tmp_path: Path) -> None:
    study = Study(
        tmp_path, [day(), hour()], expected=pairs(U), turn=lambda rows: [*rows, ["MARKcell", "918273645"]]
    )
    refusal(study, "observation_invalid")


@pytest.mark.parametrize("who", ["reader", "checker"])
def test_lab_exception_text_reaches_neither_error_nor_ledger(tmp_path: Path, who: str) -> None:
    def fail(*args: Any) -> str:
        raise ValueError("MARKcell")

    options: Row = {"turn": fail} if who == "reader" else {"checker": Checker(fail)}
    refusal(Study(tmp_path, [day(), hour()], **options), "adapter_failed")


# Population.


@pytest.mark.parametrize(
    "again",
    [hour(), hour(ozone="918273645"), day(), day(mean="918273645")],
    ids=["record", "record with other text", "reported", "reported with other text"],
)
def test_the_same_row_twice_is_a_reader_fault(tmp_path: Path, again: Row) -> None:
    refusal(Study(tmp_path, [day(), hour(), again], expected=pairs(U, claims=("mean",))), "duplicate_record")


def test_a_ref_may_recur_in_another_table_unit_or_file(tmp_path: Path) -> None:
    same = "MARKref-same"
    rows = [day(ref=same), hour(ref=same), day(V, ref=same), hour(V, ref=same)]
    study = Study(tmp_path, rows, [hour(at="1", ref=same)]).go()
    assert study.records()["mean", U]["verdict"] == study.records()["mean", V]["verdict"] == "SAT"
    assert len(study.checker.saw("mean", U)["hours"]) == 2


@pytest.mark.parametrize(
    "stray", [top(), top(V), hour(V), day(V)], ids=["other claim", "unit", "unit 2", "unit 3"]
)
def test_a_row_that_serves_no_expected_claim_of_its_unit(tmp_path: Path, stray: Row) -> None:
    refusal(Study(tmp_path, [day(), hour(), stray], expected=pairs(U, claims=("mean",))), "out_of_frame")


def test_a_pair_listed_twice(tmp_path: Path) -> None:
    study = Study(tmp_path, [day(), hour()], expected=pairs(U, U, claims=("mean",)))
    refusal(study, "duplicate_unit")


def test_a_pair_without_a_row_of_its_reported_tables_is_missing(tmp_path: Path) -> None:
    """V has records and another claim's published row, but no row of days."""
    study = Study(tmp_path, [day(), hour(), top(), hour(V), top(V)], expected=pairs(U, V, "MARKunit-none"))
    study.go()
    assert sorted(study.records()) == [("mean", U), ("peak", U), ("peak", V)]
    missing = [["mean", "MARKunit-none"], ["mean", V], ["peak", "MARKunit-none"]]
    assert missing_pairs(study.run) == missing
    assert_clean(study.ledger.read_text())


# What text becomes.

# raw text of days.mean, which declares "" and "-999" missing -> (status, value)
TEXTS: dict[str, tuple[str, str | None]] = {
    "2": ("ok", "2"),
    "2.50": ("ok", "5/2"),
    ".5": ("ok", "1/2"),
    "5.": ("ok", "5"),
    "+4": ("ok", "4"),
    "-3": ("ok", "-3"),
    "007": ("ok", "7"),
    "1e3": ("ok", "1000"),
    "25E-1": ("ok", "5/2"),
    "10/4": ("ok", "5/2"),
    "0.0": ("ok", "0"),
    "-999.0": ("ok", "-999"),  # a missing code is an exact text
    # 640 digits are the most there may be: every setting of the interpreter reads them.
    "9" * 640: ("ok", "9" * 640),
    "1e639": ("ok", "1" + "0" * 639),
    "1e640": ("invalid", None),
    "1e-639": ("ok", "1/1" + "0" * 639),
    "1e-640": ("invalid", None),
    "1e-999": ("invalid", None),
    "-1e999": ("invalid", None),
    "": ("missing", None),
    "-999": ("missing", None),
    " -999": ("invalid", None),
    "<5": ("invalid", None),
    "1,234": ("invalid", None),
    " 5": ("invalid", None),
    "5 ": ("invalid", None),
    "5\n": ("invalid", None),
    "5 ppb": ("invalid", None),
    "NaN": ("invalid", None),
    "inf": ("invalid", None),
    "-Infinity": ("invalid", None),
    "\u0661\u0662": ("invalid", None),  # Arabic-Indic digits
    "\uff15": ("invalid", None),  # a full-width digit
    "\u22125": ("invalid", None),  # a minus sign that is not the ASCII one
    "1_000": ("invalid", None),
    "0x10": ("invalid", None),
    "1/0": ("invalid", None),
    "1/-2": ("invalid", None),
    "1e1000": ("invalid", None),
    "9" * 641: ("invalid", None),
    " ": ("invalid", None),
    ".": ("invalid", None),
}


def test_published_text_from_reader_to_sealed_evidence(tmp_path: Path) -> None:
    units = {f"MARKunit-{at:02}": raw for at, raw in enumerate(TEXTS)}
    rows = [item for unit, raw in units.items() for item in (day(unit, raw), hour(unit))]
    study = Study(tmp_path, rows, expected=pairs(*units, claims=("mean",))).go()
    records = study.records()
    read, sealed = {}, {}
    for unit, raw in units.items():
        ((entry),) = study.checker.saw("mean", unit)["days"]
        read[raw] = entry["values"]["mean"]
        record = records["mean", unit]
        sealed[raw] = (record["reported"], record["verdict"])
    assert {raw: (e["status"], e["value"]) for raw, e in read.items()} == TEXTS
    assert {raw: e["raw"] for raw, e in read.items()} == {raw: raw for raw in TEXTS}
    assert sealed == {
        raw: ({"days.mean": value}, "UNAVAILABLE" if value is None else "SAT")
        for raw, (_, value) in TEXTS.items()
    }
    assert {record["schema"] for record in records.values()} == {"bettong.evidence/6"}
    assert_clean(study.ledger.read_text())


@pytest.mark.parametrize("raw", ["-999", "<5", "1,234", " 5", "5 ppb", "NaN", "\u0665"])
def test_a_record_field_needs_a_number_in_some_row(tmp_path: Path, raw: str) -> None:
    rows = [day(), hour(ozone=raw), day(V), hour(V, ozone=raw), hour(V, at="1"), day("MARKunit-none")]
    records = Study(tmp_path, rows, expected=pairs(U, V, "MARKunit-none", claims=("mean",))).go().records()
    assert records["mean", "MARKunit-none"]["verdict"] == "UNAVAILABLE"
    assert records["mean", U]["verdict"] == "UNAVAILABLE"
    assert records["mean", V]["verdict"] == "SAT"


def test_each_number_field_applies_its_own_missing_codes(tmp_path: Path) -> None:
    study = Study(tmp_path, [day(mean="-999"), top(peak="-999"), hour(ozone="3")]).go()
    records = study.records()
    assert records["mean", U]["reported"] == {"days.mean": None}
    assert records["peak", U]["reported"] == {"tops.peak": "-999"}
    assert records["peak", U]["verdict"] == "SAT"


def test_published_text_field_is_the_text_itself_or_null(tmp_path: Path) -> None:
    claims = [lab_claim("mean", "days.mean", "days.note", "hours.ozone")]
    rows = [day(note=" MARK x "), hour(), day(V, note=""), hour(V)]
    records = Study(tmp_path, rows, tables=[DAYS, HOURS], claims=claims).go().records()
    assert records["mean", U]["reported"] == {"days.mean": "2", "days.note": " MARK x "}
    assert records["mean", V]["reported"] == {"days.mean": "2", "days.note": None}


def test_checker_gets_listed_fields_and_keys_of_its_tables_in_key_order(tmp_path: Path) -> None:
    rows = [hour(at="2"), top(), hour(at="0"), day(), hour(at="1")]
    study = Study(tmp_path, rows).go()
    for claim, mine, field in (("mean", "days", "mean"), ("peak", "tops", "peak")):
        seen = study.checker.saw(claim, U)
        assert set(seen) == {mine, "hours"}
        assert [set(item) for item in seen[mine] + seen["hours"]] == [{"ref", "values"}] * 4
        assert [set(item["values"]) for item in seen[mine]] == [{field}]
        assert [set(item["values"]) for item in seen["hours"]] == [{"hour", "ozone"}] * 3
        assert [item["ref"] for item in seen["hours"]] == ["MARKref-h0", "MARKref-h1", "MARKref-h2"]


def test_observations_hold_the_text_and_its_source_in_a_fixed_order(tmp_path: Path) -> None:
    rows = [hour(at="1", ozone="<5"), day(mean=" 5"), hour()]
    study = Study(tmp_path, rows, expected=pairs(U, claims=("mean",))).go()
    sha256 = sha256_hex((tmp_path / "source-0.json").read_bytes())
    in_order = [rows[1], rows[2], rows[0]]  # by table, then by key
    assert stored_rows(study.run) == [{**item, "source_sha256": sha256} for item in in_order]


# What the checker cannot do.


def test_checker_that_changes_its_rows_changes_nothing(tmp_path: Path) -> None:
    class Vandal(Checker):
        def check(self, claim_id: str, unit_ref: str, rows: Row, contract: Row) -> Row:
            result = super().check(claim_id, unit_ref, rows, contract)
            for items in rows.values():
                for item in items:
                    for entry in item["values"].values():
                        entry.update(raw="999", value="999", status="ok")
                    item["ref"] = "changed"
                items.append(deepcopy(items[0]))
                items.reverse()
            contract["claims"].clear()
            contract["tables"].clear()
            return result

    checker = Vandal()
    rows = [day(), top(), hour(ozone="4"), hour(at="1"), day(V, ""), top(V), hour(V)]
    study = Study(tmp_path, rows, checker=checker).go()
    records = study.records()
    assert records["mean", U]["reported"] == {"days.mean": "2"}
    assert records["peak", U]["reported"] == {"tops.peak": "3"}
    assert records["mean", U]["source"]["ref"] == "MARKref-day"
    assert records["peak", U]["source"]["ref"] == "MARKref-top"
    assert records["mean", V]["reported"] == {"days.mean": None}
    assert records["mean", V]["verdict"] == "UNAVAILABLE"
    # The second claim of a unit reads the same records, untouched by what the first did to them.
    assert checker.saw("mean", U)["hours"] == checker.saw("peak", U)["hours"]
    assert [item["ref"] for item in checker.saw("peak", U)["hours"]] == ["MARKref-h0", "MARKref-h1"]


@pytest.mark.parametrize(
    "extra",
    [{"reported": {"days.mean": "918273645"}}, {"reported": {}}, {"tolerances_applied": []}],
    ids=["reported", "empty reported", "tolerances"],
)
def test_checker_cannot_state_a_published_value(tmp_path: Path, extra: Row) -> None:
    study = Study(tmp_path, [day(), hour()], expected=pairs(U, claims=("mean",)), checker=Checker(**extra))
    refusal(study, "claim_invalid")


def test_recomputed_value_of_a_field_null_in_every_record_is_refused(tmp_path: Path) -> None:
    checker = Checker(recomputed={"ozone": "918273645"})
    study = Study(tmp_path, [day(), hour(ozone="-999")], expected=pairs(U, claims=("mean",)), checker=checker)
    refusal(study, "claim_invalid")


@pytest.mark.parametrize(
    "extra",
    [
        {"recomputed": {"seen": " "}},
        {"subclaims": [{"id": "data:repeated_key", "verdict": "UNKNOWN", "detail": ""}]},
        {"unit_ref": V},
        {"claim_id": "peak"},
    ],
    ids=["blank value", "a data reason of its own", "another unit", "another claim"],
)
def test_checker_result_refusals(tmp_path: Path, extra: Row) -> None:
    study = Study(tmp_path, [day(), hour()], expected=pairs(U, claims=("mean",)), checker=Checker(**extra))
    refusal(study, "claim_invalid")


@pytest.mark.parametrize("verdict", ["SAT", "UNSAT"])
def test_a_decision_without_a_recomputed_value_is_unavailable(tmp_path: Path, verdict: str) -> None:
    checker = Checker(verdict, recomputed={"seen": None})
    study = Study(tmp_path, [day(), hour()], expected=pairs(U, claims=("mean",)), checker=checker).go()
    assert study.records()["mean", U]["verdict"] == "UNAVAILABLE"


@pytest.mark.parametrize("blank", ["mean", "peak"])
def test_another_claims_published_field_never_helps(tmp_path: Path, blank: str) -> None:
    rows = [day(mean="" if blank == "mean" else "2"), top(peak="" if blank == "peak" else "3"), hour()]
    records = Study(tmp_path, rows).go().records()
    other = "peak" if blank == "mean" else "mean"
    assert records[blank, U]["verdict"] == "UNAVAILABLE"
    assert list(records[blank, U]["reported"].values()) == [None]
    assert records[other, U]["verdict"] == "SAT"


def test_every_listed_field_is_needed(tmp_path: Path) -> None:
    hours = table("hours", text("hour", ""), number("ozone", "-999"), number("temp", ""), key=("hour",))
    days = table("days", number("mean", ""), number("low", ""))
    claims = [
        lab_claim("mean", "days.mean", "days.low", "hours.ozone", "hours.temp"),
        lab_claim("low", "days.low", "hours.ozone"),
    ]

    def item(unit: str, low: str, temp: str) -> list[Row]:
        reading = row(unit, "hours", "MARKref-h", hour="0", ozone="2", temp=temp)
        return [row(unit, "days", "MARKref-d", mean="2", low=low), reading]

    rows = [*item(U, "1", "7"), *item(V, "", "7"), *item("MARKunit-w", "1", "")]
    records = Study(tmp_path, rows, tables=[days, hours], claims=claims).go().records()
    assert records["mean", U]["verdict"] == "SAT"
    assert records["mean", V]["verdict"] == "UNAVAILABLE"
    assert records["mean", V]["reported"] == {"days.mean": "2", "days.low": None}
    assert records["mean", "MARKunit-w"]["verdict"] == "UNAVAILABLE"  # temp is ok in no row
    assert records["low", "MARKunit-w"]["verdict"] == "SAT"  # which does not concern this claim


BROKEN = {
    "repeated_key": [hour(), hour(ref="MARKref-other", ozone="4")],
    "missing_key": [hour(), hour(at="", ref="MARKref-other")],
}
VERDICTS = ["SAT", "UNSAT", "UNKNOWN", "TIMEOUT", "UNAVAILABLE", "ERROR"]


@pytest.mark.parametrize("verdict", VERDICTS)
@pytest.mark.parametrize("reason", [*BROKEN, "repeated_row"])
def test_broken_keys_and_rows_decide_nothing(tmp_path: Path, reason: str, verdict: str) -> None:
    records = BROKEN.get(reason, [hour()])
    again = [day(ref="MARKref-again")] if reason == "repeated_row" else []
    study = Study(
        tmp_path,
        [day(), *records, *again, day(V), hour(V)],
        expected=pairs(U, V, claims=("mean",)),
        checker=Checker(verdict),
    ).go()
    found = study.records()
    assert found["mean", U]["verdict"] == ("ERROR" if verdict == "ERROR" else "UNKNOWN")
    if verdict != "ERROR":
        assert data_reasons(found["mean", U]) == [f"data:{reason}"]
    assert data_reasons(found["mean", V]) == []  # keys are those of one unit
    assert_clean(study.ledger.read_text())


def test_number_keys_repeat_by_value_and_an_unavailable_field_comes_first(tmp_path: Path) -> None:
    hours = table("hours", number("hour", "", unit="hours"), number("ozone", "-999"), key=("hour",))
    twice = [("1", "MARKref-a"), ("1.0", "MARKref-b")]

    def rows(unit: str, mean: str) -> list[Row]:
        readings = [row(unit, "hours", ref, hour=at, ozone="2") for at, ref in twice]
        return [day(unit, mean), *readings]

    study = Study(
        tmp_path,
        rows(U, "2") + rows(V, ""),
        tables=[DAYS, hours],
        claims=[CLAIMS[0]],
        checker=Checker("UNSAT"),
    ).go()
    records = study.records()
    assert (records["mean", U]["verdict"], data_reasons(records["mean", U])) == (
        "UNKNOWN",
        ["data:repeated_key"],
    )
    assert records["mean", V]["verdict"] == "UNAVAILABLE"


def test_a_number_key_that_is_no_number_decides_nothing(tmp_path: Path) -> None:
    hours = table("hours", number("hour", "", unit="hours"), number("ozone", "-999"), key=("hour",))
    rows = [day(), row(U, "hours", "MARKref-h", hour="<5", ozone="2")]
    records = Study(tmp_path, rows, tables=[DAYS, hours], claims=[CLAIMS[0]]).go().records()
    assert records["mean", U]["verdict"] == "UNKNOWN"
    assert data_reasons(records["mean", U]) == ["data:not_a_number"]


@pytest.mark.parametrize("files", [1, 2], ids=["one file", "two files"])
@pytest.mark.parametrize("second", ["2", "5"], ids=["same text", "other text"])
def test_a_published_row_that_stands_twice(tmp_path: Path, files: int, second: str) -> None:
    again = day(mean=second, ref="MARKref-again")
    rows = [day(), top(), hour()]
    sources = [rows + [again]] if files == 1 else [rows, [again]]
    records = Study(tmp_path, *sources).go().records()
    assert (records["mean", U]["verdict"], data_reasons(records["mean", U])) == (
        "UNKNOWN",
        ["data:repeated_row"],
    )
    assert records["mean", U]["reported"] == {"days.mean": None}
    assert records["peak", U]["verdict"] == "SAT"  # the other claim does not use the table


def test_a_reported_table_without_a_row_is_unknown(tmp_path: Path) -> None:
    remarks = table("remarks", text("word", ""))
    claims = [lab_claim("mean", "days.mean", "remarks.word", "hours.ozone")]
    rows = [day(), hour(), row(V, "remarks", "MARKref-r", word="MARKword"), day(V), hour(V)]
    records = Study(tmp_path, rows, tables=[DAYS, HOURS, remarks], claims=claims).go().records()
    assert (records["mean", U]["verdict"], data_reasons(records["mean", U])) == ("UNKNOWN", ["data:no_row"])
    assert records["mean", U]["reported"] == {"days.mean": "2", "remarks.word": None}
    assert records["mean", V]["verdict"] == "SAT"
    assert records["mean", V]["reported"] == {"days.mean": "2", "remarks.word": "MARKword"}


def test_a_listed_number_of_a_table_without_a_row_is_unavailable(tmp_path: Path) -> None:
    extra = table("extra", number("low", ""))
    claims = [lab_claim("mean", "days.mean", "extra.low", "hours.ozone")]
    records = Study(tmp_path, [day(), hour()], tables=[DAYS, HOURS, extra], claims=claims).go().records()
    assert records["mean", U]["verdict"] == "UNAVAILABLE"
    assert records["mean", U]["reported"] == {"days.mean": "2", "extra.low": None}


def test_record_tables_without_any_row_are_unavailable(tmp_path: Path) -> None:
    """Also when the claim lists only text of them, so no number field says so."""
    claims = [lab_claim("mean", "days.mean", "hours.flag")]
    records = Study(tmp_path, [day()], tables=[DAYS, HOURS], claims=claims).go().records()
    assert records["mean", U]["verdict"] == "UNAVAILABLE"


@pytest.mark.parametrize("mean", ["", "<5"])
def test_an_error_of_the_checker_stays_when_the_value_is_unavailable(tmp_path: Path, mean: str) -> None:
    study = Study(
        tmp_path, [day(mean=mean), hour()], checker=Checker("ERROR"), claims=[CLAIMS[0]], tables=[DAYS, HOURS]
    ).go()
    assert study.records()["mean", U]["verdict"] == "ERROR"


# The published value.


def test_published_value_in_evidence_and_csv_is_read_from_the_source(tmp_path: Path) -> None:
    def vandal(claim_id: str, unit_ref: str, rows: Row) -> str:
        for items in rows.values():
            for item in items:
                for entry in item["values"].values():
                    entry.update(raw="999", value="999")
        return "UNSAT"

    units = [("MARKunit-a", "2.50"), ("MARKunit-b", "-3"), ("MARKunit-c", "<5"), ("MARKunit-d", "-999")]
    rows = [item for unit, raw in units for item in (day(unit, raw), top(unit, "10/4"), hour(unit))]
    study = Study(tmp_path, rows, checker=Checker(vandal)).go("build_publication_candidate")
    manifest = study.run.store.get_asset(study.run.store.get_pointer("candidate"))
    csv = study.run.store.get_asset_bytes(manifest["files"]["evidence.csv"]).decode()
    lines = csv.splitlines()
    assert lines[0] == "claim_id,unit_ref,verdict,reported.days.mean,reported.tops.peak"
    assert lines[1:5] == [
        "mean,MARKunit-a,UNSAT,5/2,not used",
        "mean,MARKunit-b,UNSAT,-3,not used",
        "mean,MARKunit-c,UNAVAILABLE,unavailable,not used",
        "mean,MARKunit-d,UNAVAILABLE,unavailable,not used",
    ]
    assert lines[5] == "peak,MARKunit-a,UNSAT,not used,5/2"
    assert_clean(study.ledger.read_text())


def test_evidence_names_the_file_of_the_published_row(tmp_path: Path) -> None:
    study = Study(tmp_path, [hour()], [day()]).go("check_population")
    sha256 = sha256_hex((tmp_path / "source-1.json").read_bytes())
    assert study.records()["mean", U]["source"]["sha256"] == sha256


def test_evidence_is_bound_to_the_text_of_the_records(tmp_path: Path) -> None:
    """The same files, but the reader hands over other text in one record: the record differs."""

    def other(rows: list[Row]) -> list[Row]:
        return [{**r, "values": {**r["values"], "ozone": "3"}} if r["table"] == "hours" else r for r in rows]

    rows = [day(), top(), hour()]
    found = [
        Study(tmp_path / name, rows, turn=turn).go().records()["mean", U]["digest"]
        for name, turn in (("a", lambda rows: rows), ("b", other))
    ]
    assert found[0] != found[1]


# Order.


@pytest.mark.parametrize(
    "turn",
    [lambda rows: rows[::-1], lambda rows: rows[1:] + rows[:1]],
    ids=["reversed", "rotated"],
)
def test_order_of_rows_never_changes_an_evidence_digest(tmp_path: Path, turn: Any) -> None:
    first = [day(), top(), hour(at="0"), hour(at="2", ozone="4"), day(V), hour(V, ozone="3")]
    first += [hour(V, ref="MARKref-dup", ozone="5")]  # a repeated key
    second = [hour(at="1", ozone="-999"), day(V, "7", ref="MARKref-again"), top(V)]  # a repeated row
    plain = Study(tmp_path / "a", first, second).go()
    other = Study(tmp_path / "b", first, second, turn=turn)
    other.requests.reverse()
    other.go()
    assert plain.asset("observations") == other.asset("observations")  # sorted, whatever the reader's order
    digests = [{pair: r["digest"] for pair, r in s.records().items()} for s in (plain, other)]
    assert digests[0] == digests[1]
    assert sorted(plain.checker.calls, key=str) == sorted(other.checker.calls, key=str)


# Controls and golden units.


def cells(rows: list[Row]) -> Row:
    """Rows of one unit in the shape of a control."""
    found: Row = {}
    for item in rows:
        found.setdefault(item["table"], []).append({"ref": item["ref"], "values": item["values"]})
    return found


def control(name: str, rows: list[Row], expected: Verdict, unit: str = U) -> NegativeControl:
    return NegativeControl(name=name, claim_id="mean", unit_ref=unit, rows=cells(rows), expected=expected)


def decides_by_mean(claim_id: str, unit_ref: str, rows: Row) -> str:
    return "UNSAT" if rows["days"][0]["values"]["mean"]["value"] == "3" else "SAT"


def frozen_study(
    root: Path, golden: list[Row], expected: Row, controls: tuple, tables: list[Row] | None = None
) -> Study:
    sha256 = sha256_hex(json.dumps(golden).encode())
    study = Study(
        root,
        [day(), hour()],
        tables=tables or [DAYS, HOURS],
        claims=[CLAIMS[0]],
        checker=Checker(decides_by_mean),
        controls=controls,
        second_reader=second_reader(root, pairs=pairs(U, claims=("mean",)), verdicts={"mean": {U: "SAT"}}),
        regression={"golden_ref": "golden.json", "golden_sha256": sha256, "expected": {"mean": expected}},
    )
    (root / "golden.json").write_text(json.dumps(golden), encoding="utf-8")
    actor = Actor("operator", "agent-operator", "session-freeze")
    pipeline.freeze_contract(study.contract_path, ledger=pipeline.Ledger(study.ledger), actor=actor)
    return study


ODD = [day(mean="2.0"), hour(at="1", ozone="<5"), hour(at="0")]


def controls() -> tuple[NegativeControl, ...]:
    return (
        control("contradiction", [day(mean="3"), hour()], Verdict.UNSAT),
        control("consistent", ODD, Verdict.SAT),
    )


def golden_units() -> tuple[list[Row], Row]:
    good, bad, blank, twice = (f"MARKgold-{name}" for name in ("good", "bad", "blank", "twice"))
    golden = [day(good), hour(good), day(bad, "3"), hour(bad), day(blank, "<5"), hour(blank)]
    golden += [day(twice), hour(twice), hour(twice, ref="MARKref-dup")]
    return golden, {good: "SAT", bad: "UNSAT", blank: "UNAVAILABLE", twice: "UNKNOWN"}


def test_golden_units_and_controls_are_read_like_real_data(tmp_path: Path) -> None:
    golden, expected = golden_units()
    study = frozen_study(tmp_path, golden, expected, controls())
    study.go("qualify_investigation", golden_path=tmp_path / "golden.json")
    results = study.asset("qualification")
    assert {case["unit_ref"]: case["actual"] for case in results["golden"]} == expected
    assert all(item["passed"] for item in results["controls"])
    assert_clean(study.ledger.read_text())

    real = Study(tmp_path / "real", ODD, tables=[DAYS, HOURS], claims=[CLAIMS[0]]).go()
    control_calls = [rows for _, unit, rows in study.checker.calls if unit == U]
    assert real.checker.saw("mean", U) in control_calls  # same claim, unit and text: same input


def test_golden_unit_with_an_unpublished_value_cannot_be_expected_to_decide(tmp_path: Path) -> None:
    golden, expected = golden_units()
    expected["MARKgold-blank"] = expected["MARKgold-twice"] = "SAT"
    study = frozen_study(tmp_path, golden, expected, controls())
    study.go("build_audit_report")
    refusal(study, "not_qualified", "qualify_investigation", golden_path=tmp_path / "golden.json")


def cell_rows(**values: Any) -> Row:
    return {"days": [{"ref": "MARKref", "values": {"mean": "3", "note": "MARKnote", **values}}]}


BAD_CONTROLS: dict[str, tuple[str, Row, str]] = {
    "no ref": ("mean", {"days": [{"values": {"mean": "3", "note": ""}}]}, "rows_invalid"),
    "read cell": ("mean", cell_rows(mean={"value": "918273645"}), "rows_invalid"),
    "field added": ("mean", cell_rows(MARKfield="MARKcell"), "rows_invalid"),
    "field left out": ("mean", {"days": [{"ref": "MARKref", "values": {"mean": "3"}}]}, "rows_invalid"),
    "unknown table": ("mean", {"MARKtable": []}, "rows_invalid"),
    "unknown claim": ("other", cell_rows(), "claim_unknown"),
}


@pytest.mark.parametrize("name", BAD_CONTROLS)
def test_control_refusals(tmp_path: Path, name: str) -> None:
    claim_id, rows, code = BAD_CONTROLS[name]
    bad = NegativeControl(name="bad", claim_id=claim_id, unit_ref=U, rows=rows, expected=Verdict.UNSAT)
    golden, expected = golden_units()
    study = frozen_study(tmp_path, golden, expected, (bad, *controls()))
    study.go("build_audit_report")
    refusal(study, code, "qualify_investigation", golden_path=tmp_path / "golden.json")


@pytest.mark.parametrize("change", ["kind", "unit"], ids=["wrong shape", "unit no claim lists"])
def test_golden_file_refusals_hold_no_data(tmp_path: Path, change: str) -> None:
    golden, expected = golden_units()
    if change == "kind":
        golden[1]["values"]["ozone"] = None
        code = "observation_invalid"
    else:
        golden += [day("MARKgold-stray")]
        code = "unexpected_unit"
    study = frozen_study(tmp_path, golden, expected, controls())
    study.go("build_audit_report")
    refusal(study, code, "qualify_investigation", golden_path=tmp_path / "golden.json")


# Claim results that hold data where no data belongs.

EXACT = {"kind": "exact", "payload": "SAT"}
NOTE = {"id": "a", "verdict": "SAT", "detail": ""}
LEAKS = {
    "key in derivation": {"derivation": {**EXACT, "MARKkey": "MARKcell"}},
    "key in a subclaim": {"subclaims": [{**NOTE, "MARKkey": "MARKcell"}]},
    "kind of derivation": {"derivation": {**EXACT, "kind": "MARKcell"}},
    "verdict of a subclaim": {"subclaims": [{**NOTE, "verdict": "MARKcell"}]},
    "subclaim no object": {"subclaims": ["MARKcell"]},
    "payload no text": {"derivation": {**EXACT, "payload": ["MARKcell"]}},
    "key of the result": {"MARKkey": "MARKcell"},
    "float in an assumption": {"assumptions": [{"MARKkey": 0.5}]},
    "float in a subclaim": {"subclaims": [{**NOTE, "detail": {"MARKkey": 0.5}}]},
    "float in the derivation": {"derivation": {**EXACT, "kind": {"MARKkey": 0.5}}},
}


@pytest.mark.parametrize("name", LEAKS)
def test_claim_result_refusal_never_quotes_it(tmp_path: Path, name: str) -> None:
    study = Study(tmp_path, [day(), hour()], checker=Checker(**LEAKS[name]), expected=[("mean", U)])
    with pytest.raises(BettongError) as caught:
        study.go()
    assert caught.value.code in ("claim_invalid", "schema_invalid"), caught.value
    assert_clean(str(caught.value), json.dumps(caught.value.to_dict()), study.ledger.read_text())


# Limits of the declared fields.

LIMITED = [
    table(
        "days",
        number("mean", "", min="0", max="100"),
        number("n", "", whole=True, min="0"),
        number("other", "", min="0"),
    ),
    table(
        "hours",
        text("hour", ""),
        number("ozone", "-999", min="0", max="500"),
        number("valid", "", whole=True),
        key=("hour",),
    ),
]
LIMITED_CLAIMS = [lab_claim("mean", "days.mean", "days.n", "hours.ozone", "hours.valid")]


def limited(unit: str, mean: str = "2", n: str = "3", ozone: str = "2", valid: str = "1") -> list[Row]:
    """One published row and two readings; ozone and valid are those of the second."""
    return [
        row(unit, "days", "MARKref-d", mean=mean, n=n, other="-5"),  # other is listed by no claim
        row(unit, "hours", "MARKref-a", hour="0", ozone="2", valid="1"),
        row(unit, "hours", "MARKref-b", hour="1", ozone=ozone, valid=valid),
    ]


# cells -> (verdict when the checker says SAT, data reason)
LIMITS: dict[str, tuple[Row, str, str]] = {
    "clean": ({}, "SAT", ""),
    "at min": ({"mean": "0", "n": "0", "ozone": "0"}, "SAT", ""),
    "at max": ({"mean": "100.0", "ozone": "500"}, "SAT", ""),
    "whole written as decimal": ({"n": "3.0", "valid": "4/2"}, "SAT", ""),
    "missing code outside the range": ({"ozone": "-999"}, "SAT", ""),
    "no number beside a number": ({"ozone": "<5"}, "SAT", ""),
    "undeclared -999": ({"mean": "-999"}, "UNKNOWN", "outside_range"),
    "just below min": ({"mean": "-0.000001"}, "UNKNOWN", "outside_range"),
    "just above max": ({"mean": "100.000001"}, "UNKNOWN", "outside_range"),
    "record above max": ({"ozone": "500.5"}, "UNKNOWN", "outside_range"),
    "record below min": ({"ozone": "-998"}, "UNKNOWN", "outside_range"),
    "not whole": ({"n": "3.5"}, "UNKNOWN", "not_whole"),
    "record not whole": ({"valid": "7/2"}, "UNKNOWN", "not_whole"),
    "not whole comes first": ({"mean": "101", "n": "3.5"}, "UNKNOWN", "not_whole"),
    "not there comes first": ({"mean": "", "n": "3.5"}, "UNAVAILABLE", ""),
}


@pytest.mark.parametrize("verdict", ["SAT", "UNSAT"])
def test_limits_reach_evidence_audit_and_csv(tmp_path: Path, verdict: str) -> None:
    units = {name: f"MARKunit-{at:02}" for at, name in enumerate(LIMITS)}
    rows = [item for name, unit in units.items() for item in limited(unit, **LIMITS[name][0])]
    study = Study(tmp_path, rows, tables=LIMITED, claims=LIMITED_CLAIMS, checker=Checker(verdict))
    study.go("build_publication_candidate")
    records = study.records()
    expected = {name: (verdict if v == "SAT" else v, reason) for name, (_, v, reason) in LIMITS.items()}
    found = {
        name: (records["mean", unit]["verdict"], "".join(data_reasons(records["mean", unit])))
        for name, unit in units.items()
    }
    assert found == {name: (v, reason and f"data:{reason}") for name, (v, reason) in expected.items()}
    # The value that breaks a limit stays visible.
    shown = {name: records["mean", units[name]]["reported"] for name in ("undeclared -999", "not whole")}
    assert shown == {
        "undeclared -999": {"days.mean": "-999", "days.n": "3"},
        "not whole": {"days.mean": "2", "days.n": "7/2"},
    }
    verdicts = [v for v, _ in expected.values()]
    counts = study.asset("audit")["claims"]["mean"]
    decided = "compatible" if verdict == "SAT" else "contradictory"
    other = "contradictory" if verdict == "SAT" else "compatible"
    assert (counts[decided], counts[other]) == (verdicts.count(verdict), 0)
    assert counts["inconclusive"] == verdicts.count("UNKNOWN")
    assert counts["unavailable"] == verdicts.count("UNAVAILABLE")
    manifest = study.run.store.get_asset(study.run.store.get_pointer("candidate"))
    lines = study.run.store.get_asset_bytes(manifest["files"]["evidence.csv"]).decode().splitlines()
    assert f"mean,{units['undeclared -999']},UNKNOWN,-999,3" in lines
    assert f"mean,{units['not whole']},UNKNOWN,2,7/2" in lines
    assert_clean(study.ledger.read_text())


def test_a_limit_concerns_only_the_claims_that_list_the_field(tmp_path: Path) -> None:
    claims = [lab_claim("mean", "days.mean", "hours.ozone"), lab_claim("other", "days.other", "hours.ozone")]
    rows = limited(U, n="3.5", valid="7/2")
    records = Study(tmp_path, rows, tables=LIMITED, claims=claims).go().records()
    assert records["mean", U]["verdict"] == "SAT"
    assert data_reasons(records["other", U]) == ["data:outside_range"]


def test_a_broken_key_comes_before_a_limit(tmp_path: Path) -> None:
    rows = [*limited(U, mean="101"), row(U, "hours", "MARKref-c", hour="0", ozone="2", valid="1")]
    records = Study(tmp_path, rows, tables=LIMITED, claims=LIMITED_CLAIMS).go().records()
    assert data_reasons(records["mean", U]) == ["data:repeated_key"]


@pytest.mark.parametrize("cell", ["mean", "n", "ozone", "hour"])
def test_a_tiny_number_does_not_stop_the_phase(tmp_path: Path, cell: str) -> None:
    hours = table("hours", number("hour", "", unit="hours"), *LIMITED[1]["fields"][1:], key=("hour",))
    rows = limited(U) + limited(V)
    rows[0 if cell in ("mean", "n") else 2]["values"][cell] = "1e-999"
    study = Study(tmp_path, rows, tables=[LIMITED[0], hours], claims=LIMITED_CLAIMS).go()
    assert study.records()["mean", V]["verdict"] == "SAT"
    record = study.records()["mean", U]
    left = {
        "mean": ("UNAVAILABLE", []),
        "n": ("UNAVAILABLE", []),
        "hour": ("UNKNOWN", ["data:not_a_number"]),
        "ozone": ("SAT", []),  # one unreadable reading of two, and this checker reports equal counts
    }
    assert (record["verdict"], data_reasons(record)) == left[cell]


# The order of the rules: data state x checker verdict x equal or differing counts.

STATES: dict[str, tuple[Row, bool, str, str]] = {  # cells, repeated key, forced verdict, data reason
    "clean": ({}, False, "", ""),
    "blank": ({"mean": ""}, False, "UNAVAILABLE", ""),
    "blank and repeated": ({"mean": ""}, True, "UNAVAILABLE", ""),
    "repeated": ({}, True, "UNKNOWN", "repeated_key"),
    "out of range": ({"mean": "101"}, False, "UNKNOWN", "outside_range"),
}


def test_order_of_the_rules(tmp_path: Path) -> None:
    cases = {
        f"MARKunit-{at:03}": (state, verdict, differ)
        for at, (state, verdict, differ) in enumerate(
            (s, v, d) for s in STATES for v in VERDICTS for d in (False, True)
        )
    }

    class Counting(Checker):
        def check(self, claim_id: str, unit_ref: str, rows: Row, contract: Row) -> Row:
            _, verdict, differ = cases[unit_ref]
            counts = {"expected": 7, "observed": 5 if differ else 7}
            return {**answer(claim_id, unit_ref, verdict), "population": counts}

    rows = []
    for unit, (state, _, _) in cases.items():
        cells, repeated, _, _ = STATES[state]
        rows += limited(unit, **cells)
        if repeated:
            rows.append(row(unit, "hours", "MARKref-c", hour="0", ozone="2", valid="1"))
    records = Study(tmp_path, rows, tables=LIMITED, claims=LIMITED_CLAIMS, checker=Counting()).go().records()
    expected, found = {}, {}
    for unit, (state, verdict, differ) in cases.items():
        _, _, forced, reason = STATES[state]
        result, ids = verdict, []
        if verdict != "ERROR":
            if forced:
                result, ids = forced, [f"data:{reason}"] if reason else []
            elif differ and verdict in ("SAT", "UNSAT", "TIMEOUT"):
                result = "UNKNOWN"
        expected[state, verdict, differ] = (result, sorted(ids + ["population"] * differ))
        record = records["mean", unit]
        own = [item for item in record["subclaims"] if not item["id"].startswith("method:")]
        found[state, verdict, differ] = (record["verdict"], sorted(item["id"] for item in own))
        for item in own:
            if item["id"] == "population":  # the counts only, never what the checker said
                assert "7" in item["detail"] and "5" in item["detail"]
                assert not [name for name in [*VERDICTS, "checker"] if name in item["detail"]], item
    assert found == expected


# Record tables without rows.


def test_any_record_table_without_a_row_is_unavailable(tmp_path: Path) -> None:
    log = table("log", text("n", ""), text("word", ""), key=("n",))
    claims = [lab_claim("mean", "days.mean", "hours.ozone", "log.word"), CLAIMS[0] | {"id": "plain"}]
    w = "MARKunit-w"

    def entry(unit: str) -> Row:
        return row(unit, "log", "MARKref-l", n="1", word="MARKword")

    rows = [day(), hour(), entry(U), day(V), hour(V), day(w), entry(w)]
    expected = [("mean", U), ("mean", V), ("mean", w), ("plain", U), ("plain", V), ("plain", w)]
    records = (
        Study(tmp_path, rows, tables=[DAYS, HOURS, log], claims=claims, expected=expected).go().records()
    )
    assert {pair: record["verdict"] for pair, record in records.items()} == {
        ("mean", U): "SAT",
        ("mean", V): "UNAVAILABLE",  # only the log is empty, of which the claim lists text alone
        ("mean", w): "UNAVAILABLE",
        ("plain", U): "SAT",
        ("plain", V): "SAT",
        ("plain", w): "UNAVAILABLE",
    }


# Recomputed names, bare and qualified.

TWIN = [
    DAYS,
    table("first", text("n", ""), text("x", ""), key=("n",)),
    table("second", text("n", ""), text("x", ""), key=("n",)),
]
TWIN_CLAIMS = [lab_claim("mean", "days.mean", "first.x", "second.x")]


def twin(first: str, second: str) -> list[Row]:
    return [
        day(),
        row(U, "first", "MARKref-1", n="1", x=first),
        row(U, "first", "MARKref-2", n="2", x=""),
        row(U, "second", "MARKref-3", n="1", x=second),
    ]


@pytest.mark.parametrize(
    "first, second, name, refused_",
    [
        ("", "MARKword", "first.x", True),
        ("", "MARKword", "second.x", False),
        ("", "MARKword", "x", False),
        ("MARKword", "", "x", False),
        ("MARKword", "", "second.x", True),
        ("", "", "x", True),
        ("MARKword", "MARKword", "first.x", False),
    ],
)
def test_recomputed_name_of_a_field_that_is_null(
    tmp_path: Path, first: str, second: str, name: str, refused_: bool
) -> None:
    checker = Checker(recomputed={name: "918273645"})
    study = Study(tmp_path, twin(first, second), tables=TWIN, claims=TWIN_CLAIMS, checker=checker)
    if refused_:
        refusal(study, "claim_invalid")
    else:
        assert study.go().records()["mean", U]["recomputed"] == {name: "918273645"}


# CSV columns.


def test_csv_says_not_used_or_unavailable(tmp_path: Path) -> None:
    class Own(Checker):
        def check(self, claim_id: str, unit_ref: str, rows: Row, contract: Row) -> Row:
            own = {"seen": "1", f"{claim_id}_own": "1"}
            if unit_ref == V:  # one claim says null, the other leaves the name out
                own = {"seen": "1"} | ({"mean_own": None} if claim_id == "mean" else {})
            return {**answer(claim_id, unit_ref, "SAT"), "recomputed": own}

    columns = ["claim_id", "unit_ref", "reported.days.mean", "reported.tops.peak"]
    columns += ["recomputed.mean_own", "recomputed.peak_own"]
    rows = [day(), top(), hour(), day(V, ""), top(V), hour(V)]
    publication = {"csv_columns": columns, "allow_preliminary": True}
    study = Study(tmp_path, rows, checker=Own(), publication=publication).go("build_publication_candidate")
    manifest = study.run.store.get_asset(study.run.store.get_pointer("candidate"))
    csv = study.run.store.get_asset_bytes(manifest["files"]["evidence.csv"]).decode()
    assert csv.splitlines()[1:] == [
        "mean,MARKunit-u,2,not used,1,not used",
        "mean,MARKunit-v,unavailable,not used,unavailable,not used",
        "peak,MARKunit-u,not used,3,not used,1",
        "peak,MARKunit-v,not used,3,not used,unavailable",
    ]


@pytest.mark.parametrize(
    "column",
    [
        "reported.days.other",
        "reported.other.mean",
        "reported.hours.ozone",  # a record field
        "reported.days.note",  # declared, but no claim uses it
        "reported.mean",
        "reported.days.mean.more",
        "reported.",
    ],
)
def test_wrong_reported_column_is_refused_at_load(column: str) -> None:
    publication = {"csv_columns": ["claim_id", "unit_ref", column], "allow_preliminary": True}
    with pytest.raises(BettongError) as caught:
        validate_contract(contract(publication=publication))
    assert caught.value.code == "contract_invalid"


def test_reported_columns_of_fields_in_use_load() -> None:
    columns = ["claim_id", "unit_ref", "reported.days.mean", "reported.tops.peak", "recomputed.anything"]
    publication = {"csv_columns": columns, "allow_preliminary": True}
    validate_contract(contract(publication=publication))
    linear = {"csv_columns": ["unit_ref", "reported.days.mean"], "allow_preliminary": True}
    validate_contract(contract(tables=[DAYS, HOURS], claims=[LINEAR], publication=linear))


# Controls and synthetic cases go through the data rules.

BOUNDED = table("days", number("mean", "", min="0", max="100"), text("note", ""))
FORBIDDEN = {  # rows of one unit -> the verdict the data leaves; the checker would say SAT, or UNSAT of "3"
    "blank": ([day(mean=""), hour()], "UNAVAILABLE"),
    "no reading": ([day(), hour(ozone="-999")], "UNAVAILABLE"),
    "repeated": ([day(), hour(), hour(ref="MARKref-dup")], "UNKNOWN"),
    "repeated row": ([day(mean="3"), day(mean="3", ref="MARKref-again"), hour()], "UNKNOWN"),
    "out of range": ([day(mean="101"), hour()], "UNKNOWN"),
}


def bounded(root: Path, *extra: NegativeControl) -> Study:
    golden = [day("MARKgold"), hour("MARKgold")]
    study = frozen_study(root, golden, {"MARKgold": "SAT"}, (*controls(), *extra), [BOUNDED, HOURS])
    study.go("build_audit_report")
    return study


@pytest.mark.parametrize("expected", [Verdict.SAT, Verdict.UNSAT])
@pytest.mark.parametrize("name", FORBIDDEN)
def test_control_cannot_decide_what_the_data_forbids(tmp_path: Path, name: str, expected: Verdict) -> None:
    rows, left = FORBIDDEN[name]
    study = bounded(tmp_path, control("forbidden", rows, expected, "MARKforbidden"))
    # Of that control's unit, the checker says just what the control expects.
    study.checker.verdict = lambda claim_id, unit_ref, seen: (
        str(expected) if unit_ref == "MARKforbidden" else decides_by_mean(claim_id, unit_ref, seen)
    )
    refused("not_qualified", study.go, "qualify_investigation", golden_path=tmp_path / "golden.json")
    event = study.run.ledger.events()[-1]
    results = study.run.store.get_asset(event["outputs"]["qualification"])
    (item,) = [item for item in results["controls"] if item["name"] == "forbidden"]
    assert (item["actual"], item["passed"]) == (left, False)
    assert "negative_control_failed" in [failure["code"] for failure in results["failures"]]


def test_control_may_expect_what_the_data_leaves(tmp_path: Path) -> None:
    extra = [control(name, rows, Verdict(left)) for name, (rows, left) in FORBIDDEN.items()]
    study = bounded(tmp_path, *extra)
    study.go("qualify_investigation", golden_path=tmp_path / "golden.json")
    assert all(item["passed"] for item in study.asset("qualification")["controls"])


@pytest.mark.parametrize("says", ["SAT", "UNSAT", "ERROR"])
def test_synthetic_cases_go_through_the_data_rules(says: str) -> None:
    made = contract(tables=[BOUNDED, HOURS], claims=[CLAIMS[0]])
    every = {"clean": ([day(), hour()], says), **FORBIDDEN}
    cases = {name: SyntheticCase(made, "mean", U, cells(rows)) for name, (rows, _) in every.items()}
    replay = lambda record: Verdict(record["derivation"]["payload"])  # noqa: E731
    found = run_synthetic(Checker(says), cases=cases, replay=replay)
    assert found == {name: says if says == "ERROR" else left for name, (_, left) in every.items()}
    clean = {"clean": cases["clean"]}
    short = Checker(says, population={"expected": 7, "observed": 5})
    nothing = Checker(says, recomputed={"seen": None})
    assert run_synthetic(short, cases=clean, replay=replay) == {
        "clean": says if says == "ERROR" else "UNKNOWN"
    }
    assert run_synthetic(nothing, cases=clean, replay=replay) == {
        "clean": says if says == "ERROR" else "UNAVAILABLE"
    }
