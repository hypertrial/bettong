"""Validate the optimized accept path against the unmodified JSON Schema interpreter."""

from copy import deepcopy

from instances import evidence
from jsonschema import Draft202012Validator

from bettong.schemas import load_schema
from bettong.schemas._evidence import compile_evidence


def paths(value):
    if isinstance(value, dict | list):
        for key in value if isinstance(value, dict) else range(len(value)):
            yield (key,)
            for sub in paths(value[key]):
                yield (key, *sub)


def test_evidence_validation_preserves_every_nested_check():
    schema = load_schema("evidence")
    compiled = compile_evidence(schema)
    reference = Draft202012Validator(schema)
    record = evidence()
    record.update(
        late=["late"],
        dropped=["a" * 64],
        left_out=["other"],
        assumptions=["assumed"],
        rows={"t": [{"ref": "r", "source_sha256": "0" * 64, "values": {"v": "0"}}]},
        subclaims=[{"id": "a", "verdict": "UNKNOWN", "detail": ""}],
    )
    assert compiled is not None and compiled(record) and reference.is_valid(record)
    for path in paths(record):
        changed = deepcopy(record)
        parent = changed
        for key in path[:-1]:
            parent = parent[key]
        for replacement in (None, False, 0, -1, 1, "", "x", "a" * 64 + "\n", {}, [], ["a", "a"]):
            parent[path[-1]] = replacement
            assert compiled(changed) == reference.is_valid(changed), (path, replacement)
        del parent[path[-1]]
        assert compiled(changed) == reference.is_valid(changed), path
    record["contract"]["version"] = 1.0
    assert not compiled(record)


def test_unsupported_schema_changes_disable_acceleration():
    schema = deepcopy(load_schema("evidence"))
    schema["properties"]["subject"]["maxProperties"] = 1
    assert compile_evidence(schema) is None
