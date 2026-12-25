"""Raw text tables and contract 2: the reader hands over text, and Bettong reads it with the contract's tables."""

import json
from collections.abc import Callable
from copy import deepcopy
from pathlib import Path
from typing import Any

import pytest
from lab import refused, registry

from bettong import pipeline
from bettong.canonical import sha256_hex
from bettong.contracts import validate_contract
from bettong.errors import BettongError, BlockedError
from bettong.ledger import Actor
from bettong.pipeline import Adapters, Run
from bettong.regression import NegativeControl
from bettong.rules import compile_rules
from bettong.solver import Verdict
from bettong.testing import exploratory_contract

Row = dict[str, Any]
# Every unit name, ref and free text of the data holds one of these, so a leak is visible.
MARKS = ("MARK", "918273645")
U, V = "MARKunit-u", "MARKunit-v"


def number(name: str, *missing: str, unit: str = "ppb") -> Row:
    return {
        "id": name,
        "kind": "number",
        "meaning": name,
        "unit": unit,
        "missing": [*missing],
        "whole": False,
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
    columns += sorted(
        {f"reported.{name}" for c in claims for name in c.get("fields", []) if "hours" not in name}
    )
    base |= {
        "schema": "bettong.contract/2",
        "tables": tables,
        "claims": claims,
        "regression": {
            "golden_ref": "golden.json",
            "golden_sha256": "0" * 64,
            "expected": {c["id"]: {"MARKunit-u": "SAT"} for c in claims},
        },
        "publication": {"csv_columns": columns, "allow_preliminary": True},
    }
    return deepcopy(base | changes)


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
        **changes: Any,
    ) -> None:
        root.mkdir(exist_ok=True)
        self.root, self.checker, self.controls = root, checker or Checker(), controls
        self.contract = contract(**changes)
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
        ) as run:
            self.run = run
            arguments = {
                "register_sources": {"registry_path": self.root / "registry.json"},
                "acquire_sources": {"requests": self.requests},
                "build_audit_report": {"window": "synthetic window"},
                "qualify_investigation": options,
            }
            for name in PHASES[: PHASES.index(last) + 1]:
                if run.contract["mode"] == "exploratory" and name == "qualify_investigation":
                    continue
                getattr(pipeline, name)(run, **arguments.get(name, {}))
        return self

    def asset(self, name: str) -> Any:
        return self.run.store.get_asset(self.run.state.digests[name])

    def records(self) -> dict[tuple[str, str], Row]:
        rows = self.asset("evidence")
        return {(r["claim_id"], r["unit_ref"]): self.run.store.get_asset(r["asset"]) for r in rows}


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


def test_linear_claim_freezes_and_check_population_refuses_it(tmp_path: Path) -> None:
    study = Study(tmp_path, [day(), hour()], tables=[DAYS, HOURS], claims=[LINEAR])
    actor = Actor("operator", "agent-operator", "session-freeze")
    pipeline.freeze_contract(study.contract_path, ledger=pipeline.Ledger(study.ledger), actor=actor)
    study.go("validate_population")
    error = refusal(study, "linear_not_wired")
    assert isinstance(error, BlockedError)
    assert not study.checker.calls


def test_linear_claim_is_refused_also_when_no_unit_has_data(tmp_path: Path) -> None:
    study = Study(tmp_path, [hour()], tables=[DAYS, HOURS], claims=[LINEAR])
    refusal(study, "linear_not_wired")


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
    assert study.asset("units")["missing"] == missing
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
    "9" * 1000: ("ok", "9" * 1000),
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
    "9" * 1001: ("invalid", None),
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
    assert {record["schema"] for record in records.values()} == {"bettong.evidence/3"}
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


def test_observations_hold_the_text_and_its_source_in_reader_order(tmp_path: Path) -> None:
    rows = [hour(at="1", ozone="<5"), day(mean=" 5"), hour()]
    study = Study(tmp_path, rows, expected=pairs(U, claims=("mean",))).go()
    sha256 = sha256_hex((tmp_path / "source-0.json").read_bytes())
    assert study.asset("observations") == [{**item, "source_sha256": sha256} for item in rows]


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
        "mean,MARKunit-a,UNSAT,5/2,unavailable",
        "mean,MARKunit-b,UNSAT,-3,unavailable",
        "mean,MARKunit-c,UNAVAILABLE,unavailable,unavailable",
        "mean,MARKunit-d,UNAVAILABLE,unavailable,unavailable",
    ]
    assert lines[5] == "peak,MARKunit-a,UNSAT,unavailable,5/2"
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
    assert plain.asset("observations") != other.asset("observations")  # the reader's order did differ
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


def control(name: str, rows: list[Row], expected: Verdict) -> NegativeControl:
    return NegativeControl(name=name, claim_id="mean", unit_ref=U, rows=cells(rows), expected=expected)


def decides_by_mean(claim_id: str, unit_ref: str, rows: Row) -> str:
    return "UNSAT" if rows["days"][0]["values"]["mean"]["value"] == "3" else "SAT"


def frozen_study(root: Path, golden: list[Row], expected: Row, controls: tuple) -> Study:
    sha256 = sha256_hex(json.dumps(golden).encode())
    study = Study(
        root,
        [day(), hour()],
        tables=[DAYS, HOURS],
        claims=[CLAIMS[0]],
        checker=Checker(decides_by_mean),
        controls=controls,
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
