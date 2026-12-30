"""Declaration tools operate without reading outcomes."""

import copy

import pytest
from jsonschema import Draft202012Validator

from bettong.canonical import digest_of
from bettong.errors import ValidationError
from bettong.reconcile_declaration import diff, expand, inspect_metadata, schema, validate
from bettong.reconcile_guide import starter


def table():
    return {
        "records": "rows.csv",
        "reports": "totals.csv",
        "groups": ["A"],
        "ids": ["01"],
        "basis": "One integer per item.",
    }


def test_existing_starters_validate():
    examples = starter()
    for key in ("suite", "balance", "census"):
        spec = examples[key]
        assert validate(spec)["valid"]
        Draft202012Validator(schema(spec["profile"])).validate(spec)
    assert validate(table())["profile"] == "tables"


@pytest.mark.parametrize(
    ("change", "code"),
    [
        ({"claim": "secret-invalid"}, "declaration_invalid_claim"),
        ({"ids": [1]}, "declaration_invalid_ids"),
        ({"secret-key": "secret-value"}, "declaration_unknown_field"),
    ],
)
def test_safe_diagnostics(change, code):
    with pytest.raises(ValidationError) as caught:
        validate(table() | change)
    assert caught.value.code == code
    assert "secret" not in str(caught.value.to_dict())


def test_template_pin_and_declared_overrides():
    template = {"schema": "bettong.declaration-template/1", "declaration": table(), "overrides": ["records"]}
    result = expand(template, digest_of(template), {"records": "other.csv"})
    assert result["declaration"] == table() | {"records": "other.csv"}
    assert template["declaration"] == table()
    for pin, overrides in [("bad", {}), (digest_of(template), {"basis": "changed"})]:
        with pytest.raises(ValidationError):
            expand(template, pin, overrides)


def test_inspection_is_bounded_and_does_not_return_rows(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "rows.csv").write_text("id,amount\n01,secret\n", encoding="utf-8")
    result = inspect_metadata("rows.csv")
    assert result["headers"] == ["id", "amount"]
    assert "secret" not in str(result)
    with pytest.raises(ValidationError):
        inspect_metadata("/tmp/rows.csv")


def test_diff_classifies_and_ignores_mapping_order():
    left = table()
    right = copy.deepcopy(left)
    assert not diff(left, right)["changed"]
    right["ids"] = ["02"]
    assert diff(left, right)["categories"] == ["membership"]
    assert diff(left, right)["affected_obligations"] == "all"


def test_nested_schema_and_suite_diagnostics():
    examples = starter()
    nested = copy.deepcopy(examples["balance"])
    nested["mapping"]["hostile-field"] = "secret"
    with pytest.raises(ValidationError) as caught:
        validate(nested)
    assert caught.value.code == "declaration_unknown_field"
    assert "hostile" not in str(caught.value.to_dict())
    suite = copy.deepcopy(examples["suite"])
    suite["jobs"][0]["spec"]["claim"] = "bad"
    with pytest.raises(ValidationError) as caught:
        validate(suite)
    assert caught.value.code == "declaration_invalid_claim"
    assert caught.value.to_dict()["job_index"] == 0
    assert caught.value.to_dict()["field"] == "claim"


def test_census_and_revision_reject_invalid_fields():
    census = copy.deepcopy(starter()["census"])
    census["threshold"] = "not-a-number"
    with pytest.raises(ValidationError):
        validate(census)
    revision = copy.deepcopy(starter()["revision"])
    revision["original_sha256"] = "a" * 64
    validate(revision)
    revision["editions"][0]["surprise"] = "secret"
    with pytest.raises(ValidationError) as caught:
        validate(revision)
    assert caught.value.code == "declaration_unknown_field"


