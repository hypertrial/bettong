"""Bounded compilation of explicit scientific declarations."""

import copy
import gzip
import io
import zipfile

import pytest
from test_reconcile_sheet import workbook

from bettong.canonical import digest_of
from bettong.errors import BettongError
from bettong.reconcile_compile import compile_intent, inspect_workspace


def declaration() -> dict:
    return {
        "records": "records.tsv",
        "reports": "reports.tsv",
        "groups": ["A"],
        "ids": ["one"],
        "basis": "Exact values.",
    }


def test_tsv_and_pinned_template(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "records.tsv").write_text("group\tid\tamount\nA\tone\t1\n")
    (tmp_path / "reports.tsv").write_text("group\ttotal\nA\t1\n")
    spec = declaration()
    result = compile_intent(spec)
    assert result["state"] == "ready"
    assert result["declaration"]["delimiter"] == "\t"
    assert "delimiter" not in spec
    template = {"schema": "bettong.declaration-template/1", "declaration": spec, "overrides": ["basis"]}
    expanded = compile_intent({"basis": "Exact values."}, template=template, pin=digest_of(template))
    assert expanded["declaration"] == result["declaration"]
    with pytest.raises(BettongError) as exc:
        compile_intent({}, template=template, pin="0" * 64)
    assert exc.value.code == "reconciliation_mismatch"


