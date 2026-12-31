"""JSON Schemas for the twelve Bettong kinds.

Field lists below are written out by hand, not taken from the schema files. Assertions use error codes only.
"""

import json
import re
from typing import Any

import pytest
from instances import (
    BUILDERS,
    DIGEST_A,
    INVESTIGATION,
    TIMESTAMP,
    ZERO_DIGEST,
    claiming_manifest,
    reconciliation_manifest,
    with_value,
    without,
)
from jsonschema import Draft202012Validator

from bettong.canonical import seal_record
from bettong.errors import BettongError
from bettong.schemas import KINDS, load_schema, validate_instance

SECRET = "SECRET-TOKEN-7f3a"

# Top-level required fields, per kind (manifest keys shown with null values).
REQUIRED_TOP: dict[str, tuple[str, ...]] = {
    "contract": (
        "schema",
        "investigation",
        "version",
        "question",
        "mode",
        "populations",
        "claims",
        "tables",
        "solver",
        "regression",
        "budgets",
        "policy",
        "promotion",
        "publication",
        "extensions",
    ),
    "data-sources": ("schema", "sources"),
    "evidence": (
        "schema",
        "digest",
        "investigation",
        "contract",
        "source",
        "subject",
        "reported",
        "recomputed",
        "verdict",
        "subclaims",
        "late",
        "dropped",
        "with_late",
        "assumptions",
        "derivation",
        "rows",
    ),
    "audit-report": (
        "restricted",
        "restrictions",
        "ledger_bound",
        "verdict_totals",
        "schema",
        "headline",
        "investigation",
        "contract_content_sha256",
        "frame",
        "counts",
        "claims",
        "packs",
        "made_by",
        "inputs",
    ),
    "manifest": (
        "restricted",
        "restrictions",
        "reviews",
        "schema",
        "headline",
        "investigation",
        "status",
        "contract_content_sha256",
        "subject",
        "result",
        "example",
        "figure_alt",
        "limitation",
        "sources",
        "files",
        "claim_digest",
        "attestation",
        "supersedes",
        "audit_content_sha256",
    ),
    "ledger-event": (
        "schema",
        "seq",
        "id",
        "at",
        "investigation",
        "phase",
        "actor",
        "action",
        "status",
        "inputs",
        "outputs",
        "error",
        "prev_hash",
        "hash",
    ),
    "attestation": ("finding_counts", "schema", "subject_digest", "actor", "statements", "ledger_ref", "at"),
    "capability-manifest": (
        "schema",
        "bettong_version",
        "commands",
        "modules",
        "schemas",
        "verdicts",
        "modes",
        "limits",
    ),
    "run-state": (
        "schema",
        "investigation",
        "contract_content_sha256",
        "phase",
        "digests",
        "counters",
        "ledger_head",
    ),
    "rules": ("schema", "tables", "claims"),
    "example": (
        "schema",
        "author",
        "documents",
        "copies_confirmed",
        "rule",
        "rests_on",
        "objections",
        "cases",
    ),
}

# Paths to required fields inside nested closed objects.
REQUIRED_NESTED: list[tuple[str, tuple[str | int, ...], str]] = [
    ("contract", ("budgets",), "max_objects"),
    ("contract", ("solver", "independent"), "command"),
    ("contract", ("promotion",), "min_coverage"),
    ("evidence", ("source",), "sha256"),
    ("audit-report", ("made_by", "actor"), "session_id"),
    ("audit-report", ("packs", 0), "sha256"),
    ("audit-report", ("frame",), "window"),
    ("ledger-event", ("actor",), "session_id"),
    ("attestation", ("actor",), "role"),
    ("data-sources", ("sources", 0, "last_reviewed"), "at"),
    ("run-state", ("counters",), "objects"),
    ("capability-manifest", ("limits",), "max_solver_calls"),
]

# Closed objects (additionalProperties false) at depth, to check unknown-field rejection.
CLOSED_NESTED: list[tuple[str, tuple[str | int, ...]]] = [
    ("contract", ("budgets",)),
    ("contract", ("solver", "independent")),
    ("evidence", ("source",)),
    ("audit-report", ("made_by", "actor")),
    ("audit-report", ("packs", 0)),
    ("audit-report", ("counts",)),
    ("manifest", ("sources", 0)),
    ("ledger-event", ("actor",)),
    ("run-state", ("ledger_head",)),
    ("capability-manifest", ("commands", 0)),
]

