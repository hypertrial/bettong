"""Contracts and data-sources registries: cross-field rules, content hashing, drift and file loading.

Assertions use error codes only.
"""

import copy
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from instances import DIGEST_B, contract, data_sources, with_value

from bettong.contracts import (
    contract_content_sha256,
    load_contract,
    load_registry,
    validate_contract,
    validate_registry,
)
from bettong.errors import BettongError


def stamp(document: dict[str, Any]) -> dict[str, Any]:
    """Return document with its correct content_sha256 stamped on."""
    return with_value(document, ("content_sha256",), contract_content_sha256(document))


def _reverse_keys(node: Any) -> Any:
    if isinstance(node, dict):
        return {key: _reverse_keys(node[key]) for key in reversed(list(node))}
    if isinstance(node, list):
        return [_reverse_keys(item) for item in node]
    return node


def _independent(**fields: Any) -> dict[str, Any]:
    document = contract()
    for key, value in fields.items():
        document = with_value(document, ("solver", "independent", key), value)
    return document


def _assert_rejects(
    document: dict[str, Any], code: str, validator: Callable[..., None] = validate_contract
) -> None:
    with pytest.raises(BettongError) as info:
        validator(document)
    assert info.value.code == code
    assert info.value.next_action


def test_minimal_contract_is_valid() -> None:
    validate_contract(contract())


def test_content_hash_ignores_stamp_and_key_order() -> None:
    base = contract()
    digest = contract_content_sha256(base)
    assert contract_content_sha256(with_value(base, ("content_sha256",), DIGEST_B)) == digest
    assert contract_content_sha256(stamp(base)) == digest
    assert contract_content_sha256(_reverse_keys(base)) == digest


SEMANTIC_EDITS: list[tuple[tuple[str | int, ...], Any]] = [
    (("investigation",), "widgets-other"),
    (("question",), "A different question?"),
    (("version",), 2),
    (("mode",), "frozen"),
    (("populations", 0, "predicate"), "kind == 'gadget'"),
    (("claims", 0, "description"), "Another claim."),
    (("claims", 0, "population_id"), "other"),
    (("claims", 0, "fields"), ["published.count"]),
    (("tables", 0, "fields", 0, "missing"), ["", "-1"]),
    (("tables", 0, "description"), "Another table."),
    (("solver", "timeout_seconds"), 31),
    (("solver", "independent", "timeout_seconds"), 61),
    (("regression", "golden_sha256"), DIGEST_B),
    (("regression", "expected", "count"), "UNSAT"),
    (("budgets", "max_total_bytes"), 1),
    (("policy", "allowed_hosts"), ["other.widgets.example"]),
    (("policy", "publish"), False),
    (("promotion", "min_coverage"), "3/4"),
    (("publication", "csv_columns"), ["claim_id", "unit_ref", "extra"]),
    (("extensions", "x_lab"), {"note": "changed"}),
]


@pytest.mark.parametrize(("path", "value"), SEMANTIC_EDITS, ids=lambda value: str(value)[:40])
def test_content_hash_changes_on_every_semantic_edit(path: tuple[str | int, ...], value: Any) -> None:
    base = contract()
    edited = with_value(base, path, value)
    assert contract_content_sha256(edited) != contract_content_sha256(base)


def test_stale_stamp_is_drift_not_a_new_hash() -> None:
    sealed = stamp(contract())
    edited = with_value(sealed, ("question",), "Changed after stamping?")
    _assert_rejects(edited, "contract_drift")


@pytest.mark.parametrize(
    ("factory", "code"),
    [
        (lambda: with_value(contract(), ("content_sha256",), "0" * 64), "contract_drift"),
        (lambda: with_value(stamp(contract()), ("mode",), "frozen"), "contract_drift"),
        (lambda: with_value(contract(), ("mode",), "frozen"), "contract_unsealed"),
        (lambda: with_value(contract(), ("mode",), "prospective"), "contract_unsealed"),
    ],
    ids=["wrong-stamp", "mode-changed-after-stamp", "frozen-unsealed", "prospective-unsealed"],
)
def test_drift_and_unsealed_frozen_contracts_are_refused(
    factory: Callable[[], dict[str, Any]], code: str
) -> None:
    _assert_rejects(factory(), code)


