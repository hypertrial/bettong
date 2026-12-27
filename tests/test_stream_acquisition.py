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


@pytest.fixture
def lifecycle(monkeypatch):
    from bettong import stream, stream_phase, stream_readers

    state = SimpleNamespace(calls=[], mismatch=False)
    roots = {"frame": "a" * 64, "daily": "2" * 64, "hourly": "3" * 64}

    def execute(contract, folder, source, output, *, role, part, deadline):
        state.calls.append(role)
        for name in ("daily", "hourly"):
            data = (source / f"{name}.parquet").read_bytes()
            if state.mismatch and role == "second" and name == "daily":
                data += b"different"
            (output / f"{name}.parquet").write_bytes(data)
        (output / "frame.parquet").write_bytes(b"synthetic complete frame")
        return stream.ReaderOutput(output, part.fields()["sources"])

    def inspect(engine, part, primary, work, *, deadline):
        state.calls.append("inspect")
        primary.inventory(part)
        return roots.copy(), 0

    def compare(engine, edition, trusted, readers, work, *, deadline):
        state.calls.append("compare")
        primary, second = list(readers)[0]
        part = edition.parts[0].part
        first, other = primary.inventory(part), second.inventory(part)
        stream._require(first == other)
        body = stream._agreement(part, roots, 0)
        row = {
            "edition": trusted,
            "agreement": {**body, "digest": digest_of(body)},
            "readers": [first, other],
        }
        data = canonical_json_bytes(row) + b"\n"
        (work / "agreement.jsonl").write_bytes(data)
        return hashlib.sha256(data).hexdigest()

    monkeypatch.setattr(stream_readers, "launch_bytes", lambda *args: 65536, raising=False)
    monkeypatch.setattr(stream_readers, "execute", execute)
    monkeypatch.setattr(stream_readers, "validate", lambda *args: {"second": {"executable": "4" * 64}})
    monkeypatch.setattr(stream, "inspect_primary", inspect)
    monkeypatch.setattr(stream_phase, "compare", compare)
    monkeypatch.setattr(pipeline, "_population_lines", lambda *args: pytest.fail("legacy decoder invoked"))
    return state


def prepare(lab, run):
    lab.phase(run, "register_sources")
    lab.phase(run, "acquire_sources")


def test_reader_lifecycle_persists_and_reregistration_invalidates(setup, lifecycle):
    lab, _, _ = setup
    with lab.open() as run:
        prepare(lab, run)
        for phase, asset_name in (
            ("decode_population", "stream_columns"),
            ("validate_population", "stream_frame"),
            ("compare_readers", "stream_agreements"),
        ):
            lab.phase(run, phase)
            assert asset_name in run.state.digests
        saved = dict(run.state.digests)
        assert lifecycle.calls == ["primary", "inspect", "second", "compare"]
        with pytest.raises(BettongError) as error:
            lab.phase(run, "check_population")
        assert error.value.code == "native_unsupported"
        assert not any(e["phase"] == "results_started" for e in run.ledger.events())
    with lab.open() as run:
        assert all(run.state.digests[k] == v for k, v in saved.items())
        lab.phase(run, "register_sources")
        assert all(
            name not in run.state.digests for name in ("stream_columns", "stream_frame", "stream_agreements")
        )


def test_second_reader_mismatch_refused_before_marker(setup, lifecycle):
    lab, _, _ = setup
    with lab.open() as run:
        prepare(lab, run)
        lab.phase(run, "decode_population")
        lab.phase(run, "validate_population")
        prior = dict(run.state.digests)
        lifecycle.mismatch = True
        with pytest.raises(BettongError):
            lab.phase(run, "compare_readers")
        assert run.state.digests == prior
        assert lifecycle.calls[-2:] == ["second", "compare"]
        assert not any(e["phase"] == "results_started" for e in run.ledger.events())


def test_missing_raw_source_refuses_decode_before_marker(setup, lifecycle):
    lab, inventory, _ = setup
    with lab.open() as run:
        prepare(lab, run)
        run.store.raw_path(inventory["parts"][0]["daily"]["sha256"]).unlink()
        with pytest.raises((BettongError, OSError)):
            lab.phase(run, "decode_population")
        assert "stream_columns" not in run.state.digests
        assert not any(e["phase"] == "results_started" for e in run.ledger.events())