def test_workbook_mechanics_and_wrong_settings(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w", compression=zipfile.ZIP_STORED) as archive:
        for name, value in workbook().items():
            archive.writestr(name, value)
    (tmp_path / "records.xlsx").write_bytes(data.getvalue())
    (tmp_path / "reports.tsv").write_text("group\ttotal\nA\t1\n")
    spec = declaration() | {"records": "records.xlsx"}
    result = compile_intent(spec)
    assert result["state"] == "awaiting_decisions"
    assert result["declaration"]["sheets"]["records"] == {
        "name": "Widgets",
        "range": "A1:B2",
        "header": 1,
        "namespace": "http://schemas.example/",
    }
    spec["sheets"] = {"records": {"namespace": "http://wrong.example/"}}
    with pytest.raises(BettongError) as exc:
        compile_intent(spec)
    assert exc.value.code == "reconciliation_invalid"


def test_gzip_json_path_and_ambiguity(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "records.json.gz").write_bytes(
        gzip.compress(b'{"data":[{"group":"A","id":"one","amount":"1"}]}')
    )
    (tmp_path / "reports.tsv").write_text("group\ttotal\nA\t1\n")
    spec = declaration() | {"records": "records.json.gz"}
    assert compile_intent(spec)["declaration"]["paths"]["records"] == ["data"]
    (tmp_path / "records.json.gz").write_bytes(gzip.compress(b'{"a":[1],"b":[2]}'))
    assert compile_intent(spec)["state"] == "awaiting_decisions"


def test_suite_and_hostile_paths(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for name in ("one", "two"):
        path = tmp_path / name
        path.mkdir()
        (path / "records.tsv").write_text("group\tid\tamount\nA\tone\t1\n")
        (path / "reports.tsv").write_text("group\ttotal\nA\t1\n")
    suite = {
        "profile": "suite",
        "jobs": [{"dir": n, "spec": copy.deepcopy(declaration())} for n in ("one", "two")],
    }
    assert compile_intent(suite)["state"] == "ready"
    assert len(inspect_workspace(["one", "two"])["jobs"]) == 2
    (tmp_path / "link").symlink_to(tmp_path / "one", target_is_directory=True)
    for name in ("link", "/", ".."):
        with pytest.raises(BettongError) as exc:
            inspect_workspace([name])
        assert exc.value.code == "reconciliation_invalid"


def test_canonical_parquet_and_wrong_reference(tmp_path, monkeypatch):
    import pyarrow as pa
    import pyarrow.parquet as pq

    monkeypatch.chdir(tmp_path)
    table = pa.table({"group": ["A", "A"], "id": ["one", "two"], "amount": ["1", "2"]})
    sink = pa.BufferOutputStream()
    pq.write_table(
        table,
        sink,
        row_group_size=1,
        version="2.6",
        compression="NONE",
        use_dictionary=False,
        write_statistics=False,
        data_page_version="1.0",
        store_schema=False,
    )
    (tmp_path / "records.parquet").write_bytes(sink.getvalue().to_pybytes())
    (tmp_path / "export.csv").write_text("group,id,amount\nA,one,1\nA,two,2\n")
    (tmp_path / "reports.tsv").write_text("group\ttotal\nA\t3\n")
    spec = declaration() | {"records": "records.parquet", "exports": {"records": {"file": "export.csv"}}}
    result = compile_intent(spec)
    assert result["state"] == "ready"
    assert result["declaration"]["exports"]["records"]["group_size"] == 1
    (tmp_path / "export.csv").write_text("group,id,amount\nA,one,9\nA,two,2\n")
    with pytest.raises(BettongError) as exc:
        compile_intent(spec)
    assert exc.value.code == "reconciliation_invalid"


def test_missing_scientific_choices_are_unique(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    result = compile_intent({})
    assert result["state"] == "awaiting_decisions"
    assert [item["field"] for item in result["decisions"]] == ["records", "reports", "groups", "ids", "basis"]


def test_six_workbook_jobs_without_namespace(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w", compression=zipfile.ZIP_STORED) as archive:
        for name, value in workbook().items():
            archive.writestr(name, value)
    jobs = []
    for i in range(6):
        folder = tmp_path / f"job{i}"
        folder.mkdir()
        (folder / "records.xlsx").write_bytes(data.getvalue())
        (folder / "reports.tsv").write_text("group\ttotal\nA\t1\n")
        jobs.append({"dir": folder.name, "spec": declaration() | {"records": "records.xlsx"}})
    result = compile_intent({"profile": "suite", "jobs": jobs})
    assert result["state"] == "awaiting_decisions"
    assert all(
        j["spec"]["sheets"]["records"]["namespace"] == "http://schemas.example/"
        for j in result["declaration"]["jobs"]
    )


def test_archive_selection_inspection_and_ambiguity(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    folder = tmp_path / "job"
    folder.mkdir()
    (folder / "reports.tsv").write_text("group\ttotal\nA\t1\n")
    archive_path = folder / "records.zip"
    with zipfile.ZipFile(archive_path, "w") as archive:
        archive.writestr("data.tsv", "group\tid\tamount\nA\tone\t1\n")
    spec = declaration() | {"records": "records.zip"}
    suite = {"profile": "suite", "jobs": [{"dir": "job", "spec": spec}]}
    result = compile_intent(suite)
    assert result["declaration"]["jobs"][0]["spec"]["members"]["records"] == "data.tsv"
    files = inspect_workspace(["job"])["jobs"][0]["files"]
    assert next(item for item in files if item["name"] == "records.zip")["members"] == ["data.tsv"]
    with zipfile.ZipFile(archive_path, "a") as archive:
        archive.writestr("second.tsv", "group\tid\tamount\nA\tone\t1\n")
    result = compile_intent(suite)
    assert any(d["field"] == "members.records" for d in result["decisions"])


def header_selection(delimiter):
    fmt = "tsv" if delimiter == "\t" else "csv"

    def packet(headers, positions):
        return {
            "metadata": {
                "schema": "bettong.metadata/1",
                "format": fmt,
                "delimiter": delimiter,
                "headers": headers,
            },
            "positions": positions,
        }

    return {
        "schema": "bettong.header-selection/1",
        "records": packet(["group", "id", "amount"], {"group": 0, "id": 1, "amount": 2}),
        "reports": packet(["group", "total"], {"group": 0, "total": 1}),
    }


@pytest.mark.parametrize("delimiter,ext", [("\t", "tsv"), (",", "csv")])
def test_header_selection_bound_to_sources(tmp_path, monkeypatch, delimiter, ext):
    monkeypatch.chdir(tmp_path)
    (tmp_path / f"records.{ext}").write_text(
        delimiter.join(["group", "id", "amount"]) + "\nA" + delimiter + "one" + delimiter + "1\n"
    )
    (tmp_path / f"reports.{ext}").write_text(delimiter.join(["group", "total"]) + "\nA" + delimiter + "1\n")
    selection = header_selection(delimiter)
    spec = declaration() | {"records": f"records.{ext}", "reports": f"reports.{ext}", "columns": selection}
    result = compile_intent(spec)
    assert result["state"] == "ready"
    assert result["declaration"]["columns"] == {
        "group": "group",
        "id": "id",
        "amount": "amount",
        "total": "total",
    }
    assert any(p.get("selection") == selection for p in result["provenance"])
    template = {"schema": "bettong.declaration-template/1", "declaration": spec, "overrides": ["columns"]}
    assert (
        compile_intent({"columns": selection}, template=template, pin=digest_of(template))["declaration"]
        == result["declaration"]
    )
    folder = tmp_path / "job"
    folder.mkdir()
    for name in (f"records.{ext}", f"reports.{ext}"):
        (folder / name).write_bytes((tmp_path / name).read_bytes())
    suite = {"profile": "suite", "jobs": [{"dir": "job", "spec": spec}]}
    assert compile_intent(suite)["declaration"]["jobs"][0]["spec"] == result["declaration"]
    (folder / f"records.{ext}").write_text(
        delimiter.join(["other", "id", "amount"]) + "\nA" + delimiter + "one" + delimiter + "1\n"
    )
    with pytest.raises(BettongError) as exc:
        compile_intent(suite)
    assert exc.value.code == "reconciliation_invalid"


def test_invalid_table_and_missing_header_decisions(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "records.tsv").write_text("group\tidentifier\tamount\nA\tone\t1\n")
    (tmp_path / "reports.tsv").write_text("group\ttotal\nA\t1\n")
    result = compile_intent(declaration())
    assert result["state"] == "awaiting_decisions"
    assert any(d["field"] == "columns.id" and d["source"] == "records" for d in result["decisions"])
    folder = tmp_path / "job"
    folder.mkdir()
    for name in ("records.tsv", "reports.tsv"):
        (folder / name).write_bytes((tmp_path / name).read_bytes())
    result = compile_intent({"profile": "suite", "jobs": [{"dir": "job", "spec": declaration()}]})
    assert any(d["job"] == 0 and d["field"] == "columns.id" for d in result["decisions"])
    for content in ("\ufeffgroup\tid\tamount\nA\tone\t1\n", "group\tid\tamount\ngroup\tid\tamount\n"):
        (tmp_path / "records.tsv").write_text(content)
        with pytest.raises(BettongError) as exc:
            compile_intent(declaration())
        assert exc.value.code == "reconciliation_invalid"


@pytest.mark.parametrize(
    "extension,content",
    [
        ("json.gz", b'{"rows":[{"group":"A","other":"one","amount":"1"}]}'),
        ("jsonl.gz", b'{"group":"A","other":"one","amount":"1"}\n'),
    ],
)
def test_json_missing_mapped_field(tmp_path, monkeypatch, extension, content):
    monkeypatch.chdir(tmp_path)
    (tmp_path / f"records.{extension}").write_bytes(gzip.compress(content))
    (tmp_path / "reports.tsv").write_text("group\ttotal\nA\t1\n")
    result = compile_intent(declaration() | {"records": f"records.{extension}"})
    assert result["state"] == "awaiting_decisions"
    assert any(d["field"] == "columns.id" and d["source"] == "records" for d in result["decisions"])
    (tmp_path / f"records.{extension}").write_bytes(gzip.compress(b'{"a":1,"a":2}'))
    with pytest.raises(BettongError) as exc:
        compile_intent(declaration() | {"records": f"records.{extension}"})
    assert exc.value.code == "reconciliation_invalid"


def test_json_empty_ambiguity_and_explicit_empty(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "reports.tsv").write_text("group\ttotal\nA\t1\n")
    source = tmp_path / "records.json"
    spec = declaration() | {"records": "records.json"}
    source.write_text('{"empty":[],"populated":[{"group":"A","id":"one","amount":"1"}]}')
    result = compile_intent(spec)
    assert result["state"] == "awaiting_decisions"
    assert any(d["field"] == "paths.records" for d in result["decisions"])
    selected = spec | {"paths": {"records": ["empty"]}}
    assert compile_intent(selected)["state"] == "ready"
    source.write_text("[]")
    assert compile_intent(spec | {"paths": {"records": []}})["state"] == "ready"


@pytest.mark.parametrize(
    "extension,content",
    [
        ("json", b'[{"group":"A","id":"one","amount":"1"},{"group":"A","amount":"2"}]'),
        ("jsonl", b'{"group":"A","id":1,"amount":"1"}\n'),
    ],
)
def test_json_rejects_missing_or_numeric_id(tmp_path, monkeypatch, extension, content):
    monkeypatch.chdir(tmp_path)
    (tmp_path / f"records.{extension}").write_bytes(content)
    (tmp_path / "reports.tsv").write_text("group\ttotal\nA\t1\n")
    with pytest.raises(BettongError) as exc:
        compile_intent(declaration() | {"records": f"records.{extension}"})
    assert exc.value.code == "reconciliation_invalid"


def test_workspace_parser_and_brief(tmp_path, monkeypatch, capsys):
    import json

    from bettong.cli import main

    monkeypatch.chdir(tmp_path)
    for name in ("left", "right"):
        folder = tmp_path / name
        folder.mkdir()
        (folder / "table.csv").write_text("group,id,amount\nA,01,555\n")
        (folder / "file.json").write_text('{"rows":[{"key":"never_disclose"}]}')
    for flags in ([], ["--brief"]):
        assert main(["inspect", "--workspace", "left", "right", *flags]) == 0
        out = capsys.readouterr().out
        assert "never_disclose" not in out and "555" not in out
        result = json.loads(out)["data"]
        if flags:
            assert list(result["directories"]) == ["left", "right"]
            assert "key" in out
        else:
            assert [job["dir"] for job in result["jobs"]] == ["left", "right"]
    assert main(["inspect", "--workspace", "left", "--metadata", "table.csv"]) == 2


def test_current_directory_before_preparation(tmp_path, monkeypatch, capsys):
    from bettong.cli import main

    monkeypatch.chdir(tmp_path)
    (tmp_path / "source.csv").write_text("group,id,amount\nA,01,9876543\n")
    assert main(["inspect", "--workspace", ".", "--brief"]) == 0
    report = capsys.readouterr().out
    assert "source.csv" in report and "9876543" not in report
    assert main(["inspect", "--workspace", ".."]) == 2


def test_census_recipe_does_not_assert_external_independence():
    from bettong.reconcile_guide import guide

    census = guide("census")["recipe"]
    assert "does not establish independent derivation" in census
    assert "independent count" not in census


def test_single_nested_document_requires_explicit_parent_path(tmp_path, monkeypatch, capsys):
    import json

    from test_reconcile_balance import SPEC

    from bettong.cli import main

    monkeypatch.chdir(tmp_path)
    (tmp_path / "flow").mkdir()
    spec = copy.deepcopy(SPEC)
    spec["source"] = "source.json"
    spec.pop("parents")
    spec["document_groups"] = ["A", "B"]
    intent = {"profile": "suite", "jobs": [{"dir": "flow", "spec": spec}]}
    (tmp_path / "intent.json").write_text(json.dumps(intent))
    assert main(["prepare", "--intent", "intent.json", "--write"]) == 0
    data = json.loads(capsys.readouterr().out)["data"]
    assert data["state"] == "awaiting_decisions"
    assert data["decisions"][0]["job"] == 0 and data["decisions"][0]["field"] == "parents"
    assert not (tmp_path / "reconcile.json").exists()


def test_mixed_discovery_fits_one_guide_and_one_inspection(tmp_path, monkeypatch, capsys):
    import json

    import pyarrow as pa
    import pyarrow.parquet as pq

    from bettong.cli import main

    monkeypatch.chdir(tmp_path)
    names = ["csv", "tsv", "json", "sheet", "parquet", "flow"]
    for folder in names:
        (tmp_path / folder).mkdir()
    records = "group,id,amount\nA,one,1\n"
    reports = "group,total\nA,1\n"
    for folder in ("csv", "sheet", "parquet"):
        (tmp_path / folder / "reports.csv").write_text(reports)
    (tmp_path / "csv/records.csv").write_text(records)
    (tmp_path / "tsv/records.tsv").write_text(records.replace(",", "\t"))
    (tmp_path / "tsv/reports.tsv").write_text(reports.replace(",", "\t"))
    (tmp_path / "json/records.json.gz").write_bytes(
        gzip.compress(b'{"data":[{"group":"A","id":"one","amount":"1"}]}')
    )
    (tmp_path / "json/reports.jsonl.gz").write_bytes(gzip.compress(b'{"group":"A","total":"1"}'))
    with zipfile.ZipFile(tmp_path / "sheet/records.xlsx", "w") as archive:
        for name, value in workbook().items():
            archive.writestr(name, value)
    pq.write_table(
        pa.table({"group": ["A"], "id": ["one"], "amount": ["1"]}), tmp_path / "parquet/records.parquet"
    )
    (tmp_path / "parquet/export.csv").write_text(records)
    item = {"group": "A", "count": "1"}
    period = {
        "milestones": [{"kind": "begin", "items": [item]}],
        "reasons": [{"id": "lost", "items": [item]}],
    }
    data = {
        "batches": [
            {"id": "never_display", "flow": {"units": "items", "groups": [{"id": "A"}], "periods": [period]}}
        ]
    }
    (tmp_path / "flow/source.json").write_text(json.dumps(data))
    size = 0
    for args in (["capabilities", "--task", "suite"], ["inspect", "--workspace", *names, "--brief"]):
        assert main(args) == 0
        captured = capsys.readouterr()
        assert "never_display" not in captured.out
        size += len((captured.out + captured.err + "exit=0\n").encode())
    assert size <= 3000


def test_repeated_inspection_flags_keep_all_inputs(tmp_path, monkeypatch, capsys):
    import json

    from bettong.cli import main

    monkeypatch.chdir(tmp_path)
    for name in ("left", "right"):
        folder = tmp_path / name
        folder.mkdir()
        (tmp_path / (name + ".csv")).write_text(name + "\nsecret\n")
        (folder / "table.csv").write_text(name + "\nsecret\n")
    for option, names in (("--metadata", ["left.csv", "right.csv"]), ("--workspace", ["left", "right"])):
        assert main(["inspect", option, names[0], option, names[1]]) == 0
        out = capsys.readouterr().out
        assert "secret" not in out
        results = json.loads(out)["data"]
        assert len(results["items" if option == "--metadata" else "jobs"]) == 2
        assert main(["inspect", option, *names]) == 0
        assert results == json.loads(capsys.readouterr().out)["data"]
    assert main(["inspect", "--metadata", "absent.csv"]) == 2
    out = capsys.readouterr().out
    assert "Check the file exists" in out and "absent.csv" not in out


def test_authorized_array_expansion_binds_order_and_source(tmp_path, monkeypatch):
    import json

    from test_reconcile_balance import SPEC

    from bettong import reconcile, reconcile_balance, reconcile_declaration
    from bettong.canonical import sha256_hex

    monkeypatch.chdir(tmp_path)
    path = tmp_path / "source.json"
    values = [{"id": "02", "secret": "never_display"}, {"id": "01"}]
    path.write_text(json.dumps({"studies": values}))
    selector = {"each_authorized": ["studies"], "groups": ["A", "B"]}
    full = selector | {"id_field": "id", "ids": ["01", "02"]}
    intent = SPEC | {"parents": full}
    compiled = compile_intent(intent)
    pin = sha256_hex(path.read_bytes())
    parents = [{"path": ["studies", i], "groups": ["A", "B"]} for i in (1, 0)]
    explicit = SPEC | {"parents": parents, "source_sha256": pin}
    assert compiled["state"] == "ready" and compiled["declaration"] == explicit
    assert compiled["original_intent"] == intent and "never_display" not in repr(compiled)
    assert compiled["provenance"] == [
        {"job": None, "field": "parents", "source_sha256": pin, "indices": [1, 0]}
    ]
    assert compile_intent(explicit)["declaration"] == explicit
    assert compile_intent(SPEC | {"parents": selector})["declaration"]["parents"] == parents[::-1]
    assert not reconcile_declaration.valid_source_pins(explicit, {"source": "0" * 64})
    assert reconcile_declaration.valid_source_pins(explicit, {"source": pin})
    assert reconcile_declaration.diff(SPEC, explicit)["changed"]
    path.write_text(json.dumps({"studies": values[::-1]}))
    with pytest.raises(BettongError) as exc:
        reconcile_balance.run(
            "plan",
            plan=None,
            evidence=None,
            details=False,
            checkpoint_only=False,
            resume=None,
            retry=None,
            directory=None,
            case=(tmp_path, explicit),
        )
    assert exc.value.code == "reconciliation_mismatch"
    with pytest.raises(BettongError) as error:
        compile_intent(intent | {"source_sha256": pin})
    assert error.value.code == "reconciliation_mismatch"

    def refuse():
        raise reconcile._invalid()

    monkeypatch.setattr(reconcile, "_authorize_access", refuse)
    with pytest.raises(BettongError) as error:
        compile_intent(intent)
    assert error.value.code == "reconciliation_invalid"


def test_parent_selector_rejects_ambiguous_or_unbound_populations(tmp_path, monkeypatch):
    import json

    from test_reconcile_balance import SPEC

    monkeypatch.chdir(tmp_path)
    path = tmp_path / "source.json"
    selector = {"each_authorized": ["studies"], "groups": ["A"], "id_field": "id", "ids": ["1"]}
    for items in (
        None,
        {},
        [],
        [None],
        [{}],
        [{"id": 1}],
        [{"id": "2"}],
        [{"id": "1"}] * 2,
        [{"id": "1"}, {"id": "2"}],
        [{}] * 33,
    ):
        path.write_text(json.dumps({"studies": items}))
        with pytest.raises(BettongError) as error:
            compile_intent(SPEC | {"parents": selector})
        invalid_ids = (
            isinstance(items, list)
            and 1 <= len(items) <= 32
            and all(isinstance(item, dict) for item in items)
        )
        assert error.value.code == ("declaration_invalid_ids" if invalid_ids else "reconciliation_invalid")
    path.write_text(json.dumps({"studies": [{"id": "1"}]}))
    for override in (
        {"ids": None},
        {"ids": ["1", "1"]},
        {"each_authorized": [False]},
        {"each_authorized": ["absent"]},
        {"id_field": None},
        {"groups": []},
        {"other": True},
    ):
        with pytest.raises(BettongError) as error:
            compile_intent(SPEC | {"parents": selector | override})
        assert error.value.code == "reconciliation_invalid"
    (tmp_path / "alias.json").symlink_to(path)
    with pytest.raises(BettongError) as error:
        compile_intent(SPEC | {"source": "alias.json", "parents": selector})
    assert error.value.code == "reconciliation_invalid"
    assert not (tmp_path / "reconcile.json").exists()


def test_balance_recipe_compiles_and_wrapped_selector_is_screened(tmp_path, monkeypatch, capsys):
    import json

    from bettong.cli import main
    from bettong.reconcile_guide import guide

    monkeypatch.chdir(tmp_path)
    recipe = guide("balance")["recipe"]
    intent, _ = json.JSONDecoder().raw_decode(recipe[recipe.index("{") :])
    (tmp_path / intent["source"]).write_text('{"batches":[{"id":"01"}]}')
    assert compile_intent(intent)["declaration"]["parents"] == [{"path": ["batches", 0], "groups": ["A"]}]
    intent["parents"] = [intent["parents"] | {"ids": ["secret_id"]}]
    (tmp_path / "intent.json").write_text(json.dumps(intent))
    assert main(["prepare", "--intent", "intent.json", "--write"]) == 2
    out = capsys.readouterr().out
    error = json.loads(out)["errors"][0]
    assert error["code"] == "reconciliation_invalid" and error["field"] == "parents"
    assert error["retryable"] and error["next_action"]
    assert "secret_id" not in out
    assert not (tmp_path / "reconcile.json").exists()
