"""Native attempts commit their complete decision inputs before results."""

from copy import deepcopy
from pathlib import Path

import pytest
from test_lateness import study

from bettong.canonical import canonical_json_bytes, digest_of
from bettong.contracts import contract_content_sha256, load_contract
from bettong.errors import BettongError
from bettong.history import History, marker_outputs
from bettong.store import Store


@pytest.fixture
def attempt(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr("bettong.native.plan_for", lambda contract: {"digest": "a" * 64})
    lab = study(tmp_path / "lab")
    contract = load_contract(lab.contract_path)
    contract["extensions"]["x_native"] = {"binary": "b" * 64}
    store = Store(tmp_path / "store")
    frame = [["total", "u1"]]
    pack = store.put_pack([canonical_json_bytes(["total", "u1", True])])
    raw, _ = store.ingest_stream([b"synthetic raw"])
    files = {name: store.put_asset_bytes(name.encode()) for name in ("frame.parquet", "rows.parquet")}
    inputs = {
        "frame": store.put_asset(frame),
        "units": store.put_asset({"packs": [pack]}),
        "observations": store.put_asset({"packs": []}),
        "native_columns": store.put_asset({"files": files}),
        "sources": store.put_asset([{"sha256": raw}]),
    }
    started = store.put_asset({"contract": contract, "version": "synthetic", "sources": inputs["sources"]})
    marker = {
        "seq": 2,
        "hash": digest_of("attempt"),
        "phase": "results_started",
        "status": "ok",
        "actor": {"session_id": "s"},
        "engine": "b" * 64,
        "inputs": {"contract": contract_content_sha256(contract)},
        "outputs": marker_outputs(contract, inputs, started),
    }
    comparison = {
        "seq": 1,
        "hash": digest_of("comparison"),
        "phase": "compare_readers",
        "status": "ok",
        "engine": "b" * 64,
        "inputs": {"contract": contract_content_sha256(contract), **inputs},
        "outputs": {
            "native_columns": inputs["native_columns"],
            "second": store.put_asset({"verified": True}),
        },
    }
    yield store, contract, inputs, comparison, marker
    store.close()


def test_native_marker_binds_columns_sources_and_plan(attempt) -> None:
    store, contract, inputs, comparison, marker = attempt
    assert marker["outputs"]["native_columns"] == inputs["native_columns"]
    assert marker["outputs"]["sources"] == inputs["sources"]
    assert marker["outputs"]["plan"] == "a" * 64
    History(store, [comparison, marker], contract, inputs)
    for key in ("native_columns", "sources", "plan"):
        bad = deepcopy(marker)
        del bad["outputs"][key]
        with pytest.raises(BettongError):
            History(store, [comparison, bad], contract, inputs)
        bad = deepcopy(marker)
        bad["outputs"][key] = "f" * 64
        with pytest.raises(BettongError):
            History(store, [comparison, bad], contract, inputs)


def test_interrupted_or_substituted_terminal_cannot_exempt_attempt(attempt) -> None:
    store, contract, inputs, comparison, marker = attempt
    zero = store.put_asset({"decided": 0})
    terminal = {
        "seq": 3,
        "engine": "b" * 64,
        "phase": "check_population",
        "status": "failed",
        "actor": marker["actor"],
        "inputs": {**marker["inputs"], **inputs, "results_started": marker["hash"]},
        "outputs": {"decided": zero},
    }
    terminal["inputs"]["native_columns"] = "f" * 64
    history = History(store, [comparison, marker, terminal], contract, inputs)
    assert len(history.before) == 1
    assert len(History(store, [comparison, marker], contract, inputs).before) == 1


def test_valid_zero_terminal_exempts_and_at_validates_marker(attempt) -> None:
    store, contract, inputs, comparison, marker = attempt
    terminal = {
        "seq": 3,
        "phase": "check_population",
        "status": "failed",
        "engine": marker["engine"],
        "actor": marker["actor"],
        "inputs": {**marker["inputs"], **inputs, "results_started": marker["hash"]},
        "outputs": {"decided": store.put_asset({"decided": 0})},
    }
    assert not History(store, [comparison, marker, terminal], contract, inputs).before
    current = {**inputs, "results_started": marker["hash"]}
    History.at(store, [comparison, marker], contract, current)
    for key in ("native_columns", "sources"):
        changed = {**current, key: "f" * 64}
        with pytest.raises(BettongError):
            History.at(store, [comparison, marker], contract, changed)
    with pytest.raises(BettongError):
        History.at(store, [marker], contract, current)


@pytest.mark.parametrize(
    "mutation",
    ["missing", "wrong_engine", "wrong_columns", "wrong_frame", "missing_second", "later_generation"],
)
def test_comparison_provenance_is_required(attempt, mutation: str) -> None:
    store, contract, inputs, comparison, marker = attempt
    comparison = deepcopy(comparison)
    events = [comparison, marker]
    if mutation == "missing":
        events = [marker]
    elif mutation == "wrong_engine":
        comparison["engine"] = "f" * 64
    elif mutation == "wrong_columns":
        comparison["outputs"]["native_columns"] = "f" * 64
    elif mutation == "wrong_frame":
        comparison["inputs"]["frame"] = "f" * 64
    elif mutation == "missing_second":
        comparison["outputs"]["second"] = "f" * 64
    else:
        events.insert(1, {"phase": "decode_population", "status": "ok", "inputs": marker["inputs"]})
    with pytest.raises(BettongError):
        History(store, events, contract, inputs)


def test_missing_raw_source_cannot_be_used_for_history(attempt) -> None:
    store, contract, inputs, comparison, marker = attempt
    source = store.get_asset(inputs["sources"])[0]["sha256"]
    store.raw_path(source).unlink()
    with pytest.raises(BettongError):
        History(store, [comparison, marker], contract, inputs)


def test_missing_column_asset_cannot_be_used_for_history(attempt) -> None:
    store, contract, inputs, comparison, marker = attempt
    digest = store.get_asset(inputs["native_columns"])["files"]["rows.parquet"]
    store._object("assets", digest + ".zip").unlink()
    with pytest.raises(BettongError):
        History(store, [comparison, marker], contract, inputs)