def test_jsonl_gzip_and_parquet_metadata(tmp_path, monkeypatch):
    import gzip

    from test_reconcile_parquet import export

    monkeypatch.chdir(tmp_path)
    (tmp_path / "rows.jsonl.gz").write_bytes(gzip.compress(b'{"id":"secret"}\n{"amount":2}\n'))
    result = inspect_metadata("rows.jsonl.gz")
    assert result["format"] == "jsonl"
    assert "secret" not in str(result)
    assert any(item.get("missing") for item in result["structure"]["paths"])
    (tmp_path / "rows.parquet").write_bytes(export(["id", "amount"], [["secret", "5"]]))
    result = inspect_metadata("rows.parquet")
    assert [col["name"] for col in result["columns"]] == ["id", "amount"]
    assert "secret" not in str(result)


def test_xlsx_metadata(tmp_path, monkeypatch):
    import zipfile

    from test_reconcile_sheet import workbook

    monkeypatch.chdir(tmp_path)
    with zipfile.ZipFile("rows.xlsx", "w", compression=zipfile.ZIP_STORED) as archive:
        for name, contents in workbook().items():
            archive.writestr(name, contents)
    result = inspect_metadata("rows.xlsx")
    assert result["sheets"] == ["Widgets"]
    assert "Blue" not in str(result)


def test_diff_defaults_and_nested_units():
    left = table()
    right = table() | {"claim": "sum", "delimiter": ",", "paths": {}}
    assert diff(left, right)["changed"] is False
    balance = copy.deepcopy(starter()["balance"])
    changed = copy.deepcopy(balance)
    changed["mapping"]["unit_field"] = "unit"
    changed["mapping"]["unit_value"] = "widgets"
    assert diff(balance, changed)["categories"] == ["units"]


def test_refuses_unsafe_input_and_oversized_expansion(tmp_path, monkeypatch):
    import gzip

    monkeypatch.chdir(tmp_path)
    (tmp_path / "rows.csv.gz").write_bytes(gzip.compress(b"x" * (2 << 20)))
    with pytest.raises(ValidationError):
        inspect_metadata("rows.csv.gz")
    (tmp_path / "target.csv").write_text("x\nsecret\n", encoding="utf-8")
    (tmp_path / "link.csv").symlink_to(tmp_path / "target.csv")
    with pytest.raises(ValidationError):
        inspect_metadata("link.csv")
    with pytest.raises(ValidationError) as caught:
        inspect_metadata("unsafe/path.csv")
    assert caught.value.code == "declaration_invalid_path"
    assert "basename" in caught.value.next_action


def test_zip_metadata_and_malformed_archive(tmp_path, monkeypatch):
    import zipfile

    monkeypatch.chdir(tmp_path)
    with zipfile.ZipFile("rows.zip", "w", compression=zipfile.ZIP_STORED) as archive:
        archive.writestr("rows.csv", "id\nsecret\n")
    assert inspect_metadata("rows.zip")["members"] == ["rows.csv"]
    (tmp_path / "bad.zip").write_bytes(b"not an archive")
    with pytest.raises(ValidationError):
        inspect_metadata("bad.zip")


def test_balance_schema_population_source_and_units():
    good = copy.deepcopy(starter()["balance"])
    contract = Draft202012Validator(schema("nested-balance"))
    assert contract.is_valid(good)
    without = copy.deepcopy(good)
    without.pop("parents")
    assert not contract.is_valid(without)
    both = copy.deepcopy(good)
    both["document_groups"] = ["A"]
    assert not contract.is_valid(both)
    invalid = copy.deepcopy(good)
    invalid["source"] = "rows.csv"
    assert not contract.is_valid(invalid)
    invalid = copy.deepcopy(good)
    invalid["mapping"]["unit_field"] = "unit"
    assert not contract.is_valid(invalid)
    multi = copy.deepcopy(good)
    multi.pop("parents")
    multi["source"] = ["first.json", "second.json"]
    multi["document_groups"] = ["A"]
    assert contract.is_valid(multi)
    assert validate(multi)["valid"]
    multi["source"] = "first.json"
    assert not contract.is_valid(multi)