def test_inventory_drift_refused_before_reader(setup, lifecycle, monkeypatch):
    lab, inventory, _ = setup
    with lab.open() as run:
        prepare(lab, run)
        monkeypatch.setattr(stream_plan, "configuration", lambda *args: {**inventory, "units": 2})
        with pytest.raises(BettongError):
            lab.phase(run, "decode_population")
        assert lifecycle.calls == []
        assert "stream_columns" not in run.state.digests
        assert not any(e["phase"] == "results_started" for e in run.ledger.events())


def test_damaged_columns_asset_refused_before_validation(setup, lifecycle):
    lab, _, _ = setup
    with lab.open() as run:
        prepare(lab, run)
        lab.phase(run, "decode_population")
        digest = run.state.digests["stream_columns"]
        path = run.store._object("assets", digest + ".json")
        path.chmod(0o600)
        path.write_bytes(b"{}")
        with pytest.raises(BettongError):
            lab.phase(run, "validate_population")
        assert lifecycle.calls == ["primary"]
        assert "stream_frame" not in run.state.digests
        assert not any(e["phase"] == "results_started" for e in run.ledger.events())


@pytest.mark.parametrize("role", ["primary", "second"])
def test_reader_program_reservation_refuses_before_launch(setup, lifecycle, monkeypatch, role):
    from bettong import stream_readers

    lab, _, _ = setup
    with lab.open() as run:
        prepare(lab, run)
        if role == "second":
            lab.phase(run, "decode_population")
            lab.phase(run, "validate_population")
        before = list(lifecycle.calls)
        prior = dict(run.state.digests)
        run.store.max_total_bytes = run.store._used + 45_000_000
        reservations = []

        def launch_bytes(contract, folder, requested_role, output, names):
            reservations.append(requested_role)
            return 10_000_000

        monkeypatch.setattr(stream_readers, "launch_bytes", launch_bytes)
        with pytest.raises(BettongError) as error:
            lab.phase(run, "decode_population" if role == "primary" else "compare_readers")
        assert error.value.code == "store_cap_exceeded"
        assert reservations == [role]
        assert lifecycle.calls == before
        assert run.state.digests == prior
        assert not any(e["phase"] == "results_started" for e in run.ledger.events())


@pytest.mark.parametrize("fault", ["primary", "attribution"])
def test_stream_example_rejects_wrong_rows_without_legacy_reader(setup, lifecycle, monkeypatch, fault):
    from bettong import stream_readers

    lab, _, _ = setup
    one, two = "1" * 64, "2" * 64
    example = {
        "cases": [
            {
                "claim": "daily-mean",
                "unit_ref": "u1",
                "files": [{"sha256": one}],
                "rows": {"daily": [{"mean": "1.00"}]},
            },
            {
                "claim": "daily-mean",
                "unit_ref": "u2",
                "files": [{"sha256": two}],
                "rows": {"daily": [{"mean": "2.00"}]},
            },
        ]
    }
    if fault == "attribution":
        for case in example["cases"]:
            case["files"] = [{"sha256": one}, {"sha256": two}]
    rules = SimpleNamespace(
        claim_tables=lambda claim: ["daily"], tables={"daily": SimpleNamespace(fields=["mean"])}
    )
    correct = {one: [("u1", "daily", ["1.00"])], two: [("u2", "daily", ["2.00"])]}
    wrong_primary = {one: [("u1", "daily", ["wrong"])], two: correct[two]}
    swapped = {one: correct[two], two: correct[one]}
    roles = []
    monkeypatch.setattr(pipeline, "_time_left", lambda *args: 60)
    monkeypatch.setattr(pipeline, "_read_example", lambda *args: example)
    monkeypatch.setattr(pipeline, "_example_sources", lambda *args: [one, two])
    monkeypatch.setattr(pipeline, "_rules", lambda *args: rules)
    monkeypatch.setattr(pipeline, "_ingest_example", lambda *args: pytest.fail("legacy primary was invoked"))

    def rows(contract, folder, store, digests, role, deadline):
        roles.append(role)
        if role == "primary" and fault == "primary":
            return wrong_primary
        if role == "second" and fault == "attribution":
            return swapped
        return correct

    monkeypatch.setattr(stream_readers, "example_rows", rows, raising=False)
    with lab.open() as run:
        with pytest.raises(BettongError) as error:
            pipeline._read_example_twice(run)
        assert error.value.code == "worked_example_mismatch"
    assert roles == ["primary", "second"]


