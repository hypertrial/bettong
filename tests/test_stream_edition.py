"""Private edition trust, gate and preserved-prefix regressions."""

import time
from types import SimpleNamespace

import pytest

from bettong import stream_edition, stream_kit
from bettong.errors import BettongError
from bettong.ledger import Actor, Ledger
from bettong.store import Store


@pytest.fixture
def gated(monkeypatch):
    monkeypatch.setattr(
        stream_edition,
        "_publication_policy",
        lambda contract, policy: (object(), [] if policy else ["denied"]),
    )
    monkeypatch.setattr(
        stream_edition, "_attestation_failures", lambda att: [] if att == "valid" else ["bad"]
    )
    monkeypatch.setattr(
        stream_edition,
        "_regression_failures",
        lambda regression, contract: [] if regression == "valid" else ["bad"],
    )
    inputs = SimpleNamespace(
        receipt={"session": "verifier-session", "attestation": "valid", "recomputed": 4},
        manifest={
            "claim": {
                "evidence_csv": {"sha256": "a" * 64, "bytes": 9},
                "regression": "valid",
                "supersedes": None,
            }
        },
        audit={
            "counts": {"processed": 4, "expected": 4},
            "failures": [],
            "restricted": False,
            "restrictions": [],
        },
        events=[{"actor": {"role": "verifier", "session_id": "verifier-session"}}],
        contract={},
    )
    return inputs


def test_gates_accept_fresh_operator(gated):
    stream_edition._gates(gated, True, Actor("operator", "person", "fresh"))


@pytest.mark.parametrize(
    "fault",
    [
        "policy",
        "verifier_session",
        "other_session",
        "role",
        "legacy",
        "restricted",
        "restrictions",
        "coverage",
        "audit_failure",
        "regression",
        "attestation",
        "supersedes",
        "csv_digest",
        "csv_size",
    ],
)
def test_gates_refuse_unqualified_edition(gated, fault):
    policy = True
    actor = Actor("operator", "person", "fresh")
    if fault == "policy":
        policy = False
    elif fault == "verifier_session":
        actor = Actor("operator", "person", "verifier-session")
    elif fault == "other_session":
        gated.events.append({"actor": {"role": "reviewer", "session_id": "fresh"}})
    elif fault == "role":
        actor = Actor("verifier", "person", "fresh")
    elif fault == "legacy":
        del gated.receipt["attestation"]
    elif fault == "restricted":
        gated.audit["restricted"] = True
    elif fault == "restrictions":
        gated.audit["restrictions"] = ["private"]
    elif fault == "coverage":
        gated.receipt["recomputed"] = 3
    elif fault == "audit_failure":
        gated.audit["failures"] = ["failed"]
    elif fault == "regression":
        gated.manifest["claim"]["regression"] = "bad"
    elif fault == "attestation":
        gated.receipt["attestation"] = "bad"
    elif fault == "supersedes":
        gated.manifest["claim"]["supersedes"] = "b" * 64
    elif fault == "csv_digest":
        gated.manifest["claim"]["evidence_csv"]["sha256"] = "not-a-digest"
    else:
        gated.manifest["claim"]["evidence_csv"]["bytes"] = 0
    with pytest.raises(BettongError):
        stream_edition._gates(gated, policy, actor)


def test_prefix_is_real_checked_ledger_and_refuses_corruption(tmp_path):
    root = tmp_path / "store"
    live = Ledger(tmp_path / "live.jsonl")
    live.append(
        {
            "investigation": "sample",
            "phase": "freeze",
            "actor": Actor("operator", "a", "s").to_dict(),
            "action": "freeze_contract",
            "status": "ok",
        }
    )
    events = live.events()
    with Store(root) as store:
        archived, pin = stream_edition.prefix(store, events, create=True)
        assert archived.events() == events
        live.append(
            {
                "investigation": "sample",
                "phase": "freeze",
                "actor": Actor("operator", "a", "s").to_dict(),
                "action": "another",
                "status": "ok",
            }
        )
        assert stream_edition.prefix(store, events, create=False)[1] == pin
        archived.path.chmod(0o600)
        archived.path.write_bytes(b"corrupt\n")
        with pytest.raises(BettongError):
            stream_edition.prefix(store, events, create=False)