def test_census_revision_schema_and_identifier():
    census = copy.deepcopy(starter()["census"])
    contract = Draft202012Validator(schema("threshold-census"))
    assert contract.is_valid(census)
    census["control"] = "control.csv"
    assert not contract.is_valid(census)
    revision = copy.deepcopy(starter()["revision"])
    revision["original_sha256"] = "a" * 64
    contract = Draft202012Validator(schema("keyed-revision"))
    assert contract.is_valid(revision)
    revision["editions"] *= 9
    assert not contract.is_valid(revision)
    for profile in ("tables", "suite", "nested-balance", "threshold-census", "keyed-revision"):
        assert schema(profile)["$id"] == f"urn:bettong:declaration:{profile}:1"


def test_private_template_materialization_does_not_replace(tmp_path, monkeypatch, capsys):
    import json

    from bettong.cli import main

    monkeypatch.chdir(tmp_path)
    template = {"schema": "bettong.declaration-template/1", "declaration": table(), "overrides": ["records"]}
    (tmp_path / "template.json").write_text(json.dumps(template))
    (tmp_path / "options.json").write_text('{"records":"new.csv"}')
    args = ["prepare", "--template", "template.json", digest_of(template), "options.json", "--write"]
    assert main(args) == 0
    data = json.loads(capsys.readouterr().out)["data"]
    spec = table() | {"records": "new.csv"}
    assert data["declaration"] == digest_of(spec)
    assert json.loads((tmp_path / "reconcile.json").read_bytes()) == spec
    frozen = json.loads((tmp_path / data["expansion"]["path"]).read_bytes())
    assert frozen["overrides"] == {"records": "new.csv"} and frozen["template"] == digest_of(template)
    assert main(args) == 2
    assert json.loads((tmp_path / "reconcile.json").read_bytes()) == spec


@pytest.mark.parametrize(
    "change,code",
    [
        ({"claim": "private"}, "declaration_invalid_claim"),
        ({"ids": [4567]}, "declaration_invalid_ids"),
        ({"private": "secret"}, "declaration_unknown_field"),
    ],
)
def test_private_cli_diagnostics(tmp_path, monkeypatch, capsys, change, code):
    import json

    from bettong.cli import main

    monkeypatch.chdir(tmp_path)
    (tmp_path / "reconcile.json").write_text(json.dumps(table() | change))
    assert main(["prepare", "--debug"]) == 2
    out, err = capsys.readouterr()
    error = json.loads(out)["errors"][0]
    assert error["code"] == code and error["retryable"] and error["next_action"]
    assert all(value not in out + err for value in ("private", "secret", "4567"))


def test_schemas_are_valid_and_require_format_companions():
    for name in ("tables", "nested-balance", "threshold-census", "keyed-revision", "suite"):
        Draft202012Validator.check_schema(schema(name))
    validator = Draft202012Validator(schema("tables"))
    for source in ("items.xlsx", "items.zip", "items.parquet"):
        assert not validator.is_valid(table() | {"records": source})
    assert not validator.is_valid(
        table() | {"records": "items.parquet", "exports": {"records": {"file": "a.txt", "group_size": 2}}}
    )
    assert validator.is_valid(
        table() | {"records": "items.parquet", "exports": {"records": {"file": "a.csv", "group_size": 2}}}
    )


def test_invalid_json_path_and_oversize_sheet_metadata_fail_schema():
    validator = Draft202012Validator(schema("tables"))
    for extra in (
        {"paths": {"records": ["key"]}},
        {"records": "rows.zip", "members": {"records": "rows.csv"}, "paths": {"records": ["key"]}},
        {
            "records": "rows.xlsx",
            "sheets": {"records": {"name": "x" * 65, "header": 1, "namespace": "n", "range": "A1:C2"}},
        },
    ):
        assert not validator.is_valid(table() | extra)
        with pytest.raises(ValidationError):
            validate(table() | extra)