# (kind, path, bad value) where the value violates an enum or const.
BAD_ENUM_OR_CONST: list[tuple[str, tuple[str | int, ...], Any]] = [
    ("contract", ("mode",), "draft"),
    ("contract", ("solver", "engine"), "lean"),
    ("contract", ("solver", "independent", "engine"), "z3"),
    ("data-sources", ("sources", 0, "credentials", "type"), "password"),
    ("evidence", ("verdict",), "MAYBE"),
    ("evidence", ("subclaims", 0, "verdict"), "PASS"),
    ("evidence", ("derivation", "kind"), "python"),
    ("audit-report", ("made_by", "actor", "role"), "scaffolder"),
    ("audit-report", ("frame", "kind"), "exploratory"),
    ("audit-report", ("made_by", "package"), "other"),
    ("manifest", ("status",), "published"),
    ("ledger-event", ("status",), "pending"),
    ("ledger-event", ("actor", "role"), "human"),
    ("attestation", ("actor", "role"), "operator"),
    ("attestation", ("statements", 0), "human_approved"),
    ("capability-manifest", ("verdicts", 0), "MAYBE"),
    ("capability-manifest", ("modes", 0), "draft"),
    ("capability-manifest", ("commands", 0, "budgets"), ["max_time"]),
]

# (kind, path, value) where a number sits where the schema requires a string, an integer or a boolean.
WRONG_TYPE: list[tuple[str, tuple[str | int, ...], Any]] = [
    ("contract", ("version",), True),
    ("contract", ("question",), 1),
    ("evidence", ("reported", "count"), 5),
    ("evidence", ("recomputed", "count"), 5),
    ("evidence", ("subject", "grain", "day"), 1),
    ("audit-report", ("counts", "compatible"), "1"),
    ("ledger-event", ("seq",), "1"),
]

# (kind, path, value): a float where the schema requires an integer or count. 1.0 passes JSON Schema "integer",
# so only the float check in validate_instance rejects it.
FLOAT_OUTSIDE_EXTENSIONS: list[tuple[str, tuple[str | int, ...], Any]] = [
    ("contract", ("version",), 1.0),
    ("contract", ("solver", "timeout_seconds"), 30.0),
    ("contract", ("budgets", "max_objects"), 2.0),
    ("contract", ("promotion", "max_inconclusive"), 0.0),
    ("contract", ("question",), 1.5),
    ("contract", ("populations", 0, "description"), 2.5),
    ("evidence", ("contract", "version"), 1.0),
    ("evidence", ("reported", "count"), 2.0),
    ("audit-report", ("counts", "compatible"), 1.0),
    ("audit-report", ("inputs",), {"feed": 1.0}),
    ("ledger-event", ("seq",), 1.0),
    ("run-state", ("counters", "objects"), 3.0),
    ("capability-manifest", ("limits", "max_objects"), 0.0),
]

# Slugs: ^[a-z][a-z0-9-]{1,63}$, so 2 to 64 characters.
SLUG_CASES = [
    ("ab", True),
    ("a" * 64, True),
    ("w1-x", True),
    ("a", False),
    ("a" * 65, False),
    ("Widgets", False),
    ("1widgets", False),
    ("widgets_demo", False),
    ("widgets demo", False),
    ("", False),
]
KINDS_WITH_SLUG = ("contract", "evidence", "audit-report", "manifest", "ledger-event", "run-state")

# Canonical rationals: ^-?(0|[1-9][0-9]*)(/[1-9][0-9]*)?$, and "-0" rejected.
RATIONAL_CASES = [
    ("0", True),
    ("1", True),
    ("-3", True),
    ("-3/4", True),
    ("10/3", True),
    ("-0", False),
    ("01", False),
    ("+1", False),
    ("1.5", False),
    ("1e3", False),
    (" 1", False),
    ("1 ", False),
    ("1/0", False),
    ("1/-2", False),
    ("-0/3", False),
    ("1/", False),
    ("/2", False),
    ("1/2/3", False),
    ("", False),
]

TIMESTAMP_CASES = [
    ("2026-12-25T10:00:00Z", True),
    ("2026-12-25T10:00:00.000Z", False),
    ("2026-12-25T10:00:00+00:00", False),
    ("2026-12-25 10:00:00Z", False),
    ("2026-12-25T10:00Z", False),
    ("20261225T100000Z", False),
]

# Digest fields: lowercase hex, exactly 64 characters.
DIGEST_PATHS: list[tuple[str, tuple[str | int, ...]]] = [
    ("evidence", ("digest",)),
    ("audit-report", ("contract_content_sha256",)),
    ("manifest", ("claim_digest",)),
    ("ledger-event", ("prev_hash",)),
    ("attestation", ("subject_digest",)),
    ("run-state", ("digests", "contract")),
]
BAD_DIGESTS = ["a" * 63, "a" * 65, "A" * 64, "g" * 64, "", DIGEST_A + "\n"]

