"""V2 checkpoints cannot cross the changed reader-agreement boundary."""

import json
from pathlib import Path

import pytest
from test_lab_cli import SLUG, make_lab
from test_ledger import event, reseal

from bettong.canonical import canonical_json_bytes
from bettong.contracts import contract_content_sha256
from bettong.errors import ValidationError
from bettong.ledger import Actor, Ledger, RunState
from bettong.pipeline import Run, freeze_contract

ACTOR = Actor("operator", "operator", "session")


def old_comparison(ledger: Ledger) -> None:
    # A correctly sealed old successful comparison, created without v3 appending to it.
    live = ledger.append(event(investigation=SLUG, phase="compare_readers", action="compare_readers"))
    old = reseal(live, schema="bettong.ledger-event/1")
    ledger.path.write_bytes(canonical_json_bytes(old) + b"\n")


def test_old_comparison_rejected_before_store_and_freeze_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lab = make_lab(tmp_path)
    path = lab.repo / "contracts" / f"{SLUG}-contract-v1.json"
    ledger = Ledger(lab.repo / "investigations" / SLUG / "ledger.jsonl")
    old_comparison(ledger)
    before_contract, before_ledger = path.read_bytes(), ledger.path.read_bytes()
    monkeypatch.setattr(
        "bettong.pipeline.Store", lambda *args, **kwargs: pytest.fail("Store opened before generation check")
    )
    with pytest.raises(ValidationError) as error:
        Run.open(
            path,
            data_root=lab.data,
            ledger_path=ledger.path,
            actor=ACTOR,
            adapters=lab.adapters,
            git_revision="r",
        )
    assert error.value.code in {"schema_invalid", "ledger_tampered"}
    with pytest.raises(ValidationError) as error:
        freeze_contract(path, ledger=ledger, actor=ACTOR)
    assert error.value.code in {"schema_invalid", "ledger_tampered"}
    assert path.read_bytes() == before_contract and ledger.path.read_bytes() == before_ledger


def test_old_checkpoint_rejected_before_store_creation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lab = make_lab(tmp_path)
    path = lab.repo / "contracts" / f"{SLUG}-contract-v1.json"
    state_dir = lab.data / "state"
    state_dir.mkdir()
    contract = json.loads(path.read_text())
    checkpoint = state_dir / "checkpoint.json"
    RunState(SLUG, contract_content_sha256(contract), phase="compare_readers").save(checkpoint)
    data = json.loads(checkpoint.read_text())
    assert data["schema"] == "bettong.run-state/2"
    data["schema"] = "bettong.run-state/1"
    checkpoint.write_bytes(canonical_json_bytes(data))
    before = checkpoint.read_bytes()
    monkeypatch.setattr(
        "bettong.pipeline.Store", lambda *args, **kwargs: pytest.fail("Store opened before generation check")
    )
    with pytest.raises(ValidationError) as error:
        Run.open(
            path,
            data_root=lab.data,
            ledger_path=lab.repo / "investigations" / SLUG / "ledger.jsonl",
            actor=ACTOR,
            adapters=lab.adapters,
            git_revision="r",
        )
    assert error.value.code == "schema_invalid"
    assert checkpoint.read_bytes() == before


def test_new_events_use_generation_two(tmp_path: Path) -> None:
    ledger = Ledger(tmp_path / "ledger.jsonl")
    assert ledger.append(event())["schema"] == "bettong.ledger-event/2"
