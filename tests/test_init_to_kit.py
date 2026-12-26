"""A scaffold becomes a synthetic investigation, including its real worked example and replay kit."""

import json
import shutil
from pathlib import Path

import pytest

from bettong.cli import main
from bettong.contracts import contract_content_sha256
from bettong.replaykit import build_replay_kit, verify_replay_kit
from bettong.solver import run_solver
from tests.test_before_freezing import AUTHOR, DOCUMENTS, SLUG, Lab, asset


def _scaffolded_lab(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> Lab:
    """Fill the generated contract and adapters with the separately worked synthetic lab."""
    repo = tmp_path / "repo"
    repo.mkdir()
    assert main(["init", SLUG, "--into", str(repo), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["errors"] == []
    template = Lab.write_new(tmp_path / "synthetic-inputs")
    lab = Lab(repo)
    lab.path = repo / "contracts" / f"{SLUG}-contract-v1.json"
    lab.example_path = repo / "contracts" / SLUG / "example" / "example.json"
    lab.cases_path = lab.example_path.with_name("cases.json")
    lab.golden_path = repo / "investigations" / SLUG / "golden.json"
    generated = lab.contract()
    contract = template.contract()
    for key in ("schema", "investigation", "version"):
        assert generated[key] == contract[key]
    for document in contract["documents"]:
        for key in ("file", "text"):
            name = document[key]
            shutil.copyfile(template.folder / name, lab.folder / SLUG / name)
            document[key] = f"{SLUG}/{name}"
    shutil.copyfile(template.example_path, lab.example_path)
    shutil.copyfile(template.cases_path, lab.cases_path)
    contract["example"]["file"] = f"{SLUG}/example/example.json"
    shutil.copyfile(template.folder / "second.py", lab.folder / SLUG / "second_reader.py")
    contract["second_reader"]["command"][1] = f"{SLUG}/second_reader.py"
    contract["second_reader"]["files"][0]["path"] = f"{SLUG}/second_reader.py"
    shutil.copyfile(template.golden_path, lab.golden_path)
    contract["regression"]["golden_ref"] = f"investigations/{SLUG}/golden.json"
    shutil.copyfile(template.source_path, lab.source_path)
    shutil.copyfile(template.folder / "data-sources.json", lab.folder / "data-sources.json")
    lab.write(generated | contract)
    assert lab.ledger.events()[0]["phase"] == "scaffold"
    return lab


def test_fresh_scaffold_with_no_example_runs_exploratory(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    lab = _scaffolded_lab(tmp_path, capsys)
    contract = lab.contract()
    contract.update(mode="exploratory", example={"none_because": "A first look."})
    contract["content_sha256"] = contract_content_sha256(contract)
    lab.write(contract)
    run = lab.go("build_publication_candidate")
    audit = asset(run, "audit")
    assert audit["example"]["none_because"] == "A first look."
    assert not [event for event in lab.ledger.events() if event["phase"] == "record_example"]


def test_fresh_scaffold_real_example_freezes_and_replays_a_verified_kit(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    lab = _scaffolded_lab(tmp_path, capsys)
    lab.record()
    lab.freeze()
    lab.go("build_publication_candidate")
    lab.attest()
    with lab.open() as run:
        lab.phase(run, "promote_publication")
        audit, manifest = asset(run, "audit"), asset(run, "attested")
        attestation = asset(run, "attestation")
        packs = [run.store.get_pack(pack["sha256"]) for pack in asset(run, "evidence")["packs"]]
    assert audit["example"]["cases"] == 11
    assert audit["example"]["other_session"] is True
    assert [event["phase"] for event in lab.ledger.events()][:3] == [
        "scaffold",
        "record_example",
        "freeze_contract",
    ]
    assert lab.ledger.events()[1]["actor"]["session_id"] == AUTHOR.session_id
    kit = tmp_path / "kit"
    build_replay_kit(
        kit,
        contract=run.contract,
        audit=audit,
        evidence=packs,
        manifest=manifest,
        attestation=attestation,
        workers=1,
    )
    result = verify_replay_kit(kit, solver=run_solver, workers=1)
    assert result.verified == 8 and result.blocking is None and not result.unverified
    withheld = {f"{name}.{suffix}" for name in DOCUMENTS for suffix in ("md", "txt")}
    withheld |= {"example.json", "cases.json"}
    assert not [path for path in kit.rglob("*") if path.is_file() and path.name in withheld]
