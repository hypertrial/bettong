"""Semantic comparisons of pinned freezes never disclose declaration values."""

import copy
import json
from pathlib import Path

import pytest

from bettong import reconcile, reconcile_handoff
from bettong.canonical import digest_of, file_sha256
from bettong.errors import ValidationError
from bettong.reconcile_declaration import diff


@pytest.fixture
def freeze(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    Path("rows.csv").write_text("group,id,amount\nA,01,4\n")
    Path("totals.csv").write_text("group,total\nA,4\n")
    spec = {
        "records": "rows.csv",
        "reports": "totals.csv",
        "groups": ["A"],
        "ids": ["01"],
        "basis": "One item.",
    }
    Path("reconcile.json").write_text(json.dumps(spec))
    checker = Path(__file__)
    monkeypatch.setattr(reconcile, "_environment", lambda: ({"checker": file_sha256(checker)}, checker))
    return reconcile_handoff._resolve(False)[1]


def compare(left, right):
    return diff(left, right, left_pin=digest_of(left), right_pin=digest_of(right))


def repin(document):
    hashes = [digest_of(binding) for binding in document["bindings"]]
    declaration = document["declaration"]
    document["plan"] = (
        digest_of({"schema": "bettong.suite-plan/1", "manifest": declaration, "plans": hashes})
        if declaration.get("profile") == "suite"
        else hashes[0]
    )


def test_identical_and_formatting(freeze):
    equivalent = json.loads(json.dumps(freeze, indent=3, sort_keys=True))
    result = compare(freeze, equivalent)
    assert not result["changed"] and result["affected_jobs"] == []


def test_sources_environment_and_rules_are_independent(freeze):
    other = copy.deepcopy(freeze)
    binding = other["bindings"][0]
    binding["sources"]["records"] = "f" * 64
    binding["content"]["records"] = "f" * 64
    binding["environment"]["checker"] = "e" * 64
    binding["rules"] = {"changed": "private-value"}
    repin(other)
    result = compare(freeze, other)
    assert result["categories"] == ["environment", "rules", "source"]
    assert result["affected_jobs"] == [
        {"job": 0, "categories": result["categories"], "affected_obligations": "all"}
    ]
    assert "private-value" not in json.dumps(result)
    assert "new version and freeze" in result["required_revalidation"]


def test_invalid_pins_and_binding_fail_closed(freeze):
    with pytest.raises(ValidationError):
        diff(freeze, freeze)
    with pytest.raises(ValidationError):
        diff(freeze, freeze, left_pin="f" * 64, right_pin=digest_of(freeze))
    bad = copy.deepcopy(freeze)
    bad["bindings"][0]["spec"]["ids"] = ["02"]
    repin(bad)
    with pytest.raises(ValidationError):
        compare(freeze, bad)
    bad = copy.deepcopy(freeze)
    bad["plan"] = "f" * 64
    with pytest.raises(ValidationError):
        compare(freeze, bad)


def test_suite_marks_only_changed_job(freeze):
    spec = freeze["declaration"]
    declaration = {"profile": "suite", "jobs": [{"dir": "one", "spec": spec}, {"dir": "two", "spec": spec}]}
    suite = {
        "schema": freeze["schema"],
        "declaration": declaration,
        "bindings": [copy.deepcopy(freeze["bindings"][0]) for _ in range(2)],
    }
    repin(suite)
    other = copy.deepcopy(suite)
    other["bindings"][1]["sources"]["reports"] = "f" * 64
    other["bindings"][1]["content"]["reports"] = "f" * 64
    repin(other)
    assert compare(suite, other)["affected_jobs"] == [
        {"job": 1, "categories": ["source"], "affected_obligations": "all"}
    ]


def test_mixed_suite_comparison_and_population(freeze):
    from bettong.reconcile_guide import starter

    census = starter()["census"]
    spec = freeze["declaration"]
    declaration = {
        "profile": "suite",
        "jobs": [{"dir": "one", "spec": spec}, {"dir": "two", "spec": census}],
    }
    census_binding = {
        "schema": "bettong.threshold-census-plan/1",
        "spec": copy.deepcopy(census),
        "proof_policy": "check every decisive result",
        "source": "a" * 64,
        "control": "b" * 64,
        "environment": copy.deepcopy(freeze["bindings"][0]["environment"]),
        "rules": "closed UTC interval",
    }
    suite = {
        "schema": freeze["schema"],
        "declaration": declaration,
        "bindings": [copy.deepcopy(freeze["bindings"][0]), census_binding],
    }
    repin(suite)
    other = copy.deepcopy(suite)
    other["declaration"]["jobs"][0]["spec"]["ids"] = ["02"]
    other["bindings"][0]["spec"]["ids"] = ["02"]
    other["bindings"][1]["control"] = "c" * 64
    repin(other)
    result = compare(suite, other)
    assert result["categories"] == ["membership", "source"]
    assert [item["job"] for item in result["affected_jobs"]] == [0, 1]


def test_resealed_malformed_source_pin_is_rejected(freeze):
    bad = copy.deepcopy(freeze)
    bad["bindings"][0]["sources"]["records"] = "not-a-digest"
    repin(bad)
    with pytest.raises(ValidationError) as caught:
        compare(freeze, bad)
    assert caught.value.code == "reconciliation_mismatch"


def test_native_revision_and_mixed_suite_freeze(freeze):
    Path("original.py").write_text("original\n")
    Path("restored.py").write_text("original\n")
    editions = {"source": "source.csv", "proposed": "proposed.csv", "repaired": "repaired.csv"}
    for name in editions.values():
        Path(name).write_text("id,value\nA,1\n")
    spec = {
        "profile": "keyed-revision",
        "basis": "Exact values",
        "ids": ["A"],
        "key": "id",
        "value": "value",
        "original": "original.py",
        "restored": "restored.py",
        "original_sha256": file_sha256(Path("original.py")),
        "denied_edit": "Edit denied",
        "editions": [editions],
    }
    Path("reconcile.json").write_text(json.dumps(spec))
    revision = reconcile_handoff._resolve(False)[1]
    assert not compare(revision, revision)["changed"]
    for mutation in ("empty", "extra", "restored", "original"):
        bad = copy.deepcopy(revision)
        binding = bad["bindings"][0]
        if mutation == "empty":
            binding["sources"] = {}
        elif mutation == "extra":
            binding["sources"]["extra.csv"] = "f" * 64
        else:
            binding[mutation] = "f" * 64
        repin(bad)
        with pytest.raises(ValidationError) as caught:
            compare(revision, bad)
        assert caught.value.code == "reconciliation_mismatch"
    table_spec = freeze["declaration"]
    for folder, names in (
        ("one", ["rows.csv", "totals.csv"]),
        ("two", list(editions.values()) + ["original.py", "restored.py"]),
    ):
        Path(folder).mkdir()
        for name in names:
            (Path(folder) / name).write_bytes(Path(name).read_bytes())
    suite = {"profile": "suite", "jobs": [{"dir": "one", "spec": table_spec}, {"dir": "two", "spec": spec}]}
    Path("reconcile.json").write_text(json.dumps(suite))
    mixed = reconcile_handoff._resolve(False)[1]
    assert not compare(mixed, mixed)["changed"]


def test_resealed_uncompressed_content_mismatch_rejected(freeze):
    bad = copy.deepcopy(freeze)
    bad["bindings"][0]["content"]["records"] = "f" * 64
    repin(bad)
    with pytest.raises(ValidationError) as caught:
        compare(freeze, bad)
    assert caught.value.code == "reconciliation_mismatch"