@pytest.mark.parametrize("mode", ["frozen", "prospective"])
def test_correctly_stamped_frozen_or_prospective_contract_is_valid(mode: str) -> None:
    validate_contract(stamp(with_value(contract(), ("mode",), mode)))


@pytest.mark.parametrize(
    ("path", "value"), [(("question",), "\ud800"), (("extensions",), {"x_lab": float("nan")})]
)
@pytest.mark.parametrize("mode", ["exploratory", "frozen"])
def test_contract_without_a_canonical_form_is_refused(
    mode: str, path: tuple[str | int, ...], value: Any
) -> None:
    document = with_value(with_value(contract(), ("mode",), mode), path, value)
    with pytest.raises(BettongError) as error:
        validate_contract(document)
    assert error.value.code == "not_canonical"


def test_exploratory_contract_may_be_unsealed_or_stamped() -> None:
    validate_contract(contract())
    validate_contract(stamp(contract()))


@pytest.mark.parametrize(
    ("path", "value"),
    [
        (("claims", 0, "population_id"), "no-such-population"),
        (("regression", "expected"), {"no-such-claim": {"unit": "SAT"}}),
    ],
    ids=["claim-population", "regression-claim"],
)
def test_dangling_reference_is_refused(path: tuple[str | int, ...], value: Any) -> None:
    _assert_rejects(with_value(contract(), path, value), "contract_invalid")


def _with_second_claim(document: dict[str, Any]) -> dict[str, Any]:
    claims = [*document["claims"], {**document["claims"][0], "id": "rate", "description": "Rate."}]
    return with_value(document, ("claims",), claims)


@pytest.mark.parametrize("mode", ["frozen", "prospective"])
def test_a_sealed_contract_must_name_every_claim_in_regression_expected(mode: str) -> None:
    _assert_rejects(with_value(_with_second_claim(contract()), ("mode",), mode), "contract_invalid")


def test_an_exploratory_contract_may_leave_a_claim_out_of_regression_expected() -> None:
    validate_contract(_with_second_claim(contract()))


def test_a_sealed_contract_that_names_every_claim_is_valid() -> None:
    document = with_value(
        _with_second_claim(contract()),
        ("regression", "expected"),
        {"count": {"unit": "SAT"}, "rate": {"unit": "SAT"}},
    )
    validate_contract(stamp(with_value(document, ("mode",), "frozen")))


@pytest.mark.parametrize(
    ("section", "code"),
    [("populations", "contract_invalid"), ("claims", "rules_invalid"), ("tables", "rules_invalid")],
)
def test_duplicate_id_within_a_section_is_refused(section: str, code: str) -> None:
    document = contract()
    duplicated = [*document[section], copy.deepcopy(document[section][0])]
    _assert_rejects(with_value(document, (section,), duplicated), code)


@pytest.mark.parametrize(
    ("fields", "code"),
    [
        ({"required": True, "engine": "none", "command": []}, "contract_invalid"),
        ({"required": False, "engine": "none", "command": []}, None),
        ({"required": False, "engine": "lean", "command": []}, "contract_invalid"),
        ({"engine": "lean", "command": ["redecider", "--stdin"]}, "contract_invalid"),
        ({"engine": "none", "command": ["redecider"]}, "contract_invalid"),
        ({"engine": "lean", "command": ["redecider"], "command_sha256": DIGEST_B}, None),
        ({"engine": "lean", "command": ["redecider"], "command_sha256": "0" * 63}, "schema_invalid"),
        ({"engine": "second-implementation"}, "schema_invalid"),
        ({"engine": "both"}, "schema_invalid"),
    ],
    ids=[
        "required-none",
        "optional-none",
        "lean-no-command",
        "lean-unpinned",
        "command-unpinned",
        "lean-pinned",
        "short-hash",
        "second-implementation",
        "both",
    ],
)
def test_independent_engine_rules(fields: dict[str, Any], code: str | None) -> None:
    document = _independent(**fields)
    if code is None:
        validate_contract(document)
    else:
        _assert_rejects(document, code)


