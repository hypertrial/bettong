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


def on_demand(contract: Mapping[str, Any]) -> bool:
    """Require the explicit synthetic format. Older contracts always deliver both files."""
    ext = contract.get("extensions", {})
    if "x_stream_csv" not in ext:
        return False
    native.require(
        ext["x_stream_csv"] == "on-demand-v1"
        and _hash(ext.get("x_stream_truth"))
        and _hash(ext.get("x_stream_inventory"))
        and contract.get("mode") == "frozen",
        "native_binding_invalid",
    )
    return True


def check_delivery(contract: Mapping[str, Any], claim: Mapping[str, Any]) -> None:
    if on_demand(contract):
        from bettong.stream_transfer import MAX_BYTES

        item = claim.get("evidence_csv")
        native.require(
            claim.get("csv_delivery") == "on-demand-v1"
            and type(item) is dict
            and item.keys() == {"sha256", "bytes"}
            and _hash(item["sha256"])
            and type(item["bytes"]) is int
            and 0 < item["bytes"] < MAX_BYTES,
            "native_binding_invalid",
        )
    else:
        native.require("csv_delivery" not in claim, "native_binding_invalid")


def delta_mode(contract: Mapping[str, Any]) -> bool:
    ext = contract.get("extensions", {})
    if "x_stream_delta" not in ext and "x_stream_selection" not in ext:
        return False
    native.require(
        on_demand(contract)
        and _hash(ext.get("x_stream_delta"))
        and _hash(ext.get("x_stream_selection"))
        and type(contract.get("version")) is int
        and contract["version"] > 1,
        "native_binding_invalid",
    )
    return True


def delta_files(
    contract: Mapping[str, Any], folder: Path, inventory: Mapping[str, Any]
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Validate the independent edit selection and the physical source map before freezing."""
    from bettong import stream_sources

    def pinned(name: str, digest: str) -> dict[str, Any]:
        native.require(_hash(digest), "native_binding_invalid")
        raw = native._pinned(folder, name, digest)
        obj = loads_strict(raw)
        native.require(type(obj) is dict and canonical_json_bytes(obj) == raw, "native_binding_invalid")
        return dict(obj)

    native.require(delta_mode(contract), "native_binding_invalid")
    ext = contract["extensions"]
    selection = pinned("selection.json", ext["x_stream_selection"])
    delta = pinned("delta.json", ext["x_stream_delta"])
    original = pinned("original.json", selection.get("original", ""))
    stream_sources.describe(original, dict(inventory), selection, delta)
    return selection, delta


def active(contract: Mapping[str, Any]) -> bool:
    on_demand(contract)
    delta_mode(contract)
    ext = contract.get("extensions", {})
    native.require("x_stream_truth" not in ext or "x_stream_inventory" in ext, "native_binding_invalid")
    return "x_stream_inventory" in ext


def configuration(contract: Mapping[str, Any], folder: Path) -> dict[str, Any]:
    """Authenticate a bounded pre-reader inventory independently of the compiled plan."""
    from bettong.stream_readers import validate

    on_demand(contract)
    pin = contract["extensions"]["x_stream_inventory"]
    native.require(native.active(contract) and _hash(pin), "native_binding_invalid")
    validate(contract, folder)
    data = native._pinned(folder, "stream.json", pin)
    inventory = loads_strict(data)
    native.require(
        type(inventory) is dict and canonical_json_bytes(inventory) == data, "native_binding_invalid"
    )
    _declared(contract, inventory, pin)
    if "x_stream_truth" in contract["extensions"]:
        frozen_truth(contract, folder, inventory)
    if delta_mode(contract):
        delta_files(contract, folder, inventory)
    return dict(inventory)


def validate_truth(
    contract: Mapping[str, Any], inventory: Mapping[str, Any], truth: Mapping[str, Any]
) -> None:
    """Validate synthetic expectations against the complete, already validated source inventory."""
    ext = contract["extensions"]
    code = "native_binding_invalid"
    parts = inventory["parts"]
    native.require(
        type(truth) is dict
        and truth.keys() == {"schema", "inventory", "unknown", "parts"}
        and truth["schema"] == "bettong.scale-truth/1"
        and truth["inventory"] == ext.get("x_stream_inventory") == digest_of(inventory)
        and type(truth["parts"]) is list
        and 0 < len(parts) == len(truth["parts"]) <= _MAX_PARTS
        and type(truth["unknown"]) is int
        and type(contract["promotion"]["max_inconclusive"]) is int
        and type(contract["budgets"]["max_objects"]) is int
        and contract["budgets"]["max_objects"] >= 2 * len(parts),
        code,
    )
    total = 0
    previous = ""
    for source, item in zip(parts, truth["parts"], strict=True):
        native.require(
            type(item) is dict
            and item.keys() == {"part", "decision_sha256", "unknown"}
            and type(item["part"]) is str
            and item["part"] == source["part"]
            and item["part"] > previous
            and _hash(item["decision_sha256"])
            and type(item["unknown"]) is int
            and 0 <= item["unknown"] <= 2 * source["units"],
            code,
        )
        previous = item["part"]
        total += item["unknown"]
    native.require(
        total == truth["unknown"] == contract["promotion"]["max_inconclusive"]
        and digest_of(truth) == ext.get("x_stream_truth"),
        code,
    )


def frozen_truth(contract: Mapping[str, Any], folder: Path, inventory: Mapping[str, Any]) -> dict[str, Any]:
    pin = contract["extensions"]["x_stream_truth"]
    native.require(_hash(pin), "native_binding_invalid")
    raw = native._pinned(folder, "truth.json", pin)
    truth = loads_strict(raw)
    validate_truth(contract, inventory, truth)
    native.require(canonical_json_bytes(truth) == raw, "native_binding_invalid")
    return dict(truth)


def check_truth(expected: Mapping[str, Any], result: Mapping[str, Any]) -> None:
    """The logical hash covers both claims, exact reasons, readings, wider results and all flags."""
    native.require(
        result.get("part") == expected["part"]
        and result.get("decision_sha256") == expected["decision_sha256"]
    )
    native.require(type(result.get("counts")) is dict and result["counts"])
    unknown = 0
    for key, n in result["counts"].items():
        native.require(type(key) is str and type(n) is int and n > 0)
        if "/UNKNOWN/" in key:
            unknown += n
    native.require(unknown == expected["unknown"])