def test_prepare_refuses_wrong_trusted_head_before_replay(tmp_path, monkeypatch):
    root = tmp_path / "store"
    with Store(root) as store:
        ledger = Ledger(tmp_path / "ledger.jsonl")
        ledger.append(
            {
                "investigation": "sample",
                "phase": "freeze",
                "actor": Actor("operator", "a", "s").to_dict(),
                "action": "freeze_contract",
                "status": "ok",
            }
        )
        monkeypatch.setattr(
            stream_edition.stream_kit, "_inputs", lambda *args: pytest.fail("untrusted prefix reached replay")
        )
        trust = stream_kit.Trust("a" * 64, "b" * 64, "c" * 64)
        with pytest.raises(BettongError):
            stream_edition.prepare(
                store,
                ledger,
                trust,
                contract={},
                policy=None,
                actor=Actor("operator", "a", "s"),
                example={},
                workers=1,
                deadline=time.monotonic() + 30,
                reserve=lambda _: None,
                create=True,
            )


@pytest.mark.parametrize("fault", ["none", "claim", "verification", "recomputed", "contract", "example"])
def test_prepare_binds_replay_and_inputs(tmp_path, monkeypatch, gated, fault):
    ledger = Ledger(tmp_path / "live.jsonl")
    ledger.append(
        {
            "investigation": "sample",
            "phase": "freeze",
            "actor": Actor("operator", "a", "s").to_dict(),
            "action": "freeze_contract",
            "status": "ok",
        }
    )
    events = ledger.events()
    trust = stream_kit.Trust("a" * 64, "b" * 64, events[-1]["hash"])
    gated.events = events
    gated.files = {}
    gated.audit["example"] = {"case": 1}
    report = {"claim": trust.claim, "verification": trust.verification, "recomputed": 4}
    if fault in report:
        report[fault] = 3 if fault == "recomputed" else "0" * 64
    monkeypatch.setattr(stream_edition.stream_kit, "_inputs", lambda *args: gated)
    monkeypatch.setattr(stream_edition.stream_kit, "replay", lambda *args, **kwargs: report)
    monkeypatch.setattr(stream_edition.stream_transfer, "snapshot", lambda *args, **kwargs: {})
    kwargs = dict(
        contract={} if fault != "contract" else {"other": 1},
        policy=True,
        actor=Actor("operator", "person", "fresh"),
        example={"case": 1} if fault != "example" else {},
        workers=1,
        deadline=time.monotonic() + 30,
        reserve=lambda _: None,
        create=True,
    )
    with Store(tmp_path / "store") as store:
        if fault == "none":
            edition = stream_edition.prepare(store, ledger, trust, **kwargs)
            assert edition["status"] == "promoted"
            assert edition["candidate"] == trust.candidate
            assert edition["verification"] == trust.verification
            assert store.get_pack(edition["verifier_prefix"]) == events
        else:
            with pytest.raises(BettongError):
                stream_edition.prepare(store, ledger, trust, **kwargs)


def test_preflight_refusal_is_retryable_predecessor(monkeypatch):
    from bettong import pipeline

    monkeypatch.setattr(pipeline, "_require_no_doubt", lambda *args: None)
    pins = {"contract": "c" * 64, "stream_verification": "d" * 64}
    match = {
        "hash": "a" * 64,
        "seq": 1,
        "phase": "attest_publication",
        "status": "ok",
        "inputs": {"contract": pins["contract"]},
        "outputs": {"stream_verification": pins["stream_verification"]},
        "engine": "engine",
        "investigation": "inv",
        "actor": {"role": "verifier", "session_id": "verify"},
    }
    refusal = {
        "hash": "b" * 64,
        "seq": 2,
        "phase": "promote_publication",
        "status": "failed",
        "inputs": pins,
        "outputs": {},
        "engine": "engine",
        "investigation": "inv",
        "actor": {"role": "operator", "session_id": "operator"},
        "action": "check private hourly delivery",
        "error": {"code": "stream_delivery_preflight"},
    }
    events = [match, refusal]
    state = SimpleNamespace(
        ledger_head={"seq": 2, "hash": refusal["hash"]},
        contract_content_sha256=pins["contract"],
        digests={"stream_verification": pins["stream_verification"]},
        phase="attest_publication",
    )
    run = SimpleNamespace(ledger=SimpleNamespace(events=lambda: events), state=state)
    trust = stream_kit.Trust("e" * 64, "f" * 64, match["hash"])
    prefix, found = stream_edition._predecessor(run, trust, committed=False)
    assert prefix == [match] and found is match
    refusal["action"] = "other"
    with pytest.raises(BettongError):
        stream_edition._predecessor(run, trust, committed=False)


