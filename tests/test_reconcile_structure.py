import json

import pytest

from bettong import reconcile_structure as discovery
from bettong.errors import BlockedError, ValidationError


def test_aggregates_structure_without_values(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "a.json").write_text(
        json.dumps({"items": [{"id": "SECRET", "x": 1}, {"id": None}], "empty": []})
    )
    (tmp_path / "b.json").write_text(json.dumps({"items": [{"id": True, "x": 2}], "empty": {}}))
    result = discovery.structure(["a.json", "b.json"])
    assert "SECRET" not in json.dumps(result)
    assert [f["name"] for f in result["files"]] == ["a.json", "b.json"]
    paths = {tuple(p["path"]): p for p in result["paths"]}
    assert paths[("items", None, "id")]["types"] == ["boolean", "null", "string"]
    assert paths[("items", None, "x")]["missing"] == [0]
    assert paths[("empty",)]["types"] == ["empty_array", "empty_object"]
    assert len(result["files"][0]["sha256"]) == 64
    assert discovery.structure(["a.json", "b.json"]) == result


def test_missing_ancestor_and_empty_array(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "a.json").write_text('{"a":[{"x":{"y":1}},{}]}')
    (tmp_path / "b.json").write_text('{"a":[]}')
    paths = {tuple(p["path"]): p for p in discovery.structure(["a.json", "b.json"])["paths"]}
    assert paths[("a", None, "x", "y")]["missing"] == [0, 1]


@pytest.mark.parametrize(
    "names", [[], ["../a.json"], ["/a.json"], ["a.json", "A.json"], ["a.json/other.json"]]
)
def test_rejects_unsafe_names(names):
    with pytest.raises(ValidationError):
        discovery.structure(names)


def test_rejects_symlink_and_invalid_json(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "a.json").write_text('{"secret":1,"secret":2}')
    (tmp_path / "link.json").symlink_to(tmp_path / "a.json")
    for name in ("a.json", "link.json"):
        with pytest.raises(ValidationError) as error:
            discovery.structure([name])
        assert "secret" not in str(error.value)


def test_fails_closed_on_limits_and_parser_disagreement(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "a.json").write_text("[1,2,3]")
    monkeypatch.setattr(discovery, "_MAX_NODES", 2)
    with pytest.raises(BlockedError):
        discovery.structure(["a.json"])
    monkeypatch.setattr(discovery, "_MAX_NODES", 100)

    def disagree(_):
        raise ValueError("private value")

    monkeypatch.setattr(discovery.reconcile_balance, "_decode", disagree)
    with pytest.raises(ValidationError) as error:
        discovery.structure(["a.json"])
    assert "private value" not in str(error.value)


def test_structure_limits_include_default_json_spacing(tmp_path, monkeypatch, capsys):
    from bettong.cli import main

    monkeypatch.chdir(tmp_path)
    names = [f"f{i}.json" for i in range(32)]
    for i, name in enumerate(names):
        (tmp_path / name).write_text(
            json.dumps({f"a{k}": k for k in range(59 * i, 59 * i + 59)} if i < 2 else {})
        )
    assert main(["inspect", "--structure", *names]) != 0
    streams = capsys.readouterr()
    assert len((streams.out + streams.err).encode()) + 7 <= 24000
    assert json.loads(streams.out)["errors"][0]["code"] == "budget_exceeded"
    assert main(["inspect", "--structure", *names[:2]]) == 0
    streams = capsys.readouterr()
    assert len((streams.out + streams.err).encode()) + 7 <= 24000
    assert len(json.loads(streams.out)["data"]["paths"]) == 119


def test_installed_manual_fits_transport(capsys):
    from bettong.cli import main

    assert main(["capabilities", "--task", "reconciliation"]) == 0
    streams = capsys.readouterr()
    assert len((streams.out + streams.err).encode()) + 7 <= 24000
    assert "--structure" in json.loads(streams.out)["data"]["skill"]


@pytest.mark.parametrize("topic", ["suite", "balance", "census", "revision", "tables"])
def test_discovery_index_and_recipe_share_transport_budget(topic, capsys):
    from bettong.cli import main

    size = 0
    for task in ("index", topic):
        assert main(["capabilities", "--task", task]) == 0
        streams = capsys.readouterr()
        size += len((streams.out + streams.err).encode()) + 7
        data = json.loads(streams.out)["data"]
        assert data["task"] == task
        if task == "index":
            assert topic in data["recipe"] and "reconciliation" in data["workflow"]
        else:
            assert "--verify --handoff --summary" in data["workflow"]
    assert size <= 3000


def test_starter_includes_all_profiles_and_fits_transport(capsys):
    from bettong.cli import main

    assert main(["capabilities", "--task", "start"]) == 0
    streams = capsys.readouterr()
    assert len(("exit=0\n" + streams.out + streams.err).encode()) <= 3000
    data = json.loads(streams.out)["data"]
    assert data["task"] == "start"
    assert "plan --freeze --summary" in data["workflow"]
    assert "--verify --handoff --summary" in data["workflow"]
    assert data["suite"]["jobs"][0]["spec"]["reports"] == "totals.csv"
    assert data["balance"]["profile"] == "nested-balance"
    assert data["census"]["profile"] == "threshold-census"
    assert data["revision"]["profile"] == "keyed-revision"
    assert "--before-revision" in data["before"]