@pytest.fixture
def decisions(lifecycle, monkeypatch):
    from bettong import stream, stream_phase

    state = SimpleNamespace(run=None, fail=False, markers=[], replays=[])
    monkeypatch.setattr(pipeline, "_has_example", lambda contract: True)
    monkeypatch.setattr(pipeline, "_read_example_twice", lambda run: ({"example": "verified"}, "4" * 64))
    monkeypatch.setattr(pipeline, "_check_second_identity", lambda *args: None)

    def dispatch(engine, jobs, work, start, deadline, parallel):
        markers = [e for e in state.run.ledger.events() if e["phase"] == "results_started"]
        assert len(markers) == 1
        replaying = all(job.replay is not None for job in jobs)
        if replaying:
            state.replays.extend(job.part.part for job in jobs)
        else:
            state.markers.append(markers[0])
        if state.fail:
            raise BettongError("ambiguous engine failure", code="engine_failed")
        replies = []
        for index, job in enumerate(jobs, start):
            folder = work / f"part-{index:06d}"
            folder.mkdir(mode=0o700)
            data = b"compressed decision bytes"
            if replaying:
                assert job.replay[0].read_bytes() == data
            else:
                (folder / "decisions.tsv.zst").write_bytes(data)
            body = stream._agreement(job.part, job.agreement["roots"], job.agreement["largest"])
            body.update(
                schema="bettong.stream-result/1",
                decisions="7" * 64,
                decision_sha256="8" * 64,
                counts={"daily-mean/SAT/": 1, "daily-max/SAT/": 1},
            )
            result = {
                **body,
                "digest": digest_of(body),
                "artifact": {
                    "encoding": "zstd",
                    "level": 3,
                    "sha256": hashlib.sha256(data).hexdigest(),
                    "bytes": len(data),
                },
            }
            if replaying:
                assert job.replay[1] == result["digest"]
                assert job.trusted_artifact == result["artifact"]
            replies.append(result)
        return replies

    monkeypatch.setattr(stream_phase, "_dispatch", dispatch)
    return state


def ready_decisions(lab, run, state):
    state.run = run
    prepare(lab, run)
    for phase in ("decode_population", "validate_population", "compare_readers"):
        lab.phase(run, phase)


def test_first_decision_marker_and_results_receipt(setup, decisions):
    lab, _, _ = setup
    with lab.open() as run:
        ready_decisions(lab, run, decisions)
        lab.phase(run, "check_population")
        assert len(decisions.markers) == 1
        marker = decisions.markers[0]
        event = [e for e in run.ledger.events() if e["phase"] == "check_population" and e["status"] == "ok"][
            -1
        ]
        assert event["inputs"]["results_started"] == marker["hash"]
        assert "stream_results" in run.state.digests
        assert run.store.get_pack(run.state.digests["stream_results"])
        with pytest.raises(BettongError):
            lab.phase(run, "check_population")
        with pytest.raises(BettongError) as error:
            lab.phase(run, "build_audit_report")
        assert error.value.code == "native_unsupported"


def test_ambiguous_dispatch_failure_records_unknown_and_blocks_retry(setup, decisions):
    lab, _, _ = setup
    with lab.open() as run:
        ready_decisions(lab, run, decisions)
        decisions.fail = True
        with pytest.raises(BettongError):
            lab.phase(run, "check_population")
        events = [
            e for e in run.ledger.events() if e["phase"] == "check_population" and e["status"] == "failed"
        ]
        assert len(events) == 1 and events[0]["inputs"]["results_started"] == decisions.markers[0]["hash"]
        assert run.store.get_asset(events[0]["outputs"]["decided"]) == {"decided": None}
        decisions.fail = False
        with pytest.raises(BettongError):
            lab.phase(run, "check_population")
        assert len(decisions.markers) == 1


def test_tampered_agreement_refused_before_results_marker(setup, decisions):
    lab, _, _ = setup
    with lab.open() as run:
        ready_decisions(lab, run, decisions)
        path = run.store._object("assets", run.state.digests["stream_agreements"] + ".jsonl")
        path.chmod(0o600)
        path.write_bytes(b"{}\n")
        with pytest.raises(BettongError):
            lab.phase(run, "check_population")
        assert not decisions.markers
        assert not any(e["phase"] == "results_started" for e in run.ledger.events())