# Every kind whose instance sits under the schemas, paired with a path to one string field.
TRAILING_NEWLINE: list[tuple[str, tuple[str | int, ...], str]] = [
    ("contract", ("investigation",), INVESTIGATION + "\n"),
    ("contract", ("promotion", "min_coverage"), "2/3\n"),
    ("contract", ("regression", "golden_sha256"), DIGEST_A + "\n"),
    ("evidence", ("digest",), DIGEST_A + "\n"),
    ("audit-report", ("investigation",), INVESTIGATION + "\n"),
    ("manifest", ("claim_digest",), DIGEST_A + "\n"),
    ("ledger-event", ("at",), TIMESTAMP + "\n"),
    ("attestation", ("subject_digest",), DIGEST_A + "\n"),
    ("data-sources", ("sources", 0, "credentials", "ref"), "WIDGETS_FEED_TOKEN\n"),
    ("run-state", ("ledger_head", "hash"), DIGEST_A + "\n"),
]


def _assert_code(document: dict[str, Any], kind: str, code: str = "schema_invalid") -> None:
    with pytest.raises(BettongError) as info:
        validate_instance(kind, document)
    assert info.value.code == code
    assert BUILDERS[kind]()["schema"] in info.value.next_action


@pytest.mark.parametrize("kind", KINDS)
def test_schema_is_draft_2020_12_and_pins_its_kind(kind: str) -> None:
    schema = load_schema(kind)
    Draft202012Validator.check_schema(schema)
    version = {
        "manifest": 6,
        "audit-report": 7,
        "evidence": 6,
        "contract": 4,
        "rules": 2,
        "attestation": 3,
        "ledger-event": 2,
        "run-state": 2,
    }.get(kind, 1)
    assert schema["properties"]["schema"]["const"] == f"bettong.{kind}/{version}"


def test_kinds_are_the_spec_kinds() -> None:
    assert sorted(KINDS) == sorted(REQUIRED_TOP)
    assert len(KINDS) == 11


def test_unknown_kind_is_refused() -> None:
    with pytest.raises(BettongError) as info:
        validate_instance("nope", {})
    assert info.value.code == "unknown_schema"


@pytest.mark.parametrize("kind", KINDS)
def test_minimal_instance_passes(kind: str) -> None:
    validate_instance(kind, BUILDERS[kind]())


@pytest.mark.parametrize(
    ("kind", "field"),
    [(kind, field) for kind, fields in REQUIRED_TOP.items() for field in fields],
    ids=lambda value: str(value),
)
def test_missing_top_level_field_fails(kind: str, field: str) -> None:
    _assert_code(without(BUILDERS[kind](), (field,)), kind)


@pytest.mark.parametrize(("kind", "path", "field"), REQUIRED_NESTED, ids=lambda value: str(value))
def test_missing_nested_required_field_fails(kind: str, path: tuple[str | int, ...], field: str) -> None:
    _assert_code(without(BUILDERS[kind](), (*path, field)), kind)


@pytest.mark.parametrize("kind", KINDS)
def test_unknown_top_level_field_fails(kind: str) -> None:
    _assert_code(with_value(BUILDERS[kind](), ("unexpected",), "x"), kind)


@pytest.mark.parametrize(("kind", "path"), CLOSED_NESTED, ids=lambda value: str(value))
def test_unknown_nested_field_fails(kind: str, path: tuple[str | int, ...]) -> None:
    document = BUILDERS[kind]()
    node: Any = document
    for key in path:
        node = node[key]
    assert isinstance(node, dict)
    _assert_code(with_value(document, (*path, "unexpected"), 1), kind)


@pytest.mark.parametrize("kind", KINDS)
def test_wrong_schema_version_fails(kind: str) -> None:
    _assert_code(with_value(BUILDERS[kind](), ("schema",), f"bettong.{kind}/9"), kind)


@pytest.mark.parametrize(("kind", "path", "value"), BAD_ENUM_OR_CONST, ids=lambda value: str(value)[:40])
def test_bad_enum_or_const_fails(kind: str, path: tuple[str | int, ...], value: Any) -> None:
    _assert_code(with_value(BUILDERS[kind](), path, value), kind)


@pytest.mark.parametrize(("kind", "path", "value"), WRONG_TYPE, ids=lambda value: str(value)[:40])
def test_number_where_string_integer_or_boolean_required_fails(
    kind: str, path: tuple[str | int, ...], value: Any
) -> None:
    _assert_code(with_value(BUILDERS[kind](), path, value), kind)


@pytest.mark.parametrize(
    ("kind", "path", "value"), FLOAT_OUTSIDE_EXTENSIONS, ids=lambda value: str(value)[:40]
)
def test_float_outside_contract_extensions_fails(kind: str, path: tuple[str | int, ...], value: Any) -> None:
    _assert_code(with_value(BUILDERS[kind](), path, value), kind)


def test_float_inside_contract_extensions_is_allowed() -> None:
    extensions = {
        "x_lab": {"ratio": 0.5, "samples": [1.0, 2, "three"], "flag": True, "none": None},
        "x_other_2": "text",
    }
    validate_instance("contract", with_value(BUILDERS["contract"](), ("extensions",), extensions))