def _program(*paths: str) -> dict[str, Any]:
    files = [{"path": path, "sha256": DIGEST_B} for path in paths]
    return {"command": ["python3", *paths], "files": files, "timeout_seconds": 5}


@pytest.mark.parametrize(
    ("second_reader", "code"),
    [
        (_program("second.py", "lib/read.py"), None),
        ({"none_because": "no second format is known"}, None),
        (_program("/second.py"), "contract_invalid"),
        (_program("lib/./read.py"), "contract_invalid"),
        (_program("second.py", "SECOND.py"), "contract_invalid"),
        (_program(), "schema_invalid"),
        ({**_program("second.py"), "command": []}, "schema_invalid"),
        ({**_program("second.py"), "timeout_seconds": 0}, "schema_invalid"),
        ({**_program("second.py"), "none_because": "both at once"}, "schema_invalid"),
        ({"none_because": ""}, "schema_invalid"),
        ({}, "schema_invalid"),
    ],
    ids=[
        "program",
        "none",
        "absolute",
        "dot",
        "twice",
        "no-files",
        "no-command",
        "no-time",
        "both",
        "empty-reason",
        "empty",
    ],
)
def test_second_reader_rules(second_reader: dict[str, Any], code: str | None) -> None:
    document = with_value(contract(), ("second_reader",), second_reader)
    if code is None:
        validate_contract(document)
    else:
        _assert_rejects(document, code)


@pytest.mark.parametrize("mode", ["frozen", "prospective"])
def test_only_an_exploratory_contract_may_have_no_second_reader(mode: str) -> None:
    document = with_value(contract(), ("mode",), mode)
    validate_contract(stamp(document))
    document = with_value(document, ("second_reader",), {"none_because": "too much work"})
    _assert_rejects(stamp(document), "contract_invalid")


@pytest.mark.parametrize(
    ("value", "valid"),
    [("0", True), ("1", True), ("2/3", True), ("5/4", False), ("3/2", False), ("-1/2", False)],
    ids=["zero", "one", "two-thirds", "above-one", "three-halves", "negative"],
)
def test_min_coverage_is_between_zero_and_one(value: str, valid: bool) -> None:
    document = with_value(contract(), ("promotion", "min_coverage"), value)
    if valid:
        validate_contract(document)
    else:
        _assert_rejects(document, "contract_invalid")


@pytest.mark.parametrize(
    ("path", "value", "code"),
    [
        (("claims", 0, "fields"), ["published.count", "records.colour"], "rules_invalid"),
        (("claims", 0, "fields"), ["published.count", "published.count"], "rules_invalid"),
        (("claims", 0, "fields"), ["records.kind"], "rules_invalid"),
        (("claims", 0, "fields"), ["published.count"], "rules_invalid"),
        (("claims", 0, "check"), "linear", "schema_invalid"),
        (("tables", 0, "role"), "published", "schema_invalid"),
    ],
    ids=["unknown-field", "field-twice", "no-reported-number", "unused-table", "linear-with-fields", "role"],
)
def test_the_tables_and_claims_are_checked_as_rules(
    path: tuple[str | int, ...], value: Any, code: str
) -> None:
    _assert_rejects(with_value(contract(), path, value), code)


@pytest.mark.parametrize(
    ("column", "valid"),
    [
        ("reported.published.count", True),
        ("recomputed.anything", True),
        ("reported.records.kind", False),
        ("reported.count", False),
        ("reported.published.odd", False),
    ],
)
def test_a_reported_column_is_a_reported_field_that_a_claim_uses(column: str, valid: bool) -> None:
    document = with_value(contract(), ("publication", "csv_columns"), ["claim_id", "unit_ref", column])
    if valid:
        validate_contract(document)
    else:
        _assert_rejects(document, "contract_invalid")


def test_registry_minimal_instance_is_valid() -> None:
    validate_registry(data_sources())


