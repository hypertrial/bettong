"""Compiled plan admission must match the streaming engine's actual semantics."""

import copy

import pytest

import bettong.native as native
import bettong.stream_plan as stream_plan
from bettong.canonical import digest_of
from bettong.errors import ValidationError


@pytest.fixture
def profile(monkeypatch):
    numeric = {
        "number": True,
        "missing": ["", "-999"],
        "unit": {"micrograms per cubic metre": 1},
        "whole": False,
        "low": None,
        "high": None,
    }
    text = {"number": False, "missing": [""], "unit": None, "whole": False, "low": None, "high": None}
    tables = {
        "daily": {
            "reported": True,
            "row_unit": None,
            "key": [],
            "fields": {"mean": copy.deepcopy(numeric), "max": copy.deepcopy(numeric)},
        },
        "hourly": {
            "reported": False,
            "row_unit": {"hours": 1},
            "key": ["hour"],
            "fields": {
                "hour": copy.deepcopy(text),
                "value": copy.deepcopy(numeric),
                "flag": copy.deepcopy(text),
            },
        },
    }

    def term(kind, table, name, where):
        return {
            "kind": kind,
            "table": table,
            "name": name,
            "number": ["0", "1"],
            "where": where,
            "weight": "",
            "times": [],
        }

    def claim(kind):
        reading = {
            "id": "kept-hours",
            "reason": "",
            "tables": ["daily", "hourly"],
            "radius": [["daily", kind, ["printed", 1]], ["hourly", "value", ["printed", 1]]],
            "unknowns": {},
            "equations": [
                [
                    "=",
                    [
                        [1, term("field", "daily", kind, [])],
                        [
                            -1,
                            term(
                                kind,
                                "hourly",
                                "value",
                                [["flag", ["E", "V"], ["C", "I", "M"]], ["value", None, []]],
                            ),
                        ],
                    ],
                ]
            ],
            "tests": [],
            "assumed_exact": False,
        }
        return {
            "id": f"daily-{kind}",
            "population": "site-days",
            "route": "fast",
            "reason": "",
            "max_pairs": None,
            "tables": ["daily", "hourly"],
            "expect": {"hourly": ["keys", [[f"{i:02d}"] for i in range(24)]]},
            "readings": [reading],
        }

    plan = {
        "schema": "bettong.plan/1",
        "arithmetic": "bettong.arithmetic/1",
        "contract": "a" * 64,
        "tables": tables,
        "dates": {},
        "claims": [claim("mean"), claim("max")],
        "digest": "b" * 64,
    }
    contract = {
        "extensions": {"x_native": {}},
        "populations": [{"id": "site-days", "predicate": "all", "description": "description"}],
    }
    monkeypatch.setattr(native, "plan_for", lambda _: plan)
    return contract, plan


def test_exact_hourly_profile_is_admitted(profile):
    contract, plan = profile
    assert stream_plan.hourly_plan(contract) == plan


def test_descriptive_text_does_not_change_semantics(profile):
    contract, plan = profile
    contract["populations"][0]["description"] = "A different explanation"
    assert stream_plan.hourly_plan(contract) == plan


@pytest.mark.parametrize(
    "damage",
    [
        "filter",
        "presence",
        "radius",
        "whole",
        "mixed",
        "extra_term",
        "extra_claim",
        "times",
        "tests",
        "missing",
        "population",
        "source",
        "dates",
        "hours",
        "native",
        "derived",
    ],
)
def test_unsupported_semantics_are_rejected(profile, damage):
    contract, plan = profile
    claim = plan["claims"][0]
    reading = claim["readings"][0]
    terms = reading["equations"][0][1]
    if damage == "filter":
        terms[1][1]["where"][0][1] = ["V"]
    elif damage == "presence":
        terms[1][1]["where"].pop()
    elif damage == "radius":
        reading["radius"][1][2] = ["printed", 2]
    elif damage == "whole":
        plan["tables"]["hourly"]["fields"]["value"]["whole"] = True
    elif damage == "mixed":
        terms[1][1]["kind"] = "max"
    elif damage == "extra_term":
        terms.append(copy.deepcopy(terms[0]))
    elif damage == "extra_claim":
        plan["claims"].append(copy.deepcopy(claim))
    elif damage == "times":
        terms[1][1]["times"] = [["hour", "00"]]
    elif damage == "tests":
        reading["tests"] = [["=", []]]
    elif damage == "missing":
        plan["tables"]["hourly"]["fields"]["value"]["missing"] = [""]
    elif damage == "population":
        contract["populations"][0]["predicate"] = "selected"
    elif damage == "source":
        terms[1][1]["name"] = "other"
    elif damage == "dates":
        plan["dates"] = {"cutoff": "2020-01-01"}
    elif damage == "hours":
        claim["expect"]["hourly"][1].pop()
    elif damage == "native":
        contract["extensions"] = {}
    else:
        reading["unknowns"] = {"derived": {}}
    with pytest.raises((ValidationError, ValueError)):
        stream_plan.hourly_plan(contract)