@pytest.mark.parametrize("key", ["lab", "x-lab", "X_lab", "x_", "x_lab.2"])
def test_contract_extension_key_must_match_pattern(key: str) -> None:
    _assert_code(with_value(BUILDERS["contract"](), ("extensions",), {key: 1}), "contract")


@pytest.mark.parametrize("field", ["subject", "result", "example"])
def test_draft_manifest_with_a_claim_fails(field: str) -> None:
    _assert_code(with_value(BUILDERS["manifest"](), (field,), "1/2 of the widgets"), "manifest")


def test_candidate_manifest_may_carry_claim_fields() -> None:
    manifest = claiming_manifest("candidate")
    for field in ("subject", "result", "example"):
        manifest = with_value(manifest, (field,), "claim text")
    validate_instance("manifest", manifest)


@pytest.mark.parametrize("status", ["attested", "promoted", "retired"])
@pytest.mark.parametrize(
    "attestation", [None, "not-a-digest", DIGEST_A.upper()], ids=["null", "text", "upper"]
)
def test_attested_or_promoted_without_digest_fails(status: str, attestation: str | None) -> None:
    manifest = claiming_manifest(status)
    _assert_code(with_value(manifest, ("attestation",), attestation), "manifest")


@pytest.mark.parametrize("status", ["attested", "promoted", "retired"])
def test_attested_or_promoted_with_digest_passes(status: str) -> None:
    manifest = claiming_manifest(status)
    validate_instance("manifest", with_value(manifest, ("attestation",), DIGEST_A))


@pytest.mark.parametrize("status", ["draft", "candidate", "preliminary"])
def test_unattested_statuses_accept_null_attestation(status: str) -> None:
    validate_instance("manifest", BUILDERS["manifest"]() if status == "draft" else claiming_manifest(status))


ERROR_OBJECT = {
    "code": "policy_denied",
    "message": "Synthetic refusal.",
    "next_action": "Fix it.",
    "retryable": False,
}


@pytest.mark.parametrize(
    ("status", "error", "valid"),
    [
        ("ok", None, True),
        ("ok", ERROR_OBJECT, False),
        ("blocked", None, False),
        ("failed", None, False),
        ("blocked", ERROR_OBJECT, True),
        ("failed", ERROR_OBJECT, True),
    ],
    ids=["ok-null", "ok-error", "blocked-null", "failed-null", "blocked-error", "failed-error"],
)
def test_ledger_status_must_pair_with_error(status: str, error: Any, valid: bool) -> None:
    event = with_value(BUILDERS["ledger-event"](), ("status",), status)
    event = with_value(event, ("error",), error)
    if valid:
        validate_instance("ledger-event", event)
    else:
        _assert_code(event, "ledger-event")


@pytest.mark.parametrize("field", ["code", "message", "next_action", "retryable"])
def test_ledger_error_object_needs_every_field(field: str) -> None:
    event = with_value(BUILDERS["ledger-event"](), ("status",), "blocked")
    event = with_value(event, ("error",), without(ERROR_OBJECT, (field,)))
    _assert_code(event, "ledger-event")


@pytest.mark.parametrize(("kind", "path", "value"), TRAILING_NEWLINE, ids=lambda value: repr(value)[:40])
def test_trailing_newline_does_not_bypass_pattern(kind: str, path: tuple[str | int, ...], value: str) -> None:
    _assert_code(with_value(BUILDERS[kind](), path, value), kind)


@pytest.mark.parametrize("bad", BAD_DIGESTS, ids=lambda value: repr(value)[:20])
@pytest.mark.parametrize(("kind", "path"), DIGEST_PATHS, ids=lambda value: str(value)[:30])
def test_digest_must_be_64_lowercase_hex(kind: str, path: tuple[str | int, ...], bad: str) -> None:
    _assert_code(with_value(BUILDERS[kind](), path, bad), kind)


def test_zero_digest_is_a_valid_first_prev_hash() -> None:
    validate_instance("ledger-event", with_value(BUILDERS["ledger-event"](), ("prev_hash",), ZERO_DIGEST))


@pytest.mark.parametrize(("value", "valid"), TIMESTAMP_CASES, ids=lambda value: repr(value)[:30])
def test_timestamp_pattern(value: str, valid: bool) -> None:
    event = with_value(BUILDERS["ledger-event"](), ("at",), value)
    if valid:
        validate_instance("ledger-event", event)
    else:
        _assert_code(event, "ledger-event")


@pytest.mark.parametrize(("value", "valid"), SLUG_CASES, ids=lambda value: repr(value)[:30])
@pytest.mark.parametrize("kind", KINDS_WITH_SLUG)
def test_investigation_slug_pattern(kind: str, value: str, valid: bool) -> None:
    document = with_value(BUILDERS[kind](), ("investigation",), value)
    if valid:
        validate_instance(kind, document)
    else:
        _assert_code(document, kind)