def test_registry_with_distinct_ids_is_valid() -> None:
    source = data_sources()["sources"][0]
    registry = {**data_sources(), "sources": [source, {**source, "id": "other-feed"}]}
    validate_registry(registry)


def test_registry_duplicate_source_ids_are_refused() -> None:
    source = data_sources()["sources"][0]
    registry = {**data_sources(), "sources": [source, copy.deepcopy(source)]}
    _assert_rejects(registry, "registry_invalid", validate_registry)


def test_registry_schema_problem_is_schema_invalid() -> None:
    registry = with_value(data_sources(), ("sources", 0, "credentials", "type"), "password")
    _assert_rejects(registry, "schema_invalid", validate_registry)


def _write(path: Path, text: str) -> Path:
    path.write_text(text, encoding="utf-8")
    return path


def test_load_contract_round_trips_a_valid_file(tmp_path: Path) -> None:
    path = _write(tmp_path / "contract.json", json.dumps(contract()))
    assert load_contract(path) == contract()


def test_load_registry_round_trips_a_valid_file(tmp_path: Path) -> None:
    path = _write(tmp_path / "registry.json", json.dumps(data_sources()))
    assert load_registry(path) == data_sources()


def test_load_contract_missing_file_is_precondition_error(tmp_path: Path) -> None:
    with pytest.raises(BettongError) as info:
        load_contract(tmp_path / "absent.json")
    assert info.value.code == "file_missing"


_CONTRACT_TEXT = json.dumps(contract())
_REGISTRY_TEXT = json.dumps(data_sources())


@pytest.mark.parametrize(
    ("text", "loader"),
    [
        (
            _CONTRACT_TEXT.replace('"question": ', '"question": "Shadowed?", "question": ', 1),
            load_contract,
        ),
        (
            _CONTRACT_TEXT.replace('"budgets": {', '"budgets": {"max_objects": 0, ', 1),
            load_contract,
        ),
        (
            _CONTRACT_TEXT.replace('"solver": {', '"solver": {"engine": "z3", ', 1),
            load_contract,
        ),
        (
            _REGISTRY_TEXT.replace(
                '"schema": "bettong.data-sources/1"', '"schema": "bettong.data-sources/1", "schema": "x"', 1
            ),
            load_registry,
        ),
        (
            _REGISTRY_TEXT.replace('"credentials": {', '"credentials": {"type": "none", ', 1),
            load_registry,
        ),
    ],
    ids=["contract-top", "contract-budgets", "contract-solver", "registry-top", "registry-credentials"],
)
def test_duplicate_json_keys_in_a_file_are_refused(
    tmp_path: Path, text: str, loader: Callable[[Path], Any]
) -> None:
    path = _write(tmp_path / "doc.json", text)
    with pytest.raises(BettongError) as info:
        loader(path)
    assert info.value.code == "invalid_json"


@pytest.mark.parametrize(
    "command",
    [
        ["python3"],
        ["python3", "other.py"],
        ["python3", "second.py", "/opt/read.py"],
        ["python3", "second.py", "--with=/opt/read.py"],
        ["python3", "second.py", "../read.py"],
        ["second.py", "../read.py"],
        ["python3", "-c", "import read", "second.py"],
        ["python3", "-cimport read", "second.py"],
        ["python3", "-Bc", "import read", "second.py"],
        ["python3", "-m", "read", "second.py"],
        ["python3", "-S", "second.py"],
    ],
    ids=[
        "no file",
        "another file",
        "absolute",
        "absolute value",
        "parent",
        "parent after the file",
        "inline",
        "glued",
        "bundled",
        "module",
        "any option",
    ],
)
def test_the_second_readers_command_runs_its_listed_files(command: list[str]) -> None:
    program = {**_program("second.py"), "command": command}
    _assert_rejects(with_value(contract(), ["second_reader"], program), "contract_invalid")


def test_the_second_readers_program_may_be_an_absolute_path_to_an_interpreter() -> None:
    program = {**_program("second.py"), "command": ["/usr/bin/python3", "second.py"]}
    validate_contract(with_value(contract(), ["second_reader"], program))