def test_ledger_head_race_before_decision_marker_prevents_dispatch(setup, decisions, monkeypatch):
    from bettong import stream_decisions

    lab, _, _ = setup
    agreements = stream_decisions.agreements
    with lab.open() as run:
        ready_decisions(lab, run, decisions)

        def race(*args, **kwargs):
            yield from agreements(*args, **kwargs)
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

        monkeypatch.setattr(stream_decisions, "agreements", race)
        with pytest.raises(BettongError):
            lab.phase(run, "check_population")
        assert not decisions.markers
        assert not any(e["phase"] == "results_started" for e in run.ledger.events())
        assert "stream_results" not in run.state.digests


def test_failed_recomparison_blocks_decisions_until_fresh_success(setup, decisions, lifecycle):
    lab, _, _ = setup
    with lab.open() as run:
        ready_decisions(lab, run, decisions)
        prior = dict(run.state.digests)
        lifecycle.mismatch = True
        with pytest.raises(BettongError):
            lab.phase(run, "compare_readers")
        assert run.state.digests == prior
        with pytest.raises(BettongError):
            lab.phase(run, "check_population")
        assert not decisions.markers
        assert not any(e["phase"] == "results_started" for e in run.ledger.events())
        lifecycle.mismatch = False
        lab.phase(run, "compare_readers")
        lab.phase(run, "check_population")
        assert len(decisions.markers) == 1
        assert "stream_results" in run.state.digests


def test_terminal_state_save_failure_repairs_without_reexecution(setup, decisions, monkeypatch):
    from bettong.errors import ValidationError
    from bettong.ledger import RunState

    lab, _, _ = setup
    original_save = RunState.save
    failure = ValidationError("injected state save failure", code="write_failed")
    hits = []
    with lab.open() as run:
        ready_decisions(lab, run, decisions)

        def fail_once(state, path):
            terminals = [
                e for e in run.ledger.events() if e["phase"] == "check_population" and e["status"] == "ok"
            ]
            if terminals and not hits:
                hits.append(terminals[0]["hash"])
                raise failure
            return original_save(state, path)

        monkeypatch.setattr(RunState, "save", fail_once)
        with pytest.raises(ValidationError) as error:
            lab.phase(run, "check_population")
        assert error.value is failure
        assert len(hits) == 1
        assert len(decisions.markers) == 1
        terminals = [
            e for e in run.ledger.events() if e["phase"] == "check_population" and e["status"] == "ok"
        ]
        assert len(terminals) == 1 and terminals[0]["hash"] == hits[0]
        assert run.state.ledger_head == run.ledger.head()
        assert run.state.phase == "check_population"
        assert "stream_results" in run.state.digests
    with lab.open() as reopened:
        assert reopened.state.phase == "check_population"
        assert reopened.state.ledger_head == reopened.ledger.head()
        assert (
            len(
                [
                    e
                    for e in reopened.ledger.events()
                    if e["phase"] == "check_population" and e["status"] == "ok"
                ]
            )
            == 1
        )
        assert len(decisions.markers) == 1


@pytest.fixture
def committed(setup, decisions, tmp_path):
    import json

    from bettong.contracts import contract_content_sha256

    lab, _, _ = setup
    contract = json.loads(lab.contract_path.read_bytes())
    contract["content_sha256"] = contract_content_sha256(contract)
    lab.contract_path.write_bytes(canonical_json_bytes(contract))
    with lab.open() as run:
        ready_decisions(lab, run, decisions)
        lab.phase(run, "check_population")
        head = run.ledger.head()
        result_sha = run.state.digests["stream_results"]
        artifact = run.store.get_pack(result_sha)[0]["result"]["artifact"]["sha256"]
        earlier = run.ledger.events()[-2]
        wrong_phase = {"seq": earlier["seq"], "hash": earlier["hash"]}
    work = tmp_path / "recompute"
    work.mkdir(mode=0o700)
    return lab, decisions, head, result_sha, artifact, wrong_phase, work


def test_readonly_recompute_every_pair(committed):
    import time

    from bettong import stream_decisions
    from bettong.store import Store

    lab, decisions, head, _, _, _, work = committed
    with Store(lab.data_root, readonly=True) as store:
        assert (
            stream_decisions.recompute(
                store, lab.ledger, head, work, workers=1, deadline=time.monotonic() + 30
            )
            == 2
        )
    assert decisions.replays == ["p001"]
    assert len(decisions.markers) == 1
    assert not list(work.iterdir())