@pytest.mark.parametrize(("value", "valid"), RATIONAL_CASES, ids=lambda value: repr(value)[:30])
def test_rational_pattern_on_min_coverage(value: str, valid: bool) -> None:
    document = with_value(BUILDERS["contract"](), ("promotion", "min_coverage"), value)
    if valid:
        validate_instance("contract", document)
    else:
        _assert_code(document, "contract")


@pytest.mark.parametrize("value", ["ref with space", "https://feed.widgets.example/token", "TOKEN=abc"])
def test_credential_ref_is_a_name_not_a_value(value: str) -> None:
    document = with_value(BUILDERS["data-sources"](), ("sources", 0, "credentials", "ref"), value)
    _assert_code(document, "data-sources")


@pytest.mark.parametrize("value", ["feed one", "feed/one"])
def test_registry_source_id_fits_a_local_label(value: str) -> None:
    _assert_code(with_value(BUILDERS["data-sources"](), ("sources", 0, "id"), value), "data-sources")


def test_reported_and_recomputed_may_be_null_for_unavailable() -> None:
    record = BUILDERS["evidence"]()
    record = {**record, "reported": {"count": None}, "recomputed": {"count": None}}
    validate_instance("evidence", seal_record(record))


@pytest.mark.parametrize(
    ("kind", "path", "value"),
    [
        ("contract", ("investigation",), SECRET),
        ("contract", ("mode",), SECRET),
        ("evidence", ("verdict",), SECRET),
        ("ledger-event", ("at",), SECRET),
        ("data-sources", ("sources", 0, "credentials", "ref"), SECRET + " with space"),
        ("ledger-event", ("seq",), SECRET),
    ],
    ids=["slug", "enum", "verdict", "timestamp", "credential-ref", "type"],
)
def test_error_messages_do_not_echo_values(kind: str, path: tuple[str | int, ...], value: Any) -> None:
    with pytest.raises(BettongError) as info:
        validate_instance(kind, with_value(BUILDERS[kind](), path, value))
    assert SECRET not in info.value.message
    assert SECRET not in json.dumps(info.value.to_dict())


def test_error_messages_stay_bounded_for_many_problems() -> None:
    document = BUILDERS["contract"]()
    for index in range(30):
        document["populations"].append({"id": index, "description": 0.5, "predicate": "p"})
    with pytest.raises(BettongError) as info:
        validate_instance("contract", document)
    assert info.value.code == "schema_invalid"
    assert len(info.value.message) < 4000


def test_loaded_schema_is_not_changed_by_validation() -> None:
    before = json.dumps(load_schema("evidence"), sort_keys=True)
    validate_instance("evidence", BUILDERS["evidence"]())
    assert json.dumps(load_schema("evidence"), sort_keys=True) == before


BAD_ROWS: dict[str, Any] = {
    "no object": [],
    "table no list": {"t": {}},
    "row no object": {"t": ["row 1"]},
    "no ref": {"t": [{"source_sha256": DIGEST_A, "values": {}}]},
    "empty ref": {"t": [{"ref": "", "source_sha256": DIGEST_A, "values": {}}]},
    "short digest": {"t": [{"ref": "r", "source_sha256": "b" * 63, "values": {}}]},
    "digest with a newline": {"t": [{"ref": "r", "source_sha256": DIGEST_A + "\n", "values": {}}]},
    "value no text": {"t": [{"ref": "r", "source_sha256": DIGEST_A, "values": {"a": 1}}]},
    "float value": {"t": [{"ref": "r", "source_sha256": DIGEST_A, "values": {"a": 1.0}}]},
    "another key": {"t": [{"ref": "r", "source_sha256": DIGEST_A, "values": {}, "unit": "u"}]},
}


@pytest.mark.parametrize("rows", BAD_ROWS.values(), ids=list(BAD_ROWS))
def test_evidence_rows_are_refused(rows: Any) -> None:
    _assert_code(with_value(BUILDERS["evidence"](), ("rows",), rows), "evidence")


def test_evidence_rows_accept_tables_of_text_rows() -> None:
    row = {"ref": "r", "source_sha256": DIGEST_A, "values": {"a": ""}}
    rows = {"t": [row], "empty": []}
    validate_instance("evidence", seal_record({**BUILDERS["evidence"](), "rows": rows}))


@pytest.mark.parametrize(("length", "valid"), [(1000, True), (1001, False)], ids=["at-limit", "over-limit"])
def test_rational_length_is_capped_at_1000_characters(length: int, valid: bool) -> None:
    value = "1" * length
    document = with_value(BUILDERS["contract"](), ("promotion", "min_coverage"), value)
    if valid:
        validate_instance("contract", document)
    else:
        _assert_code(document, "contract")


@pytest.mark.parametrize(
    "expected",
    ["SAT", {}, {"": "SAT"}, {"unit": "MISSING"}],
    ids=["text", "no-unit", "empty-unit", "verdict"],
)
def test_regression_expected_maps_each_claim_to_the_verdicts_of_its_units(expected: Any) -> None:
    contract = with_value(BUILDERS["contract"](), ("regression", "expected"), {"count": expected})
    _assert_code(contract, "contract")


