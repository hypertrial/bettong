"""Publication recovery must recheck review and restriction history."""

import json
import os
from pathlib import Path

import pytest
from lab import Killed, Lab, asset, evidence_packs, kill_at, publishable, refused, write_json
from test_restricted import LICENCE, private_lab
from test_review import BECAUSE, CITE, entries, finding, rule, submit

from bettong import pipeline
from bettong.replaykit import build_replay_kit


def interrupt(lab: Lab, monkeypatch: pytest.MonkeyPatch) -> None:
    with lab.open() as run, monkeypatch.context() as patch:
        kill_at(patch, os, "replace", 1)
        with pytest.raises(Killed):
            lab.phase(run, "promote_publication")
    events = [e for e in lab.ledger.events() if e["phase"] == "promote_publication" and e["status"] == "ok"]
    assert len(events) == 1
    assert not list(lab.publication_dir.iterdir())


def test_unchanged_interrupted_edition_can_finish(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    lab = publishable(tmp_path)
    lab.reach("attest_publication")
    interrupt(lab, monkeypatch)
    with lab.open() as run:
        lab.phase(run, "promote_publication")
        assert run.store.get_pointer("latest") is not None
    assert list(lab.publication_dir.iterdir())
    successful = [
        e for e in lab.ledger.events() if e["phase"] == "promote_publication" and e["status"] == "ok"
    ]
    assert len(successful) == 2
    assert successful[0]["outputs"] == successful[1]["outputs"]


def test_interrupted_edition_refuses_later_blocking_rule(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lab = publishable(tmp_path)
    lab.reach("attest_publication")
    basis = entries(lab)[0]["bases"][0]
    interrupt(lab, monkeypatch)
    rule(lab, {"rule": basis, "finding": "our-reading", "because": BECAUSE, "cites": [CITE]}, "late-reviewer")
    with lab.open() as run:
        refused("contradiction_in_doubt", lab.phase, run, "promote_publication")
        refused("contradiction_in_doubt", pipeline.export_kit, run, tmp_path / "stale-kit")
    assert not list(lab.publication_dir.iterdir())
    assert not (tmp_path / "stale-kit").exists()


def test_interrupted_edition_refuses_later_restricted_acquisition(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lab = publishable(tmp_path)
    lab.reach("attest_publication")
    original = lab.contract_path.read_bytes()
    interrupt(lab, monkeypatch)
    later = json.loads(original)
    later.pop("content_sha256")
    later.update(version=2, mode="exploratory")
    write_json(lab.contract_path, later)
    registry = json.loads(lab.registry_path.read_text())
    registry["sources"][1].update(restricted=True, licence=LICENCE, disclosure={"min_cell": 5})
    write_json(lab.registry_path, registry)
    with lab.open("later-operator") as run:
        lab.phase(run, "register_sources")
        lab.phase(run, "acquire_sources")
    lab.contract_path.write_bytes(original)
    with lab.open() as run:
        refused("restricted_source", lab.phase, run, "promote_publication")
        refused("restricted_source", pipeline.export_kit, run, tmp_path / "stale-kit")
    assert not list(lab.publication_dir.iterdir())
    assert not (tmp_path / "stale-kit").exists()


def test_direct_replay_builder_refuses_pipeline_audit(tmp_path: Path) -> None:
    lab = publishable(tmp_path)
    lab.reach("attest_publication")
    with lab.open() as run:
        refused(
            "ledger_required",
            build_replay_kit,
            tmp_path / "direct",
            contract=run.contract,
            audit=asset(run, "audit"),
            evidence=evidence_packs(run),
        )
    assert not (tmp_path / "direct").exists()


def test_direct_replay_builder_refuses_restricted_audit_by_default(tmp_path: Path) -> None:
    lab = private_lab(tmp_path)
    lab.reach("attest_publication")
    with lab.open() as run:
        refused(
            "restricted_source",
            build_replay_kit,
            tmp_path / "direct",
            contract=run.contract,
            audit=asset(run, "audit"),
            evidence=evidence_packs(run),
        )
    assert not (tmp_path / "direct").exists()


def test_later_restricted_reviewer_document_invalidates_attested_edition(tmp_path: Path) -> None:
    lab = publishable(tmp_path, freeze=False)
    contract = json.loads(lab.contract_path.read_text())
    contract["invented_fixtures"] = True
    write_json(lab.contract_path, contract)
    lab.freeze()
    lab.reach("attest_publication")
    document = dict(
        contract["documents"][0],
        id="review-manual",
        restricted=True,
        licence=LICENCE,
        disclosure={"min_cell": 5},
    )
    item = finding(entries(lab)[0], documents=[document])
    submit(lab, [item], "late-reviewer")
    with lab.open() as run:
        refused("restricted_source", lab.phase, run, "promote_publication")
        refused("restricted_source", pipeline.export_kit, run, tmp_path / "stale-kit")
    assert not list(lab.publication_dir.iterdir())
    assert not (tmp_path / "stale-kit").exists()


def test_changed_feed_keeps_a_cut_short_private_predecessor_private(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lab = private_lab(tmp_path)
    lab.reach("attest_publication")
    with lab.open() as run, monkeypatch.context() as patch:
        kill_at(patch, os, "replace", 1)
        with pytest.raises(Killed):
            lab.phase(run, "promote_publication", allow_private=True)
    assert not list(lab.publication_dir.iterdir())
    with lab.open("correction") as run:
        pipeline.open_correction(run, reason="private-error-marker")
    assert "private-error-marker" not in lab.ledger.path.read_text()
    registry = json.loads(lab.registry_path.read_text())
    for key in ("restricted", "licence", "disclosure"):
        del registry["sources"][0][key]
    write_json(lab.registry_path, registry)
    feed = tmp_path / "feed.json"
    feed.write_bytes(feed.read_bytes() + b"\n")
    lab.reach("attest_publication")
    public = tmp_path / "public"
    public.mkdir(mode=0o755)
    public.chmod(0o755)
    with lab.open() as run:
        assert asset(run, "audit")["restricted"]
        refused("restricted_source", pipeline.promote_publication, run, publication_dir=public)
        refused(
            "restricted_source", pipeline.promote_publication, run, publication_dir=public, allow_private=True
        )
        refused("restricted_source", pipeline.export_kit, run, public / "kit")
        assert not list(public.iterdir())
        lab.phase(run, "promote_publication", allow_private=True)
    assert len(list(lab.publication_dir.glob("*.json"))) == 3


def test_later_freeze_protects_shared_manual_even_before_registration(tmp_path: Path) -> None:
    lab = publishable(tmp_path)
    lab.reach("attest_publication")
    original = lab.contract_path.read_bytes()
    later = json.loads(original)
    later.pop("content_sha256")
    later.update(version=2, invented_fixtures=True)
    later["documents"][0].update(restricted=True, licence=LICENCE)
    write_json(lab.contract_path, later)
    lab.freeze()
    lab.contract_path.write_bytes(original)
    with lab.open() as run:
        refused("restricted_source", lab.phase, run, "promote_publication")
        refused("restricted_source", pipeline.export_kit, run, tmp_path / "stale-kit")
    assert not list(lab.publication_dir.iterdir())


def test_new_private_edition_retires_public_predecessor_only_in_private(tmp_path: Path) -> None:
    lab = publishable(tmp_path, freeze=False)
    contract = json.loads(lab.contract_path.read_text())
    contract["invented_fixtures"] = True
    write_json(lab.contract_path, contract)
    lab.freeze()
    lab.reach("promote_publication")
    public = {p.name: p.read_bytes() for p in lab.publication_dir.iterdir()}
    (lab.publication_dir / ".git").mkdir()
    with lab.open() as run:
        pipeline.open_correction(run, reason="The old registry needs a licence.")
    registry = json.loads(lab.registry_path.read_text())
    registry["sources"][0].update(restricted=True, licence=LICENCE)
    write_json(lab.registry_path, registry)
    lab.reach("attest_publication")
    destination = tmp_path / "private-correction"
    destination.mkdir(mode=0o700)
    with lab.open() as run:
        refused("restricted_source", lab.phase, run, "promote_publication", allow_private=True)
        pipeline.promote_publication(run, publication_dir=destination, allow_private=True)
        assert asset(run, "edition")["restricted"]
    assert len(list(destination.glob("*-retired.json"))) == 1
    assert public == {p.name: p.read_bytes() for p in lab.publication_dir.iterdir() if p.is_file()}
    for name, data in public.items():
        assert (destination / name).read_bytes() == data


def test_no_export_of_an_interrupted_attested_edition(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lab = publishable(tmp_path)
    lab.reach("attest_publication")
    interrupt(lab, monkeypatch)
    with lab.open() as run:
        refused("attestation_outdated", pipeline.export_kit, run, tmp_path / "incomplete-kit")
    assert not (tmp_path / "incomplete-kit").exists()
