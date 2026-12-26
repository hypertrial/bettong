"""Date missing codes and date suffixes across decisions and replay."""

import json
from datetime import date
from pathlib import Path

import pytest

from bettong.canonical import file_sha256
from bettong.documents import compile_contract, row_date, row_dates
from bettong.replaykit import build_replay_kit, verify_replay_kit
from bettong.solver import run_solver
from tests import test_before_freezing as study
from tests.test_before_freezing import EARLY, Lab, asset, dated, parcels, raw, records, slip

drafted, frozen = study.drafted, study.frozen


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("2020-06-015", None),
        ("202006015", None),
        ("2020-06-01T23:59:59", date(2020, 6, 1)),
        ("20200601 23:59:59", date(2020, 6, 1)),
    ],
)
def test_date_rejects_an_extra_digit_but_accepts_times(text: str, expected: date | None) -> None:
    assert row_date(text) == expected


def test_missing_codes_belong_to_each_date_field(drafted: Lab) -> None:
    contract = drafted.contract()
    contract["tables"][0]["fields"][0]["missing"] = [EARLY]
    contract["tables"][1]["fields"][0]["missing"] = []
    rules = compile_contract(contract)
    assert row_dates(rules, contract, "net", {"slip": [{"day": EARLY}], "parcel": [{"day": EARLY}]}) == [
        None,
        date.fromisoformat(EARLY),
    ]
    # The complete cell is compared: a timestamp is not the date-only missing code.
    assert row_dates(rules, contract, "net", {"slip": [{"day": EARLY + "T12:00:00"}]}) == [
        date.fromisoformat(EARLY)
    ]


@pytest.mark.parametrize(
    ("written", "verdict"),
    [
        ("2001-04-055", "UNKNOWN"),
        ("200104055", "UNKNOWN"),
        ("2001-04-05T23:59:59", "SAT"),
        ("20010405 23:59:59", "SAT"),
    ],
)
def test_date_suffix_in_a_frozen_run(frozen: Lab, tmp_path: Path, written: str, verdict: str) -> None:
    lab = dated(frozen, tmp_path / "lab", raw("u-date", slip(written), parcels(written)))
    found = records(lab.go())
    for claim in ("net", "heaviest"):
        assert found[claim, "u-date"]["verdict"] == verdict


@pytest.mark.parametrize("sentinel", ["1900-01-01", "9999-12-31"])
@pytest.mark.parametrize("open_period", [False, True])
def test_missing_date_is_unknown_in_frozen_run_and_kit(
    drafted: Lab, tmp_path: Path, sentinel: str, open_period: bool
) -> None:
    lab = drafted.copy(tmp_path / "lab")

    def set_missing(tables: list[dict]) -> None:
        for table in tables:
            table["fields"][0]["missing"] = ["", sentinel]

    def change_example(example: dict) -> None:
        set_missing(example["rule"]["tables"])
        contents = json.loads(lab.cases_path.read_text(encoding="utf-8"))
        for number, day in enumerate(("", sentinel)):
            unit = f"missing-{number}"
            contents.extend(raw(unit, slip(day), parcels(day)))
            for claim in ("net", "heaviest"):
                case = {
                    "unit_ref": unit,
                    "claim": claim,
                    "id": f"{claim}-{unit}",
                    "verdict": "UNKNOWN",
                    "files": example["cases"][0]["files"],
                    "rows": {"slip": [slip(day)], "parcel": parcels(day)},
                }
                if claim == "net":
                    case["readings"] = {
                        name: {"outcome": "unknown", "equations": []} for name in ("early", "late")
                    }
                example["cases"].append(case)
        lab.cases_path.write_text(json.dumps(contents), encoding="utf-8")
        sha256 = file_sha256(lab.cases_path)
        for case in example["cases"]:
            case["files"][0]["sha256"] = sha256
        if open_period:
            boundary = "from" if sentinel.startswith("1900") else "to"
            relevant = ("general", "early") if boundary == "from" else ("general", "late")
            for name in relevant:
                example["documents"][name][boundary] = None

    lab.rework(change_example)

    def change(contract: dict) -> None:
        set_missing(contract["tables"])
        if open_period:
            relevant = ("general", "early") if sentinel.startswith("1900") else ("general", "late")
            for document in contract["documents"]:
                if document["id"] not in relevant:
                    continue
                document["open_because"] = "The edition has no stated boundary."
                if sentinel.startswith("1900"):
                    document["from"] = None
                else:
                    document["to"] = None

    lab.edit(change)
    lab.record()
    lab.freeze()
    lab.source_path.write_text(
        json.dumps(raw("u-missing", slip(sentinel), parcels(sentinel))), encoding="utf-8"
    )
    run = lab.go("build_audit_report")
    found = records(run)
    for claim, left in (("net", ["early", "late"]), ("heaviest", ["lab"])):
        record = found[claim, "u-missing"]
        assert record["verdict"] == "UNKNOWN"
        assert record["left_out"] == left
        if claim == "net":
            assert json.loads(record["derivation"]["payload"])["reason"] == "no_date"
        else:
            assert "data:no_date" in [item["id"] for item in record["subclaims"]]
    audit = asset(run, "audit")
    packs = [run.store.get_pack(pack["sha256"]) for pack in asset(run, "evidence")["packs"]]
    build_replay_kit(tmp_path / "kit", contract=run.contract, audit=audit, evidence=packs, workers=1)
    result = verify_replay_kit(tmp_path / "kit", solver=run_solver, workers=1)
    assert result.blocking is None
    assert result.inconclusive