def test_release_refuses_expiry_during_final_validation(tmp_path, monkeypatch):
    from bettong.canonical import digest_of

    edition = {"claim": "private"}
    digest = digest_of(edition)
    destination = tmp_path / "delivery"
    destination.mkdir()
    outputs = {"edition": digest, "destination": "bound"}
    pointers = []
    store = SimpleNamespace(
        get_asset=lambda _: edition,
        get_pointer=lambda _: None,
        set_pointer=lambda *args: pointers.append(args),
    )
    monkeypatch.setattr(stream_edition, "_destination", lambda _: "bound")
    monkeypatch.setattr(stream_edition, "sync_directory", lambda _: None)
    now = [10.0]
    monkeypatch.setattr(stream_edition.time, "monotonic", lambda: now[0])

    def check(*args, **kwargs):
        now[0] = 20.0

    monkeypatch.setattr(stream_edition.stream_delivery, "check", check)
    with pytest.raises(BettongError):
        stream_edition._release(store, destination, edition, outputs, deadline=15.0)
    assert not pointers


def test_recovery_with_exhausted_budget_never_releases(tmp_path, monkeypatch):
    from dataclasses import asdict

    from bettong import pipeline, stream_plan
    from bettong.ledger import RunState
    from bettong.policy import Usage

    actor = Actor("operator", "person", "fresh")
    counters = {"total_bytes": 0, "objects": 0, "runtime_seconds": 1, "solver_calls": 0}
    state = RunState(
        "inv",
        "a" * 64,
        "attest_publication",
        {"stream_verification": "b" * 64},
        counters,
        {"seq": 1, "hash": "c" * 64},
    )
    checkpoint = asdict(state)
    trust = stream_kit.Trust("d" * 64, "e" * 64, "f" * 64)
    event = {
        "hash": "1" * 64,
        "prev_hash": "c" * 64,
        "status": "ok",
        "phase": "promote_publication",
        "action": "prepare private hourly edition",
        "investigation": "inv",
        "actor": actor.to_dict(),
        "outputs": {
            "edition": "2" * 64,
            "claim": trust.claim,
            "delivery_checkpoint": "3" * 64,
            "destination": "dest",
        },
        "inputs": {"contract": state.contract_content_sha256, **state.digests},
        "engine": "engine",
    }
    head = {"seq": 2, "hash": event["hash"]}
    store = SimpleNamespace(require_writer=lambda: None, get_asset=lambda _: checkpoint)
    run = SimpleNamespace(
        store=store,
        _commit_pending=False,
        contract={},
        ledger=SimpleNamespace(head=lambda: head, events=lambda: [event]),
        state=state,
        actor=actor,
        usage=Usage(**counters),
        policy=SimpleNamespace(max_runtime_seconds=1, max_total_bytes=1, max_objects=1, max_solver_calls=1),
        state_path=tmp_path / "state",
    )
    monkeypatch.setattr(stream_plan, "active", lambda _: True)
    monkeypatch.setattr(pipeline.native, "binding", lambda _: SimpleNamespace(sha256="engine"))
    monkeypatch.setattr(stream_edition, "_destination", lambda _: "dest")
    monkeypatch.setattr(RunState, "save", lambda *args: None)
    monkeypatch.setattr(
        stream_edition, "_rebuild", lambda *args, **kwargs: pytest.fail("exhausted recovery rebuilt evidence")
    )
    monkeypatch.setattr(
        stream_edition, "_release", lambda *args, **kwargs: pytest.fail("exhausted recovery released")
    )
    request = stream_edition.Request(trust, time.monotonic() + 30, lambda _: None)
    with pytest.raises(BettongError):
        stream_edition.resume_delivery(run, tmp_path / "out", request, trusted_event=head["hash"])
    assert run.state.phase == "attest_publication"
    assert run._commit_pending