def test_rational_length_cap_applies_to_min_coverage() -> None:
    _assert_code(with_value(BUILDERS["contract"](), ("promotion", "min_coverage"), "1" * 1001), "contract")


@pytest.mark.parametrize(
    "path",
    [("solver", "timeout_seconds"), ("solver", "independent", "timeout_seconds")],
    ids=["solver", "independent"],
)
def test_timeout_seconds_must_be_positive(path: tuple[str | int, ...]) -> None:
    _assert_code(with_value(BUILDERS["contract"](), path, 0), "contract")
    validate_instance("contract", with_value(BUILDERS["contract"](), path, 1))


def _nested(depth: int, leaf: Any = 1) -> Any:
    node: Any = leaf
    for _ in range(depth):
        node = {"a": node}
    return node


def _nested_list(depth: int) -> Any:
    node: Any = []
    for _ in range(depth - 1):
        node = [node]
    return node


@pytest.mark.parametrize(
    ("kind", "path", "value"),
    [
        ("contract", ("unexpected",), _nested_list(3000)),
        ("contract", ("budgets",), _nested(3000)),
        ("ledger-event", ("inputs",), _nested(3000)),
        ("evidence", ("reported",), _nested(3000)),
    ],
    ids=["unknown-top-list", "budgets-dict", "ledger-inputs", "evidence-reported"],
)
def test_instance_nested_3000_deep_is_schema_invalid(
    kind: str, path: tuple[str | int, ...], value: Any
) -> None:
    _assert_code(with_value(BUILDERS[kind](), path, value), kind)


@pytest.mark.parametrize(("kind", "field"), [(k, f) for k, fs in REQUIRED_TOP.items() for f in fs])
def test_missing_field_message_names_only_that_field(kind: str, field: str) -> None:
    with pytest.raises(BettongError) as info:
        validate_instance(kind, without(BUILDERS[kind](), (field,)))
    assert re.findall(r"'([^']*)'", info.value.message) == [field]


@pytest.mark.parametrize("kind", KINDS)
def test_unexpected_key_message_names_key_but_not_value(kind: str) -> None:
    document = with_value(BUILDERS[kind](), ("zzkey",), SECRET)
    with pytest.raises(BettongError) as info:
        validate_instance(kind, document)
    assert "'zzkey'" in info.value.message
    assert SECRET not in info.value.message
    assert SECRET not in json.dumps(info.value.to_dict())


def _rules_document() -> dict[str, Any]:
    """Every part of a rules instance: the minimal builder has no table and no claim."""
    number = {"kind": "number", "meaning": "widgets", "missing": [""], "unit": "widgets", "whole": True}
    text = {"kind": "text", "meaning": "state", "missing": []}
    total = {"id": "totals", "role": "reported", "description": "d", "key": []}
    total["fields"] = [{"id": "n", **number}]
    bins = {"id": "bins", "role": "record", "description": "d", "key": ["id"], "row_unit": "bins"}
    bins["fields"] = [{"id": "id", **text}, {"id": "state", **text}, {"id": "n", **number}]
    where = [{"field": "bins.state", "keep": ["ok"]}, {"field": "bins.n", "present": True}]
    where.append({"field": "bins.n", "minus": "bins.n", "at_least": "0", "at_most": "1/2"})
    equation = {
        "left": [{"field": "totals.n", "times": [{"count": "bins"}]}],
        "is": "=",
        "right": [
            {"sum": "bins.n", "where": where, "weight": "bins.n"},
            {"mean": "bins.n"},
            {"constant": "1", "unit": "widgets", "times": [{"max": "bins.n"}]},
        ],
    }
    use = {"radius": {"constant": "0"}}
    reading = {"id": "r", "description": "d", "uses": {"totals.n": use}, "unknowns": {}}
    reading["equations"] = [equation]
    claim = {"id": "c", "description": "d", "population_id": "p", "check": "linear", "readings": [reading]}
    claim["expect"] = {"bins": {"count": 1}}
    lab = {"id": "l", "description": "d", "population_id": "p", "check": "lab", "fields": ["totals.n"]}
    return {"schema": "bettong.rules/2", "tables": [total, bins], "claims": [claim, lab]}


_READING = ("claims", 0, "readings", 0)
_LEFT = (*_READING, "equations", 0, "left", 0)
_RIGHT = (*_READING, "equations", 0, "right")