@pytest.fixture
def bindings(profile, monkeypatch):
    contract, _ = profile
    monkeypatch.setattr(stream_plan, "_engine_digest", lambda _: "f" * 64)
    inventory = {
        "schema": "bettong.hourly-inventory/1",
        "units": 2,
        "rows": 24,
        "parts": [
            {
                "part": "p001",
                "first": "S/2023-01-01",
                "last": "S/2023-01-01",
                "units": 1,
                "rows": 24,
                "frame": "1" * 64,
                "daily": {"id": "day1", "sha256": "2" * 64},
                "hourly": {"id": "hour1", "sha256": "3" * 64},
            },
            {
                "part": "p002",
                "first": "S/2023-01-02",
                "last": "S/2023-01-02",
                "units": 1,
                "rows": 0,
                "frame": "4" * 64,
                "daily": {"id": "day2", "sha256": "5" * 64},
                "hourly": {"id": "hour2", "sha256": "6" * 64},
            },
        ],
    }
    sources = [
        {"id": source["id"], "sha256": source["sha256"], "url": f"local:{source['id']}"}
        for part in inventory["parts"]
        for source in (part["daily"], part["hourly"])
    ]
    return contract, inventory, sources


def test_bind_multiple_parts_with_zero_hourly_rows(bindings):
    contract, inventory, sources = bindings
    edition = stream_plan.bind_edition(contract, inventory, sources, inventory_sha=digest_of(inventory))
    assert edition.engine == "f" * 64
    assert edition.units == 2 and edition.rows == 24
    assert len(edition.parts) == 2
    assert edition.parts[1].part.rows == 0
    assert edition.parts[0].frame == inventory["parts"][0]["frame"]
    assert edition.parts[0].part.daily == inventory["parts"][0]["daily"]["sha256"]
    assert len(edition.digest()) == 64


@pytest.mark.parametrize(
    "damage",
    [
        "unbound_frame",
        "bad_frame",
        "swap",
        "changed",
        "duplicate_id",
        "duplicate_digest",
        "excess",
        "missing",
        "part_order",
        "overlap",
        "units",
        "rows",
        "units_bool",
        "rows_bool",
        "part_bool",
        "extra_field",
        "part_extra",
        "source_extra",
        "bad_digest",
    ],
)
def test_binding_rejects_untrusted_inventory_and_sources(bindings, damage):
    contract, inventory, sources = bindings
    trusted = digest_of(inventory)
    first, second = inventory["parts"]
    if damage == "unbound_frame":
        first["frame"] = "7" * 64
    elif damage == "bad_frame":
        first["frame"] = "invalid"
    elif damage == "swap":
        first["daily"]["sha256"], first["hourly"]["sha256"] = (
            first["hourly"]["sha256"],
            first["daily"]["sha256"],
        )
    elif damage == "changed":
        sources[0]["sha256"] = "7" * 64
    elif damage == "duplicate_id":
        sources[1]["id"] = sources[0]["id"]
    elif damage == "duplicate_digest":
        sources[1]["sha256"] = sources[0]["sha256"]
    elif damage == "excess":
        sources.append({"id": "excess", "sha256": "7" * 64, "url": "local:excess"})
    elif damage == "missing":
        sources.pop()
    elif damage == "part_order":
        inventory["parts"].reverse()
    elif damage == "overlap":
        second["first"] = second["last"] = first["last"]
    elif damage == "units":
        inventory["units"] = 3
    elif damage == "rows":
        inventory["rows"] = 25
    elif damage == "units_bool":
        inventory["units"] = True
    elif damage == "rows_bool":
        inventory["rows"] = True
    elif damage == "part_bool":
        first["units"] = True
    elif damage == "extra_field":
        inventory["extra"] = "unexpected"
    elif damage == "part_extra":
        first["extra"] = "unexpected"
    elif damage == "source_extra":
        first["daily"]["extra"] = "unexpected"
    elif damage == "bad_digest":
        trusted = "0" * 64
    if damage not in ("unbound_frame", "bad_digest"):
        trusted = digest_of(inventory)
    with pytest.raises(ValidationError):
        stream_plan.bind_edition(contract, inventory, sources, inventory_sha=trusted)


def test_reused_registry_id_with_distinct_files_is_accepted(bindings):
    contract, inventory, sources = bindings
    inventory["parts"][1]["daily"]["id"] = "day1"
    sources[2]["id"] = "day1"
    edition = stream_plan.bind_edition(contract, inventory, sources, inventory_sha=digest_of(inventory))
    assert len(edition.parts) == 2
    assert edition.parts[0].part.daily == sources[0]["sha256"]
    assert edition.parts[1].part.daily == sources[2]["sha256"]
    assert edition.parts[0].part.daily != edition.parts[1].part.daily


def test_duplicate_source_digest_rejected_even_when_inventory_matches(bindings):
    contract, inventory, sources = bindings
    duplicate = sources[0]["sha256"]
    inventory["parts"][1]["daily"]["sha256"] = duplicate
    sources[2]["sha256"] = duplicate
    with pytest.raises(ValidationError):
        stream_plan.bind_edition(contract, inventory, sources, inventory_sha=digest_of(inventory))
