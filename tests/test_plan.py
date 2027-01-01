"""Routing and frame admission are determined before inspecting investigation data."""

import copy
from pathlib import Path

import pytest
from test_before_freezing import Lab
from test_rules import base, const, equation, over, plain, rules_for, use, with_unknown

from bettong.canonical import digest_of
from bettong.errors import ValidationError
from bettong.plan import check_frame, classify, compile_plan
from bettong.wording import _Words


@pytest.fixture
def contract(tmp_path: Path) -> dict:
    value = Lab.write_new(tmp_path).contract()
    value["mode"] = "exploratory"
    value.pop("content_sha256", None)
    removed = value["claims"].pop()["id"]
    value["regression"]["expected"].pop(removed)
    value["publication"]["csv_columns"].remove("reported.slip.top")
    return value


def route(doc: dict) -> str:
    rules = rules_for(doc["tables"], *doc["claims"][0]["readings"])
    return classify(rules, rules.claims["total"].readings[0])


def test_routes_independent_and_shared_extrema_conservatively() -> None:
    doc = base()
    equation(doc)["right"] = [over("min")]
    assert route(doc) == ""
    equation(doc)["right"].append(over("max"))
    assert route(doc) == "shared_extreme"
    equation(doc)["right"][1] = over("sum")
    assert route(doc) == "shared_extreme"


def test_routes_joint_unbounded_and_uncertain_whole() -> None:
    doc = base()
    plain(doc)["equations"].append(copy.deepcopy(equation(doc)))
    assert route(doc) == "joint_equations"
    doc = base()
    with_unknown(doc, min="0")
    assert route(doc) == "unbounded_unknown"
    plain(doc)["unknowns"]["k"]["max"] = "2"
    assert route(doc) == "uncertain_whole"
    plain(doc)["unknowns"]["k"]["max"] = "0"
    assert route(doc) == ""
    doc = base()
    equation(doc)["left"].append({"field": "tank.bags", "times": [{"constant": "1", "unit": "kg/bags"}]})
    use(doc, "tank.bags", const("1"))
    assert route(doc) == "uncertain_whole"


def test_plan_is_stable_and_binds_exact_constants(contract: dict) -> None:
    first = compile_plan(contract)
    assert first["schema"] == "bettong.plan/1"
    assert first["arithmetic"] == "bettong.arithmetic/1"
    assert first["digest"] == digest_of({k: v for k, v in first.items() if k != "digest"})
    assert compile_plan(copy.deepcopy(contract)) == first
    changed = copy.deepcopy(contract)
    changed["claims"][0]["readings"][0]["uses"]["parcel.weight"]["radius"]["constant"] = "1/3"
    second = compile_plan(changed)
    assert second["digest"] != first["digest"]
    assert ["parcel", "weight", ["constant", ["1", "3"]]] in second["claims"][0]["readings"][0]["radius"]


@pytest.mark.parametrize("bad", [True, False, 0, -1, 1_000_001, 1.0, "1", None])
def test_slow_limit_rejects_invalid_types_and_boundaries(contract: dict, bad: object) -> None:
    r = contract["claims"][0]["readings"][0]
    r["equations"].append(copy.deepcopy(r["equations"][0]))
    contract["extensions"]["x_slow_pair_limits"] = {"net": bad}
    with pytest.raises(ValidationError) as error:
        compile_plan(contract)
    assert error.value.code == "slow_limit_invalid"


@pytest.mark.parametrize("limit", [1, 100_000, 1_000_000])
def test_slow_frame_checks_exact_limit(contract: dict, limit: int) -> None:
    r = contract["claims"][0]["readings"][0]
    r["equations"].append(copy.deepcopy(r["equations"][0]))
    contract["extensions"]["x_slow_pair_limits"] = {"net": limit}
    plan = compile_plan(contract)
    assert (plan["claims"][0]["route"], plan["claims"][0]["max_pairs"]) == ("slow", limit)
    check_frame(plan, {"net": limit})
    check_frame(plan, {"net": 0})
    with pytest.raises(ValidationError) as error:
        check_frame(plan, {"net": limit + 1})
    assert error.value.code == "slow_limit_exceeded"


@pytest.mark.parametrize("counts", [{}, {"net": True}, {"net": -1}, {"net": 1.0}, {"net": 1, "extra": 0}])
def test_frame_rejects_incomplete_or_invalid_counts(contract: dict, counts: dict) -> None:
    with pytest.raises(ValidationError) as error:
        check_frame(compile_plan(contract), counts)
    assert error.value.code == "frame_mismatch"


def test_compile_cli_explains_plan_without_reading_documents(
    contract: dict, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    import json

    from bettong.cli import main

    path = tmp_path / "contract.json"
    path.write_text(json.dumps(contract))
    # The declared document files are deliberately absent from this directory.
    expected = compile_plan(contract)
    assert main(["compile", str(path)]) == 0
    envelope = json.loads(capsys.readouterr().out)
    assert envelope["data"]["digest"] == expected["digest"]
    assert envelope["data"]["claims"] == [
        {key: claim[key] for key in ("id", "route", "reason", "max_pairs")} for claim in expected["claims"]
    ]


def test_a_number_filter_has_no_native_plan_and_is_told_in_words(contract: dict) -> None:
    term = {
        "count": "parcel",
        "where": [{"field": "parcel.weight", "minus": "parcel.weight", "at_least": "0"}],
    }
    equation_ = contract["claims"][0]["readings"][0]["equations"][0]
    weight = next(item for item in contract["tables"] if item["id"] == "parcel")
    unit = next(item["unit"] for item in weight["fields"] if item["id"] == "weight")
    equation_["right"].append({**term, "times": [{"constant": "0", "unit": f"{unit}/{weight['row_unit']}"}]})
    contract["claims"][0]["readings"][0]["uses"]["parcel.weight"] = {"radius": {"constant": "0"}}
    with pytest.raises(ValidationError) as error:
        compile_plan(contract)
    assert error.value.code == "range_filter_unsupported"
    factor = {"count": "parcel", "where": term["where"]}
    equation_["right"][-1] = {"constant": "0", "unit": f"{unit}/{weight['row_unit']}", "times": [factor]}
    with pytest.raises(ValidationError) as error:
        compile_plan(contract)
    assert error.value.code == "range_filter_unsupported"
    words = _Words(contract["tables"]).term(term, {})
    assert any("at least 0, ends included" in line for line in words)