# (path, value) that the rules schema refuses; None removes the entry at path.
BAD_RULES: dict[str, tuple[tuple[str | int, ...], Any]] = {
    "record-table-without-row-unit": (("tables", 1, "row_unit"), None),
    "reported-table-with-row-unit": (("tables", 0, "row_unit"), "bins"),
    "number-field-without-unit": (("tables", 0, "fields", 0, "unit"), None),
    "text-field-with-unit": (("tables", 1, "fields", 0, "unit"), "widgets"),
    "linear-claim-without-expect": (("claims", 0, "expect"), None),
    "lab-claim-with-readings": (("claims", 0, "check"), "lab"),
    "lab-claim-without-fields": (("claims", 1, "fields"), None),
    "linear-claim-with-fields": (("claims", 0, "fields"), ["totals.n"]),
    "field-without-a-table": (("claims", 1, "fields"), ["n"]),
    "two-expectations": (("claims", 0, "expect", "bins", "unstated"), "why"),
    "negative-radius": ((*_READING, "uses", "totals.n", "radius", "constant"), "-1"),
    "count-with-unit": ((*_LEFT, "times", 0, "unit"), "bins"),
    "constant-without-unit": ((*_RIGHT, 2, "unit"), None),
    "unit-on-a-sum": ((*_RIGHT, 0, "unit"), "widgets"),
    "where-on-a-reported-field": ((*_LEFT, "where"), []),
    "weight-on-a-mean": ((*_RIGHT, 1, "weight"), "bins.n"),
    "weight-on-a-factor-max": ((*_RIGHT, 2, "times", 0, "weight"), "bins.n"),
    "present-with-keep": ((*_RIGHT, 0, "where", 1, "keep"), ["ok"]),
    "range-without-a-bound": ((*_RIGHT, 0, "where", 2), {"field": "bins.n", "minus": "bins.n"}),
    "range-with-keep": ((*_RIGHT, 0, "where", 2, "keep"), ["ok"]),
    "range-with-present": ((*_RIGHT, 0, "where", 2, "present"), True),
    "range-bound-as-a-number": ((*_RIGHT, 0, "where", 2, "at_least"), 0),
    "present-with-minus": ((*_RIGHT, 0, "where", 1, "minus"), "bins.n"),
    "keep-empty": ((*_RIGHT, 0, "where", 0, "keep"), []),
    "keep-absent": ((*_RIGHT, 0, "where", 0, "keep"), None),
    "factor-with-times": ((*_LEFT, "times", 0, "times"), []),
    "two-kinds-of-term": ((*_RIGHT, 1, "sum"), "bins.n"),
}


def test_a_full_rules_instance_passes() -> None:
    validate_instance("rules", _rules_document())


@pytest.mark.parametrize(("path", "value"), BAD_RULES.values(), ids=BAD_RULES)
def test_a_bad_rules_instance_fails(path: tuple[str | int, ...], value: Any) -> None:
    document = _rules_document()
    changed = without(document, path) if value is None else with_value(document, path, value)
    _assert_code(changed, "rules")


@pytest.mark.parametrize(("low", "valid"), [("-3/4", True), ("2.50", True), ("1e3", False), (2, False)])
def test_a_full_example_holds_its_numbers_as_text(low: object, valid: bool) -> None:
    side = {"value": "1", "low": low, "high": "3"}
    equation = {"left": side, "right": side, "unknowns": ["loss"]}
    file = {"name": "u1.csv", "sha256": DIGEST_A, "origin": "invented"}
    case = {"id": "one", "claim": "total", "unit_ref": "u1", "files": [file], "verdict": "SAT"}
    case |= {"rows": {"tank": [{"total": "1"}]}}
    case |= {"readings": {"plain": {"outcome": "fits", "equations": [equation]}}}
    document = with_value(BUILDERS["example"](), ("cases",), [case])
    if valid:
        validate_instance("example", document)
    else:
        _assert_code(document, "example")


@pytest.mark.parametrize(
    ("rests", "valid"),
    [
        ({"reading": [{"document": "guide", "place": "1"}], "equations": [], "unknowns": {}}, True),
        ({"reading": "not_found", "unknowns": {"loss": "not_found"}}, True),
        ({"reading": []}, False),
        ({"reading": "found"}, False),
        ({"equations": []}, False),
        ({"reading": [{"document": "guide"}]}, False),
    ],
)
def test_an_example_says_where_each_part_of_its_rule_rests(rests: object, valid: bool) -> None:
    document = with_value(BUILDERS["example"](), ("rests_on",), {"total": {"plain": rests}})
    if valid:
        validate_instance("example", document)
    else:
        _assert_code(document, "example")


@pytest.mark.parametrize(
    ("kind", "path", "value", "valid"),
    [
        ("contract", ("example",), {"none_because": "no manual"}, True),
        ("contract", ("example",), {"file": "example/example.json", "sha256": "0" * 64}, True),
        ("contract", ("example",), {"file": "example/example.json"}, False),
        ("contract", ("example",), {"none_because": "no manual", "file": "example.json"}, False),
        ("audit-report", ("example",), {"sha256": "0" * 64, "cases": 3, "refused": []}, True),
        ("audit-report", ("example",), {"sha256": "0" * 64, "session_id": "session-1"}, False),
        ("evidence", ("left_out",), ["as-published"], True),
        ("evidence", ("left_out",), ["as-published", "as-published"], False),
    ],
    ids=lambda value: str(value)[:40],
)
def test_documents_examples_and_dates(kind: str, path: tuple[str, ...], value: Any, valid: bool) -> None:
    document = BUILDERS[kind]()
    document[path[0]] = value
    if valid:
        validate_instance(kind, document)
    else:
        _assert_code(document, kind)