@pytest.mark.parametrize(
    "damage", ["artifact", "missing_manifest", "wrong_hash", "wrong_phase", "late_failure"]
)
def test_recompute_rejects_damage_and_failure(committed, damage, monkeypatch):
    import time

    from bettong import stream_decisions, stream_phase
    from bettong.store import Store

    lab, decisions, head, result_sha, artifact, wrong_phase, work = committed
    if damage == "artifact":
        with Store(lab.data_root) as writer:
            path = writer.raw_path(artifact)
            path.chmod(0o600)
            path.write_bytes(b"damaged compressed evidence")
    elif damage == "missing_manifest":
        with Store(lab.data_root) as writer:
            writer._object("assets", result_sha + ".jsonl").unlink()
    elif damage == "wrong_hash":
        head = {**head, "hash": "0" * 64}
    elif damage == "wrong_phase":
        head = wrong_phase
    else:
        original = stream_phase._dispatch

        def fail_after(*args, **kwargs):
            original(*args, **kwargs)
            raise BettongError("late replay failure", code="engine_failed")

        monkeypatch.setattr(stream_phase, "_dispatch", fail_after)
    with Store(lab.data_root, readonly=True) as store:
        with pytest.raises((BettongError, OSError)):
            stream_decisions.recompute(
                store, lab.ledger, head, work, workers=1, deadline=time.monotonic() + 30
            )
    if damage == "late_failure":
        assert decisions.replays == ["p001"]
    else:
        assert not decisions.replays
    assert len(decisions.markers) == 1


def test_recompute_refuses_work_inside_aliased_store(committed, tmp_path, monkeypatch):
    import time

    from bettong import stream_decisions
    from bettong.store import Store

    lab, decisions, head, *_ = committed
    alias = tmp_path / "aliased-parent"
    alias.symlink_to(lab.data_root.parent, target_is_directory=True)
    work = lab.data_root.resolve() / "replay-scratch"
    work.mkdir(mode=0o700)
    monkeypatch.setattr(stream_decisions, "_anchor", lambda *args: pytest.fail("entered aliased store"))
    with Store(alias / lab.data_root.name, readonly=True) as store:
        with pytest.raises(BettongError) as exc:
            stream_decisions.recompute(
                store, lab.ledger, head, work, workers=1, deadline=time.monotonic() + 30
            )
    assert exc.value.code == "stream_mismatch"
    assert not decisions.replays and not list(work.iterdir())


def test_sampled_check_anchors_before_salt_and_recomputes_before_receipt(committed, monkeypatch):
    import time

    from bettong import stream_decisions, stream_sample
    from bettong.store import Store

    lab, decisions, head, result_sha, _, _, work = committed
    order = []
    anchor = stream_decisions._anchor

    def checked_anchor(*args):
        result = anchor(*args)
        order.append("anchor")
        return result

    def salt(n):
        assert order == ["anchor"] and n == 32
        order.append("salt")
        return "f" * 64

    class FakeSample:
        def __init__(
            self, edition, trusted, evidence, candidate, committed_head, fresh, deadline, engine, *, charge
        ):
            assert charge is None
            assert order == ["anchor", "salt"]
            assert candidate == result_sha and committed_head == head["hash"] and fresh == "f" * 64
            assert trusted == edition.digest() and evidence.results == result_sha
            order.append("sample")

        def part(self, index, primary, artifact, decision_sha256):
            assert decision_sha256 == "8" * 64
            assert decisions.replays == ["p001"] and index == 0
            order.append("part")

        def receipt(self):
            assert order == ["anchor", "salt", "sample", "part"]
            order.append("receipt")
            return {"checked": True}

    monkeypatch.setattr(stream_decisions, "_anchor", checked_anchor)
    monkeypatch.setattr(stream_decisions.secrets, "token_hex", salt)
    monkeypatch.setattr(stream_sample, "Sample", FakeSample)
    with Store(lab.data_root, readonly=True) as store:
        result = stream_decisions.check_sampled_results(
            store, lab.ledger, head, work, workers=1, deadline=time.monotonic() + 30
        )
    assert result == {
        "schema": "bettong.first-exposure-check/1",
        "recomputed": 2,
        "sample": {"checked": True},
    }
    assert order == ["anchor", "salt", "sample", "part", "receipt", "anchor"]