def test_installed_scope_reference(capsys):
    import json

    from bettong.cli import main

    assert main(["capabilities", "--task", "scope"]) == 0
    data = json.loads(capsys.readouterr().out)["data"]
    assert "bettong.scope/1" in data["scope"]
    assert "bettong.declaration-template/1" in data["template"]
    assert "edition/I/R" in data["checks"] and "binding" in data["sources"]


def test_missing_declaration_points_to_example(tmp_path, monkeypatch, capsys):
    import json

    from bettong.cli import main

    monkeypatch.chdir(tmp_path)
    assert main(["prepare"]) == 2
    error = json.loads(capsys.readouterr().out)["errors"][0]
    assert error["code"] == "declaration_missing"
    assert "reconcile.json" in error["message"] and "capabilities --task" in error["next_action"]


@pytest.mark.parametrize(
    "namespace,valid",
    [
        ("private-label", False),
        ("http://schemas.example/spreadsheetml/2006/main", False),
        ("http://schemas.example/", True),
        ("http://" + "a" * 56 + "/", True),
        ("http://" + "a" * 57 + "/", False),
        ("http://schemas.example/\n", False),
    ],
)
def test_xlsx_namespace_validation_before_freeze(namespace, valid):
    from bettong.reconcile import _specification

    spec = table() | {
        "records": "rows.xlsx",
        "sheets": {"records": {"name": "Items", "header": 1, "range": "A1:C2", "namespace": namespace}},
    }
    suite = {"profile": "suite", "jobs": [{"dir": "one", "spec": spec}]}
    for value, profile in ((spec, "tables"), (suite, "suite")):
        assert Draft202012Validator(schema(profile)).is_valid(value) is valid
        if valid:
            assert validate(value)["valid"]
        else:
            with pytest.raises(ValidationError) as caught:
                validate(value)
            assert caught.value.code == "reconciliation_invalid"
            diagnostic = caught.value.to_dict()
            assert diagnostic.get("field") == "namespace"
            assert namespace not in str(diagnostic)
            if profile == "suite":
                assert diagnostic["job_index"] == 0
    if valid:
        assert _specification(copy.deepcopy(spec), structure=False)["sheets"] == spec["sheets"]
    else:
        with pytest.raises(ValidationError) as caught:
            _specification(copy.deepcopy(spec), structure=False)
        assert caught.value.code == "reconciliation_invalid"


@pytest.mark.parametrize(
    "command", [["prepare"], ["plan", "--freeze"], ["plan", "--freeze", "--summary"], ["run"]]
)
@pytest.mark.parametrize("suite", [False, True])
def test_invalid_namespace_cli_redacts_value_before_freeze(tmp_path, monkeypatch, capsys, command, suite):
    import json

    from bettong.cli import main

    spec = table() | {
        "records": "rows.xlsx",
        "sheets": {"records": {"name": "Items", "header": 1, "range": "A1:C2", "namespace": "private-label"}},
    }
    case = tmp_path / "case"
    case.mkdir(mode=0o700)
    monkeypatch.chdir(case)
    if suite:
        (case / "one").mkdir(mode=0o700)
        spec = {"profile": "suite", "jobs": [{"dir": "one", "spec": spec}]}
    (case / "reconcile.json").write_text(json.dumps(spec))
    if command == ["run"]:
        vault = tmp_path / "vault"
        vault.mkdir(mode=0o700)
        command = ["run", "--vault", str(vault), "--ref", "audit", "--exploratory"]
    assert main([*command, "--debug"]) == 2
    streams = capsys.readouterr()
    error = json.loads(streams.out)["errors"][0]
    assert error["code"] == "reconciliation_invalid" and error["field"] == "namespace"
    assert error["retryable"] and "spreadsheetml/2006/main" in error["next_action"]
    if suite:
        assert error["job_index"] == 0
    assert "private-label" not in streams.out + streams.err
    assert not list(case.rglob(".bettong-*"))
