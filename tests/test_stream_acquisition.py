"""Ledger integration for the pre-reader streaming acquisition boundary."""

import hashlib
from types import SimpleNamespace

import pytest
from lab import Lab, asset

from bettong import native, pipeline, stream_plan
from bettong.canonical import canonical_json_bytes, digest_of
from bettong.errors import BettongError


@pytest.fixture
def setup(tmp_path, monkeypatch):
    root = tmp_path / "lab"
    root.mkdir()
    daily, hourly = b"daily source bytes", b"hourly source bytes"
    inventory = {
        "schema": "bettong.hourly-inventory/1",
        "units": 1,
        "rows": 0,
        "parts": [
            {
                "part": "p001",
                "first": "S/2023-01-01",
                "last": "S/2023-01-01",
                "units": 1,
                "rows": 0,
                "frame": "a" * 64,
                "daily": {"id": "archive", "sha256": hashlib.sha256(daily).hexdigest()},
                "hourly": {"id": "feed", "sha256": hashlib.sha256(hourly).hexdigest()},
            }
        ],
    }
    pin = {
        "protocol": "bettong.engine/1",
        "binary": "b" * 64,
        "version": "3.0.0.dev0",
        "configuration": "c" * 64,
        "proof": "d" * 64,
        "checker": "e" * 64,
    }
    lab = Lab(root, freeze=False, extensions={"x_native": pin, "x_stream_inventory": digest_of(inventory)})
    lab.archive_path.write_bytes(daily)
    second = root / "hourly"
    second.write_bytes(hourly)
    lab.requests = [
        {"source_id": "archive", "path": str(lab.archive_path)},
        {"source_id": "feed", "path": str(second)},
    ]
    (root / "stream.json").write_bytes(canonical_json_bytes(inventory))
    plan = {"digest": "1" * 64, "claims": [{"id": x, "route": "fast"} for x in ("daily-mean", "daily-max")]}
    monkeypatch.setattr(stream_plan, "configuration", lambda contract, folder: inventory)
    monkeypatch.setattr(stream_plan, "hourly_plan", lambda contract: plan)
    monkeypatch.setattr(stream_plan, "_engine_digest", lambda contract: pin["binary"])
    monkeypatch.setattr(native, "binding", lambda *args, **kwargs: SimpleNamespace(sha256=pin["binary"]))
    return lab, inventory, plan


def test_acquisition_binds_inventory_sources_and_survives_reopen(setup):
    lab, inventory, plan = setup
    with lab.open() as run:
        lab.phase(run, "register_sources")
        assert asset(run, "stream_inventory") == inventory
        lab.phase(run, "acquire_sources")
        source_sha = run.state.digests["sources"]
        evidence = asset(run, "stream_edition")
        edition = stream_plan.bind_edition(
            run.contract, inventory, asset(run, "sources"), inventory_sha=digest_of(inventory)
        )
        assert evidence == {
            "schema": "bettong.hourly-acquisition/1",
            "edition": edition.digest(),
            "inventory": digest_of(inventory),
            "plan": plan["digest"],
            "sources": source_sha,
            "engine": "b" * 64,
        }
    with lab.open() as reopened:
        assert asset(reopened, "stream_edition") == evidence
        assert reopened.state.digests["sources"] == source_sha


def test_changed_source_refused_without_advancing_acquisition(setup):
    lab, _, _ = setup
    with lab.open() as run:
        lab.phase(run, "register_sources")
        prior = dict(run.state.digests)
        lab.archive_path.write_bytes(b"changed bytes")
        with pytest.raises(BettongError):
            lab.phase(run, "acquire_sources")
        assert run.state.digests == prior
        assert run.state.phase == "register_sources"


def test_decode_refused_before_reader_invocation(setup, monkeypatch):
    lab, _, _ = setup
    with lab.open() as run:
        lab.phase(run, "register_sources")
        lab.phase(run, "acquire_sources")
        monkeypatch.setattr(pipeline, "_population_lines", lambda *args: pytest.fail("reader invoked"))
        with pytest.raises(BettongError) as error:
            lab.phase(run, "decode_population")
        assert error.value.code == "native_unsupported"


def test_ledger_head_change_during_acquisition_blocks_commit(setup, monkeypatch):
    lab, _, _ = setup
    bind = stream_plan.bind_edition
    with lab.open() as run:
        lab.phase(run, "register_sources")
        prior = dict(run.state.digests)

        def race(*args, **kwargs):
            edition = bind(*args, **kwargs)
            run.ledger.append(
                {
                    "investigation": run.contract["investigation"],
                    "phase": "external",
                    "actor": run.actor.to_dict(),
                    "action": "external",
                    "status": "ok",
                    "engine": "b" * 64,
                }
            )
            return edition

        monkeypatch.setattr(stream_plan, "bind_edition", race)
        with pytest.raises(BettongError):
            lab.phase(run, "acquire_sources")
        assert run.state.digests == prior
        assert run.state.phase == "register_sources"