@pytest.mark.parametrize("files", [None, [], [{"path": "x.py"}], [{"path": "x.py", "sha256": "bad"}]])
def test_checker_files_are_a_nonempty_list_of_pins(files: Any) -> None:
    document = BUILDERS["contract"]()
    document["claims"][0]["checker_files"] = files
    _assert_code(document, "contract")


def test_only_a_lab_claim_has_checker_files() -> None:
    document = BUILDERS["contract"]()
    claim = document["claims"][0]
    claim["checker_files"] = [{"path": "x.py", "sha256": DIGEST_A}]
    validate_instance("contract", document)
    claim["check"] = "linear"
    _assert_code(document, "contract")


@pytest.mark.parametrize(("name", "value"), [("late", [""]), ("dropped", ["bad"]), ("with_late", "invalid")])
def test_reading_history_fields_are_checked(name: str, value: Any) -> None:
    document = BUILDERS["evidence"]()
    document[name] = value
    _assert_code(document, "evidence")


@pytest.mark.parametrize("kind", ["audit-report", "manifest"])
def test_a_headline_has_a_nonnegative_count_of_firm_contradictions(kind: str) -> None:
    document = claiming_manifest("candidate") if kind == "manifest" else BUILDERS[kind]()
    validate_instance(kind, document)
    document["headline"]["claims"]["count"]["firm"] = -1
    _assert_code(document, kind)


@pytest.mark.parametrize("kind", ["audit-report", "manifest"])
def test_history_refuses_negative_counts_and_unrecognised_categories(kind: str) -> None:
    document = claiming_manifest("candidate") if kind == "manifest" else BUILDERS[kind]()
    history = {
        "claims": {},
        "no_longer_expected": {"count": {"UNSAT": 1}},
        "changes": [],
        "change_counts": {},
    }
    document["headline"]["history"] = history
    validate_instance(kind, document)
    for entry in ({"UNSAT": -1}, {"other": 1}):
        history["no_longer_expected"]["count"] = entry
        _assert_code(document, kind)


@pytest.mark.parametrize("kind", ["audit-report", "manifest"])
@pytest.mark.parametrize("value", [4, -1, "5", True, None])
def test_disclosure_must_have_a_safe_integer_minimum(kind: str, value: Any) -> None:
    document = claiming_manifest("candidate") if kind == "manifest" else BUILDERS[kind]()
    document.update(
        restricted=True,
        restrictions=[{"sha256": DIGEST_A, "licence": "Synthetic licence", "disclosure": {"min_cell": 5}}],
    )
    validate_instance(kind, document)
    document["restrictions"][0]["disclosure"]["min_cell"] = value
    _assert_code(document, kind)


@pytest.mark.parametrize("kind", ["attestation", "manifest"])
@pytest.mark.parametrize("key,value", [("unsupported", 1), ("undecided", -1), ("our-reading", False)])
def test_review_counts_are_known_nonnegative_integers(kind: str, key: str, value: Any) -> None:
    document = claiming_manifest("candidate") if kind == "manifest" else BUILDERS[kind]()
    counts = document["finding_counts"] if kind == "attestation" else document["reviews"]["counts"]
    counts["rule-holds"] = 2
    validate_instance(kind, document)
    counts[key] = value
    _assert_code(document, kind)


@pytest.mark.parametrize(("field", "bad"), [("skill", ""), ("task", "unknown"), ("z3_available", "false")])
def test_reconciliation_discovery_fields(field: str, bad: str) -> None:
    document = reconciliation_manifest()
    validate_instance("capability-manifest", document)
    document[field] = bad
    _assert_code(document, "capability-manifest")


@pytest.mark.parametrize(("claim", "valid"), [("unit-rows", True), ("Not A Slug", False), (3, False)])
def test_a_table_may_name_the_claim_that_tested_it(claim: Any, valid: bool) -> None:
    number = {"id": "x", "kind": "number", "meaning": "x", "unit": "parcels", "whole": True, "missing": []}
    table = {"id": "joined", "role": "record", "description": "rows", "key": ["x"], "row_unit": "parcels"}
    table |= {"fields": [number], "tested_by": claim}
    claim_of = {"id": "total", "description": "total", "population_id": "p", "check": "lab"}
    document = {
        "schema": "bettong.rules/2",
        "tables": [table],
        "claims": [claim_of | {"fields": ["joined.x"]}],
    }
    if valid:
        validate_instance("rules", document)
    else:
        _assert_code(document, "rules")