@pytest.mark.parametrize("with_request", [False, True])
def test_phase_charges_failed_post_append_before_reload(tmp_path, monkeypatch, with_request):
    from bettong import pipeline, stream_plan
    from bettong.ledger import RunState
    from bettong.policy import Usage

    actor = Actor("operator", "person", "session")
    ledger = Ledger(tmp_path / "ledger")
    ledger.append(
        {
            "investigation": "sample",
            "phase": "freeze",
            "actor": actor.to_dict(),
            "action": "freeze_contract",
            "status": "ok",
        }
    )
    state = RunState(
        "sample", "a" * 64, "attest_publication", {"stream_verification": "b" * 64}, ledger_head=ledger.head()
    )
    clock = [100.0]
    monkeypatch.setattr(pipeline.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(stream_plan, "active", lambda _: True)
    monkeypatch.setattr(pipeline, "_current", lambda _: None)
    monkeypatch.setattr(pipeline, "_require_contract_identity", lambda _: None)
    monkeypatch.setattr(pipeline, "_has_example", lambda _: False)
    monkeypatch.setattr(pipeline, "_require_role", lambda *args: None)
    monkeypatch.setattr(pipeline, "_established", lambda *args: dict(state.digests))
    monkeypatch.setattr(pipeline, "_sensitive_phase", lambda *args: False)
    monkeypatch.setattr(pipeline.native, "active", lambda _: True)
    monkeypatch.setattr(pipeline.native, "binding", lambda _: SimpleNamespace(sha256="f" * 64))
    policy = SimpleNamespace(
        max_runtime_seconds=4, max_total_bytes=100, max_objects=100, max_solver_calls=100
    )
    contract = {"mode": "frozen", "investigation": "sample"}
    with Store(tmp_path / "store") as store:
        run = SimpleNamespace(
            store=store,
            ledger=ledger,
            state=state,
            _commit_pending=False,
            _opened_contract=contract,
            contract=contract,
            actor=actor,
            usage=Usage(),
            policy=policy,
            state_path=tmp_path / "state.json",
            workers=SimpleNamespace(close=lambda: None),
            adapters=SimpleNamespace(formatter=None),
        )

        request = (
            stream_edition.Request(
                stream_kit.Trust("a" * 64, "b" * 64, "c" * 64), clock[0] + 30, lambda _: None
            )
            if with_request
            else None
        )

        def promote_publication(run, *, private_hourly=None):
            assert private_hourly is request

            def fail_after_append():
                clock[0] += 10
                raise BettongError("delivery failed", code="write_failed")

            run._then = fail_after_append
            run._action = "prepare private hourly edition"
            return pipeline.PhaseResult(
                "promote_publication", {"edition": "c" * 64, "claim": "d" * 64, "destination": "e" * 64}, {}
            )

        with pytest.raises(BettongError):
            pipeline._phase(promote_publication)(run, private_hourly=request)
        reloaded = RunState.load(run.state_path)
        assert reloaded.phase == "attest_publication"
        assert reloaded.counters["runtime_seconds"] == policy.max_runtime_seconds
        assert ledger.events()[-1]["phase"] == "promote_publication"
        assert ledger.events()[-1]["status"] == "ok"
        run.state = reloaded
        run.usage = Usage(**reloaded.counters)
        run._started = clock[0]
        with pytest.raises(BettongError):
            pipeline._time_left(run)

        run._commit_pending = False  # a newly reopened run
        monkeypatch.setattr(stream_edition, "_destination", lambda _: "e" * 64)
        monkeypatch.setattr(
            stream_edition, "_rebuild", lambda *args, **kwargs: pytest.fail("recovery exceeded budget")
        )
        trust = stream_kit.Trust("d" * 64, "9" * 64, "b" * 64)
        request = stream_edition.Request(trust, clock[0] + 30, lambda _: None)
        with pytest.raises(BettongError) as refused:
            stream_edition.resume_delivery(
                run, tmp_path / "out", request, trusted_event=ledger.head()["hash"]
            )
        assert refused.value.code == "budget_exceeded"
        assert run.state.phase == "attest_publication"