def test_reregistration_failed_and_successful_reacquisition_preserve_prior_evidence(setup):
    lab, _, _ = setup
    with lab.open() as run:
        lab.phase(run, "register_sources")
        lab.phase(run, "acquire_sources")
        previous = {key: run.state.digests[key] for key in ("sources", "stream_edition")}
        receipts = {key: run.store.get_asset(value) for key, value in previous.items()}
        lab.phase(run, "register_sources")
        assert run.state.phase == "register_sources"
        assert all(key not in run.state.digests for key in previous)
        for key, digest in previous.items():
            assert run.store.get_asset(digest) == receipts[key]
        registered = dict(run.state.digests)
        original = lab.archive_path.read_bytes()
        lab.archive_path.write_bytes(b"not the frozen source")
        with pytest.raises(BettongError):
            lab.phase(run, "acquire_sources")
        assert run.state.phase == "register_sources"
        assert run.state.digests == registered
        lab.archive_path.write_bytes(original)
        lab.phase(run, "acquire_sources")
        assert {key: run.state.digests[key] for key in previous} == previous
        assert asset(run, "stream_edition") == receipts["stream_edition"]
        assert not any(event["phase"] == "results_started" for event in run.ledger.events())


@pytest.mark.parametrize(
    "role,phase",
    [
        ("operator", "check_population"),
        ("verifier", "attest_publication"),
        ("operator", "promote_publication"),
        ("operator", "export_summary"),
    ],
)
def test_direct_downstream_and_side_paths_never_expose_results(setup, role, phase):
    lab, _, _ = setup
    with lab.open() as run:
        lab.phase(run, "register_sources")
        lab.phase(run, "acquire_sources")
    with lab.open(session="independent-session", role=role) as run:
        with pytest.raises(BettongError):
            lab.phase(run, phase)
        assert not any(event["phase"] == "results_started" for event in run.ledger.events())


@pytest.mark.parametrize("timing", ["before_acquire", "during_ingest"])
def test_removed_stream_pin_is_contract_drift_and_never_commits(setup, monkeypatch, timing):
    lab, _, _ = setup
    with lab.open() as run:
        lab.phase(run, "register_sources")
        prior = dict(run.state.digests)
        if timing == "before_acquire":
            del run.contract["extensions"]["x_stream_inventory"]
            monkeypatch.setattr(pipeline, "_ingest_local", lambda *args: pytest.fail("transfer occurred"))
        else:
            ingest = pipeline._ingest_local

            def remove_pin(current, path):
                digest = ingest(current, path)
                current.contract["extensions"].pop("x_stream_inventory", None)
                return digest

            monkeypatch.setattr(pipeline, "_ingest_local", remove_pin)
        with pytest.raises(BettongError) as error:
            lab.phase(run, "acquire_sources")
        assert error.value.code == "contract_drift"
        assert run.state.phase == "register_sources"
        assert run.state.digests == prior
        (failure,) = [e for e in run.ledger.events() if e["phase"] == "acquire_sources"]
        assert failure["status"] == "failed" and failure["error"]["code"] == "contract_drift"
        assert failure["inputs"]["contract"] == run.state.contract_content_sha256
        assert failure["engine"] == "b" * 64


def test_configuration_refusal_occurs_before_any_transfer(setup, monkeypatch):
    from bettong.errors import ValidationError

    lab, _, _ = setup
    with lab.open() as run:
        lab.phase(run, "register_sources")
        prior = dict(run.state.digests)

        def refuse(*args):
            raise ValidationError("refused", code="native_binding_invalid")

        monkeypatch.setattr(stream_plan, "configuration", refuse)
        monkeypatch.setattr(pipeline, "_ingest_local", lambda *args: pytest.fail("transfer occurred"))
        with pytest.raises(ValidationError):
            lab.phase(run, "acquire_sources")
        assert run.state.phase == "register_sources"
        assert run.state.digests == prior


def test_wrong_registered_source_multiplicity_refused_before_transfer(setup, monkeypatch):
    lab, _, _ = setup
    with lab.open() as run:
        lab.phase(run, "register_sources")
        prior = dict(run.state.digests)
        lab.requests[1]["source_id"] = "archive"
        monkeypatch.setattr(pipeline, "_ingest_local", lambda *args: pytest.fail("transfer occurred"))
        with pytest.raises(BettongError):
            lab.phase(run, "acquire_sources")
        assert run.state.phase == "register_sources"
        assert run.state.digests == prior
