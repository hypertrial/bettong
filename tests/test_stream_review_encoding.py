"""Differential checks for streaming review's canonical row encoding."""

import copy
import hashlib
import json
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from bettong import review, stream_review, stream_selection
from bettong.canonical import canonical_json_bytes, digest_of
from bettong.errors import ValidationError


def record(unit: str = "unit/é", claim: str = "daily-max", flags: tuple[str, ...] = ()) -> dict[str, Any]:
    return {
        "verdict": "UNSAT",
        "subject": {"ref": unit, "grain": {"claim_id": claim}},
        "late": [],
        "derivation": {"kind": "declared", "payload": json.dumps({"review": list(flags)})},
        "rows": {
            "daily": [{"values": {"mean": "1.00", "max": "2.0"}}],
            "hourly": [{"values": {"hour": f"{i:02}", "value": str(i), "flag": "V"}} for i in range(24)],
        },
    }


def assert_equivalent(item: dict[str, Any], cache: dict[tuple[Any, ...], bytes]) -> None:
    expected = canonical_json_bytes(review._rows(item))
    actual = review._encoded_rows(item, cache)
    assert actual == expected
    assert hashlib.sha256(actual).hexdigest() == review.row_hash(item)
    unit = item["subject"]["ref"]
    bases = ["é", "a" * 64]
    suffix = b"," + canonical_json_bytes(unit) + b"," + actual + b"]"
    assert hashlib.sha256(b"[" + canonical_json_bytes(bases) + suffix).hexdigest() == digest_of(
        [bases, unit, review._rows(item)]
    )
    for reason in ("sample", "fits_wider", "with_gaps"):
        assert (
            hashlib.sha256(
                b"[" + canonical_json_bytes(reason) + b"," + canonical_json_bytes(bases) + suffix
            ).hexdigest()
            == review._entry(reason, "daily-max", bases, unit, review._rows(item))["entry"]
        )


def test_exact_order_unicode_duplicates_and_mutation() -> None:
    item = record()
    hours = item["rows"]["hourly"]
    hours[0]["values"].update(value='é\n"\\', flag="☃")
    hours[1]["values"].update(value=None, flag="")
    hours.append(copy.deepcopy(hours[0]))
    hours.reverse()
    cache: dict[tuple[Any, ...], bytes] = {}
    assert_equivalent(item, cache)
    before = review._encoded_rows(item, cache)
    hours[0]["values"]["value"] = "changed"
    assert_equivalent(item, cache)
    assert review._encoded_rows(item, cache) != before
    hours.reverse()
    assert_equivalent(item, cache)


@pytest.mark.parametrize("size", [0, 4095, 4096, 4097])
def test_cache_saturation_preserves_exact_bytes(size: int) -> None:
    cache: dict[tuple[Any, ...], bytes] = {(f"unrelated-{i}", "", ""): b"unrelated" for i in range(size)}
    item = record()
    assert_equivalent(item, cache)
    assert len(cache) == max(size, 4096) if size >= 4095 else len(cache) == 24
    item["rows"]["hourly"][0]["values"]["value"] = "fresh"
    assert_equivalent(item, cache)


@pytest.mark.parametrize(
    "variant", ["extra_table", "extra_row_field", "extra_value", "missing_value", "integer", "tuple"]
)
def test_general_shape_fallback_matches_reference(variant: str) -> None:
    item = record()
    if variant == "extra_table":
        item["rows"]["other"] = [{"values": {"quoted": "中"}}]
    elif variant == "extra_row_field":
        item["rows"]["hourly"][0]["ref"] = "ignored"
    elif variant == "extra_value":
        item["rows"]["hourly"][0]["values"]["extra"] = "x"
    elif variant == "missing_value":
        del item["rows"]["hourly"][0]["values"]["flag"]
    elif variant == "integer":
        item["rows"]["hourly"][0]["values"]["value"] = 3
    else:
        item["rows"]["hourly"] = tuple(item["rows"]["hourly"])
    assert_equivalent(item, {})


@pytest.mark.parametrize("bad", [float("nan"), object(), "\ud800"])
def test_invalid_values_fail_as_general_encoder_does(bad: Any) -> None:
    item = record()
    item["rows"]["hourly"][0]["values"]["value"] = bad
    with pytest.raises(ValidationError) as expected:
        canonical_json_bytes(review._rows(item))
    with pytest.raises(ValidationError) as actual:
        review._encoded_rows(item, {})
    assert actual.value.code == expected.value.code


@pytest.mark.parametrize("number", [20, 21, 100, 101])
@pytest.mark.parametrize("flags", [(), ("fits_wider",), ("with_gaps",), ("fits_wider", "with_gaps")])
@pytest.mark.parametrize("claim", ["daily-max", "daily-mean"])
def test_selection_matches_general_review_at_limits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, number: int, flags: tuple[str, ...], claim: str
) -> None:
    claims = ("daily-max", "daily-mean")
    bases = {claim: {"reading": ("a" if claim == "daily-max" else "b") * 64} for claim in claims}
    rules = SimpleNamespace(claims={claim: SimpleNamespace(readings=[]) for claim in claims})
    monkeypatch.setattr(review, "rules_of", lambda *args: rules)
    monkeypatch.setattr(review, "reading_bases", lambda _: bases)
    monkeypatch.setattr(stream_selection, "reading_bases", lambda _: bases)
    monkeypatch.setattr(
        review,
        "missing_inputs",
        lambda rules, claim, item: "with_gaps" in json.loads(item["derivation"]["payload"])["review"],
    )
    items = [record(f"unit/{i:04}é", claim, flags) for i in range(number)]
    monkeypatch.setattr(stream_review, "records", lambda *args, **kwargs: iter(items))
    contract: dict[str, Any] = {"tables": [], "claims": []}
    expected = review.select_entries(contract, items)
    selection = stream_selection.Selection(contract, tmp_path / "selection.db", number, time.monotonic() + 30)
    try:
        selection.part(tmp_path, tmp_path, {})
        assert selection.entries() == expected
    finally:
        selection.close()
