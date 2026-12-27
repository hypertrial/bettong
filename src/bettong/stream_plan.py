"""Admission of the closed hourly profile implemented by the streaming engine.

Only the validated compiler output is matched here. The compiled contract and
plan digests remain specific to the investigation, including its documentation.
"""

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from bettong import native
from bettong.canonical import canonical_json_bytes, digest_of, loads_strict
from bettong.engine import installed_proof
from bettong.plan import check_frame
from bettong.stream import Part, _hash
from bettong.stream_phase import _MAX_PARTS, Edition, FrozenPart


def _tables() -> dict[str, Any]:
    field = {"whole": False, "low": None, "high": None}
    text = {**field, "number": False, "missing": [""], "unit": None}
    number = {
        **field,
        "number": True,
        "missing": ["", "-999"],
        "unit": {"micrograms per cubic metre": 1},
    }
    return {
        "daily": {
            "reported": True,
            "row_unit": None,
            "key": [],
            "fields": {"mean": number, "max": number},
        },
        "hourly": {
            "reported": False,
            "row_unit": {"hours": 1},
            "key": ["hour"],
            "fields": {"hour": text, "value": number, "flag": text},
        },
    }


def _claim(kind: str) -> dict[str, Any]:
    common = {"number": ["0", "1"], "weight": "", "times": []}
    published = {**common, "kind": "field", "table": "daily", "name": kind, "where": []}
    aggregate = {
        **common,
        "kind": kind,
        "table": "hourly",
        "name": "value",
        "where": [["flag", ["E", "V"], ["C", "I", "M"]], ["value", None, []]],
    }
    reading = {
        "id": "kept-hours",
        "reason": "",
        "tables": ["daily", "hourly"],
        "radius": [["daily", kind, ["printed", 1]], ["hourly", "value", ["printed", 1]]],
        "unknowns": {},
        "equations": [["=", [[1, published], [-1, aggregate]]]],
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
        "expect": {"hourly": ["keys", [[f"{hour:02d}"] for hour in range(24)]]},
        "readings": [reading],
    }


def hourly_plan(contract: Mapping[str, Any]) -> dict[str, Any]:
    """Reject even otherwise valid fast plans outside the fixed evaluator."""
    plan = native.plan_for(contract)
    populations = contract["populations"]
    native.require(
        native.active(contract)
        and len(populations) == 1
        and populations[0]["id"] == "site-days"
        and populations[0]["predicate"] == "all",
        "native_unsupported",
    )
    expected = {
        "schema": "bettong.plan/1",
        "arithmetic": "bettong.arithmetic/1",
        "contract": plan["contract"],
        "tables": _tables(),
        "dates": {},
        "claims": [_claim("mean"), _claim("max")],
        "digest": plan["digest"],
    }
    native.require(canonical_json_bytes(plan) == canonical_json_bytes(expected), "native_unsupported")
    return plan


def _engine_digest(contract: Mapping[str, Any]) -> str:
    engine = native.binding(contract)
    proof = installed_proof(engine)
    pin = contract["extensions"]["x_native"]
    native.require(
        pin["proof"] == digest_of(proof) and pin["checker"] == proof["checker"], "native_binding_invalid"
    )
    return engine.sha256


def _source(item: Mapping[str, Any]) -> tuple[str, str]:
    native.require(
        type(item) is dict
        and type(item.get("id")) is str
        and 0 < len(item["id"]) <= 128
        and _hash(item.get("sha256")),
        "native_binding_invalid",
    )
    return item["id"], item["sha256"]


def bind_edition(
    contract: Mapping[str, Any],
    inventory: Mapping[str, Any],
    sources: Sequence[Mapping[str, Any]],
    *,
    inventory_sha: str,
) -> Edition:
    """Bind a pre-reader inventory to the complete acquisition asset.

    The caller authenticates both the acquisition and the independent inventory
    against the ledger. It must preserve the inventory digest alongside the
    edition digest, which commits to source bytes rather than registry names.
    This function does not validate reader execution, permissions or raw files.
    """
    edition, expected = _declared(contract, inventory, inventory_sha)
    # A registry entry may serve multiple files. Acquisition identifies each
    # physical source by its digest and forbids duplicate bytes.
    acquired = {sha: name for name, sha in map(_source, sources)}
    native.require(len(acquired) == len(sources) and acquired == expected, "native_binding_invalid")
    return edition


def _declared(
    contract: Mapping[str, Any], inventory: Mapping[str, Any], inventory_sha: str
) -> tuple[Edition, dict[str, str]]:
    plan = hourly_plan(contract)
    native.require(
        type(inventory) is dict
        and inventory.keys() == {"schema", "units", "rows", "parts"}
        and inventory["schema"] == "bettong.hourly-inventory/1"
        and type(inventory["parts"]) is list
        and 0 < len(inventory["parts"]) <= _MAX_PARTS
        and _hash(inventory_sha)
        and digest_of(inventory) == inventory_sha,
        "native_binding_invalid",
    )
    expected: dict[str, str] = {}
    parts: list[FrozenPart] = []
    for item in inventory["parts"]:
        native.require(
            type(item) is dict
            and item.keys() == {"part", "first", "last", "units", "rows", "frame", "daily", "hourly"},
            "native_binding_invalid",
        )
        for table in ("daily", "hourly"):
            source = item[table]
            name, sha = _source(source)
            native.require(
                source.keys() == {"id", "sha256"} and sha not in expected,
                "native_binding_invalid",
            )
            expected[sha] = name
        part = Part(
            plan["digest"],
            item["part"],
            "hourly",
            item["units"],
            item["rows"],
            item["first"],
            item["last"],
            item["daily"]["sha256"],
            item["hourly"]["sha256"],
        )
        parts.append(FrozenPart(part, item["frame"]))
    native.require(digest_of(inventory) == inventory_sha, "native_binding_invalid")
    edition = Edition(
        plan["digest"], _engine_digest(contract), tuple(parts), inventory["units"], inventory["rows"]
    )
    edition.digest()  # Validate the entire ordered range, frame roots and totals.
    check_frame(plan, {"daily-mean": edition.units, "daily-max": edition.units})
    return edition, expected


def active(contract: Mapping[str, Any]) -> bool:
    return "x_stream_inventory" in contract.get("extensions", {})


def configuration(contract: Mapping[str, Any], folder: Path) -> dict[str, Any]:
    """Authenticate a bounded pre-reader inventory independently of the compiled plan."""
    from bettong.stream_readers import validate

    pin = contract["extensions"]["x_stream_inventory"]
    native.require(native.active(contract) and _hash(pin), "native_binding_invalid")
    validate(contract, folder)
    data = native._pinned(folder, "stream.json", pin)
    inventory = loads_strict(data)
    native.require(
        type(inventory) is dict and canonical_json_bytes(inventory) == data, "native_binding_invalid"
    )
    _declared(contract, inventory, pin)
    return dict(inventory)
