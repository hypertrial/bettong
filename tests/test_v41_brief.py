"""Compact metadata preserves all structural facts without exposing values."""

import gzip
import json
from pathlib import Path

import pytest
from test_reconcile_balance import case  # noqa: F401

from bettong.cli import main


def invoke(args, capsys):
    try:
        status = main(args)
    except SystemExit as error:
        status = error.code
    out, err = capsys.readouterr()
    return status, out, err


def data(args, capsys):
    status, out, err = invoke(args, capsys)
    assert status == 0, (out, err)
    return json.loads(out)["data"]


def flatten(node, path=()):
    """Decode only the public tree representation, independently of its producer."""
    kinds = {
        key
        for key in ("string", "number", "boolean", "null", "empty_object", "empty_array")
        if node.get(key) is True
    }
    if "object" in node:
        kinds.add("object")
    if "array" in node:
        kinds.add("array")
    result = {path: (kinds, node.get("missing", False))}
    for key, child in node.get("object", {}).items():
        result.update(flatten(child, (*path, key)))
    if "array" in node:
        result.update(flatten(node["array"], (*path, None)))
    return result


@pytest.mark.parametrize("extension", ["json", "json.gz", "jsonl", "jsonl.gz"])
def test_tree_round_trips_paths_for_variants_and_reserved_names(tmp_path, monkeypatch, capsys, extension):
    monkeypatch.chdir(tmp_path)
    rows = [
        {"object": {"array": [1, "PRIVATE_VALUE", None, True, {}, []]}, "missing": {"x": {"y": 1}}},
        {"object": [], "missing": {}},
        {"object": {"array": [{"string": False}]}, "missing": None},
        {},
    ]
    content = (
        "\n".join(json.dumps(row) for row in rows) if extension.startswith("jsonl") else json.dumps(rows)
    )
    raw = content.encode()
    if extension.endswith(".gz"):
        raw = gzip.compress(raw)
    name = f"source.{extension}"
    Path(name).write_bytes(raw)
    ordinary = data(["inspect", "--metadata", name], capsys)
    brief = data(["inspect", "--metadata", name, "--brief"], capsys)
    assert brief["schema"] == "bettong.metadata-tree/1"
    assert brief["format"] == ("jsonl" if extension.startswith("jsonl") else "json")
    assert "PRIVATE_VALUE" not in json.dumps(brief)
    expected = {
        tuple(row["path"]): (set(row["types"]), row.get("missing", False))
        for row in ordinary["structure"]["paths"]
    }
    assert flatten(brief["tree"]) == expected
    assert expected[(None, "missing", "x", "y")][1]
    assert expected[(None, "object", "array", None)][0] == {
        "number",
        "string",
        "null",
        "boolean",
        "empty_object",
        "empty_array",
        "object",
    }


def test_batch_and_text_metadata_keep_contract(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    Path("source.json").write_text('{"field":"PRIVATE_VALUE"}')
    Path("table.csv").write_text("name,count\nPRIVATE_VALUE,42\n")
    Path("control.txt").write_text("PRIVATE_VALUE\n")
    standard_csv = data(["inspect", "--metadata", "table.csv"], capsys)
    standard_txt = data(["inspect", "--metadata", "control.txt"], capsys)
    assert standard_txt["schema"] == "bettong.metadata/1" and standard_txt["format"] == "txt"
    batch = data(["inspect", "--metadata", "source.json", "table.csv", "control.txt", "--brief"], capsys)
    assert batch["schema"] == "bettong.metadata-batch/1"
    assert batch["items"][0]["schema"] == "bettong.metadata-tree/1"
    assert batch["items"][1:] == [standard_csv, standard_txt]
    assert "PRIVATE_VALUE" not in json.dumps(batch)


@pytest.mark.parametrize(
    "args",
    [
        ["inspect", "--brief"],
        ["inspect", "--structure", "source.json", "--brief"],
        ["inspect", "--metadata", "source.json", "--details", "--brief"],
    ],
)
def test_brief_rejects_incompatible_modes(tmp_path, monkeypatch, capsys, args):
    monkeypatch.chdir(tmp_path)
    Path("source.json").write_text("{}")
    status, out, _ = invoke(args, capsys)
    assert status == 2
    assert json.loads(out)["errors"][0]["code"] == "reconciliation_invalid"


def test_nested_discovery_trace_fits_budget(case, capsys):  # noqa: F811
    total = 0
    for args in (
        ["--help"],
        ["capabilities", "--task", "balance"],
        ["inspect", "--metadata", "source.json", "--brief"],
        ["run", "--help"],
    ):
        status, out, err = invoke(args, capsys)
        assert status == 0
        total += len((out + err + f"exit={status}\n").encode("utf-8"))
    assert total <= 3000