def test_sampled_check_never_draws_salt_for_untrusted_head(committed, monkeypatch):
    import time

    from bettong import stream_decisions
    from bettong.store import Store

    lab, _, head, _, _, _, work = committed
    monkeypatch.setattr(
        stream_decisions.secrets, "token_hex", lambda n: pytest.fail("salt drawn before anchor")
    )
    with Store(lab.data_root, readonly=True) as store, pytest.raises(BettongError):
        stream_decisions.check_sampled_results(
            store, lab.ledger, {**head, "hash": "0" * 64}, work, workers=1, deadline=time.monotonic() + 30
        )


def test_failed_full_recompute_cannot_return_sample_receipt(committed, monkeypatch):
    import time

    from bettong import stream_decisions, stream_sample
    from bettong.store import Store

    lab, decisions, head, _, _, _, work = committed
    decisions.fail = True

    class FakeSample:
        def __init__(self, *args, charge):
            assert charge is None

        def part(self, *args):
            pytest.fail("sample cannot complete before recomputation")

        def receipt(self):
            pytest.fail("partial sample cannot yield a receipt")

    monkeypatch.setattr(stream_sample, "Sample", FakeSample)
    with Store(lab.data_root, readonly=True) as store, pytest.raises(BettongError):
        stream_decisions.check_sampled_results(
            store, lab.ledger, head, work, workers=1, deadline=time.monotonic() + 30
        )


def test_reader_wave_shrinks_before_launch_under_joint_cap(setup, lifecycle, monkeypatch):
    import time
    from dataclasses import replace

    from bettong import stream_lifecycle, stream_readers

    lab, _, _ = setup
    with lab.open() as run:
        prepare(lab, run)
        pins = run.state.digests
        original = stream_lifecycle._edition(run.contract, run.folder, run.store, pins)
        (first,) = original.parts
        second = replace(
            first, part=replace(first.part, part="p002", first="S/2023-01-02", last="S/2023-01-02")
        )
        edition = replace(original, parts=(first, second), units=2)
        monkeypatch.setattr(stream_lifecycle, "_edition", lambda *args: edition)
        monkeypatch.setattr(
            stream_readers, "execute_wave", lambda *a, **kw: pytest.fail("over-budget wave launched")
        )
        run.store.max_total_bytes = run.store._used + 60_000_000

        def decode(workers):
            return stream_lifecycle.run_phase(
                "decode_population",
                run.contract,
                run.folder,
                run.store,
                pins,
                workers=workers,
                deadline=time.monotonic() + 60,
            )

        assert decode(2) == decode(1)
        assert lifecycle.calls == ["primary"] * 4
        assert not any((run.store.root / "scratch").iterdir())


def test_streaming_kit_does_not_stage_a_legacy_export(setup, tmp_path):
    lab, _, _ = setup
    out = tmp_path / "export"
    with lab.open() as run:
        with pytest.raises(BettongError) as error:
            pipeline.export_kit(run, out)
        assert error.value.code == "native_unsupported"
        assert not out.exists()


def test_stored_truth_damaged_during_acquisition_cannot_commit(setup, monkeypatch):
    from bettong.canonical import load_json
    from bettong.contracts import contract_content_sha256

    lab, inventory, _ = setup
    contract = load_json(lab.contract_path)
    truth = {
        "schema": "bettong.scale-truth/1",
        "inventory": digest_of(inventory),
        "unknown": 0,
        "parts": [{"part": "p001", "decision_sha256": "8" * 64, "unknown": 0}],
    }
    pin = digest_of(truth)
    contract["promotion"]["max_inconclusive"] = 0
    contract["extensions"]["x_stream_truth"] = pin
    contract["content_sha256"] = contract_content_sha256(contract)
    lab.contract_path.write_bytes(canonical_json_bytes(contract))
    (lab.contract_path.parent / "truth.json").write_bytes(canonical_json_bytes(truth))
    with lab.open() as run:
        lab.phase(run, "register_sources")
        assert run.state.digests["stream_truth"] == pin
        prior = dict(run.state.digests)
        ingest = pipeline._ingest_local

        def damage(current, path):
            sha = ingest(current, path)
            asset = current.store._object("assets", pin + ".json")
            asset.chmod(0o600)
            asset.write_bytes(b"{}")
            return sha

        monkeypatch.setattr(pipeline, "_ingest_local", damage)
        with pytest.raises(BettongError) as error:
            lab.phase(run, "acquire_sources")
        assert error.value.code == "object_corrupt"
        assert run.state.phase == "register_sources" and run.state.digests == prior
        assert run.ledger.events()[-1]["status"] == "failed"
