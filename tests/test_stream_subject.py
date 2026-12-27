"""A verifier must attest the exact committed hourly candidate in a fresh session."""

from types import SimpleNamespace

import pytest

from bettong import stream_subject
from bettong.canonical import digest_of
from bettong.errors import BettongError


def h(label):
    return digest_of(label)


@pytest.fixture(autouse=True)
def pinned_engine(monkeypatch):
    monkeypatch.setattr(
        stream_subject.native, "binding", lambda contract: SimpleNamespace(sha256=h("engine"))
    )
    monkeypatch.setattr(stream_subject.stream_plan, "hourly_plan", lambda contract: {"digest": h("plan")})


def subject():
    contract = {"content_sha256": h("contract"), "investigation": "synthetic"}
    base = {
        name: h(name)
        for name in (
            "example",
            "example_file",
            "registry",
            "results_started",
            "second_reader_program",
            "sources",
            "stream_agreements",
            "stream_columns",
            "stream_edition",
            "stream_frame",
            "stream_inventory",
            "stream_results",
            "stream_truth",
            "stream_audit",
        )
    }
    qualified = {"review": h("review"), "stream_qualification": h("qualification")}
    inputs = {"contract": contract["content_sha256"], **base, **qualified}
    actor = {"role": "operator", "agent_id": "operator", "session_id": "operator-session"}
    predecessor = {"seq": 3, "hash": h("predecessor")}
    claim = {
        "schema": "bettong.hourly-claim/1",
        "contract": contract["content_sha256"],
        "engine": h("engine"),
        "plan": h("plan"),
        "selection": qualified["review"],
        "inputs": {
            k: base[k] for k in ("sources", "registry", "stream_inventory", "stream_frame", "stream_truth")
        },
        "results": h("logical-results"),
        "supersedes": None,
    }
    manifest = {
        "schema": "bettong.hourly-candidate/1",
        "status": "candidate",
        "claim": claim,
        "claim_digest": digest_of(claim),
        "head": predecessor,
        "bindings": {**base, **qualified},
    }
    outputs = {
        "claim": digest_of(claim),
        "stream_candidate": digest_of(manifest),
        "stream_checkpoint": h("checkpoint"),
    }
    proof = {
        "phase": "qualify_investigation",
        "status": "ok",
        "actor": actor,
        "seq": 2,
        "hash": h("qualification-event"),
        "investigation": "synthetic",
        "engine": h("engine"),
        "inputs": {"contract": contract["content_sha256"], **base},
        "outputs": qualified,
    }
    review = {
        "phase": "review_contradictions",
        "status": "ok",
        "seq": 3,
        "hash": predecessor["hash"],
        "actor": {"role": "falsifier", "session_id": "reviewer"},
    }
    candidate = {
        "phase": "build_publication_candidate",
        "status": "ok",
        "actor": actor,
        "seq": 4,
        "hash": h("candidate-event"),
        "prev_hash": predecessor["hash"],
        "engine": claim["engine"],
        "investigation": "synthetic",
        "inputs": inputs,
        "outputs": outputs,
    }
    pins = {**base, **qualified, **outputs}
    initial = {"phase": "freeze", "status": "ok", "seq": 1, "hash": h("initial"), "actor": actor}
    return (
        [initial, proof, review, candidate],
        pins,
        contract,
        manifest,
        outputs["claim"],
        {"seq": candidate["seq"], "hash": candidate["hash"]},
        "fresh-verifier",
    )


def check(args):
    return stream_subject.validate(*args)


def test_exact_candidate_is_returned():
    args = subject()
    assert check(args) == args[0][-1]


@pytest.mark.parametrize(
    "code",
    ["interrupted", "write_failed", "candidate_mismatch", "same_session", "stream_formatter_unsupported"],
)
def test_refused_attestation_retry_may_follow_candidate(code):
    events, pins, contract, manifest, claim, head, session = subject()
    events.append(
        {
            "phase": "attest_publication",
            "status": "failed",
            "error": {"code": code},
            "action": "check hourly formatter"
            if code == "stream_formatter_unsupported"
            else "check hourly commitment",
            "actor": {"role": "verifier", "session_id": "previous-verifier"},
            "inputs": {"contract": contract["content_sha256"], **pins},
            "outputs": {},
            "investigation": contract["investigation"],
            "engine": h("engine"),
        }
    )
    args = events, pins, contract, manifest, claim, head, session
    assert check(args) == events[-2]
    if code in ("candidate_mismatch", "same_session", "stream_formatter_unsupported"):
        events[-1]["action"] = "verify hourly evidence"
        with pytest.raises(BettongError):
            check(args)


@pytest.mark.parametrize(
    "fault",
    [
        "no_candidate",
        "failed_candidate",
        "wrong_role",
        "candidate_input",
        "candidate_output",
        "extra_candidate_output",
        "missing_qualification",
        "failed_qualification",
        "qualification_input",
        "qualification_output",
        "manifest_schema",
        "manifest_status",
        "manifest_head_hash",
        "manifest_head_seq",
        "manifest_binding",
        "manifest_extra_binding",
        "manifest_claim_digest",
        "manifest_claim_contract",
        "manifest_claim_engine",
        "manifest_claim_selection",
        "trusted_claim",
        "trusted_head_hash",
        "trusted_head_seq",
        "pin_result",
        "pin_candidate",
        "pin_checkpoint",
    ],
)
def test_substitution_or_missing_commitment_is_refused(fault):
    args = list(subject())
    events, pins, contract, manifest, claim, head, session = args
    _, proof, _, candidate = events
    if fault == "no_candidate":
        events.pop()
    elif fault == "failed_candidate":
        candidate["status"] = "failed"
    elif fault == "wrong_role":
        candidate["actor"]["role"] = "falsifier"
    elif fault == "candidate_input":
        candidate["inputs"]["stream_results"] = h("substitution")
    elif fault == "candidate_output":
        candidate["outputs"]["claim"] = h("substitution")
    elif fault == "extra_candidate_output":
        candidate["outputs"]["extra"] = h("extra")
    elif fault == "missing_qualification":
        events.pop(1)
    elif fault == "failed_qualification":
        proof["status"] = "failed"
    elif fault == "qualification_input":
        proof["inputs"]["stream_results"] = h("substitution")
    elif fault == "qualification_output":
        proof["outputs"]["review"] = h("substitution")
    elif fault == "manifest_schema":
        manifest["schema"] = "bettong.hourly-candidate/0"
    elif fault == "manifest_status":
        manifest["status"] = "published"
    elif fault.startswith("manifest_head_"):
        manifest["head"][fault.removeprefix("manifest_head_")] = 2 if fault.endswith("seq") else h("other")
    elif fault == "manifest_binding":
        manifest["bindings"]["stream_results"] = h("substitution")
    elif fault == "manifest_extra_binding":
        manifest["bindings"]["extra"] = h("extra")
    elif fault == "manifest_claim_digest":
        manifest["claim_digest"] = h("substitution")
    elif fault.startswith("manifest_claim_"):
        manifest["claim"][fault.removeprefix("manifest_claim_")] = h("substitution")
    elif fault == "trusted_claim":
        args[4] = h("other-claim")
    elif fault.startswith("trusted_head_"):
        head[fault.removeprefix("trusted_head_")] = 3 if fault.endswith("seq") else h("other")
    elif fault.startswith("pin_"):
        key = {
            "pin_result": "stream_results",
            "pin_candidate": "stream_candidate",
            "pin_checkpoint": "stream_checkpoint",
        }[fault]
        pins[key] = h("substitution")
    # Re-seal the mutated asset so semantic checks, rather than only an outer hash, must reject it.
    if fault.startswith("manifest_") and fault != "manifest_claim_digest":
        if fault.startswith("manifest_claim_"):
            manifest["claim_digest"] = digest_of(manifest["claim"])
            args[4] = manifest["claim_digest"]
            pins["claim"] = args[4]
            candidate["outputs"]["claim"] = args[4]
        pins["stream_candidate"] = digest_of(manifest)
        candidate["outputs"]["stream_candidate"] = pins["stream_candidate"]
    with pytest.raises(BettongError) as error:
        check(args)
    assert error.value.code == "stream_mismatch"


@pytest.mark.parametrize(
    "fault", ["success", "other_phase", "operator", "wrong_inputs", "missing_input", "outputs"]
)
def test_only_empty_verifier_attestation_failure_is_ignorable(fault):
    events, pins, contract, manifest, claim, head, session = subject()
    attempt = {
        "phase": "attest_publication",
        "status": "failed",
        "error": {"code": "interrupted"},
        "actor": {"role": "verifier", "session_id": "previous-verifier"},
        "inputs": {"contract": contract["content_sha256"], **pins},
        "outputs": {},
        "investigation": contract["investigation"],
        "engine": h("engine"),
    }
    if fault == "success":
        attempt["status"] = "ok"
    elif fault == "other_phase":
        attempt["phase"] = "promote"
    elif fault == "operator":
        attempt["actor"]["role"] = "operator"
    elif fault == "wrong_inputs":
        attempt["inputs"]["claim"] = h("wrong")
    elif fault == "missing_input":
        del attempt["inputs"]["stream_candidate"]
    else:
        attempt["outputs"]["attestation"] = h("partial")
    events.append(attempt)
    with pytest.raises(BettongError) as error:
        check((events, pins, contract, manifest, claim, head, session))
    assert error.value.code == "stream_mismatch"


@pytest.mark.parametrize("index", [0, 1, 2, 3])
def test_verifier_session_must_not_appear_in_any_prior_event(index):
    args = list(subject())
    args[6] = args[0][index]["actor"]["session_id"]
    with pytest.raises(BettongError) as error:
        check(args)
    assert error.value.code == "same_session"


@pytest.mark.parametrize("field", ["sources", "registry", "stream_inventory", "stream_frame", "stream_truth"])
def test_resealed_logical_input_substitution_is_refused(field):
    events, pins, contract, manifest, _, head, session = subject()
    manifest["claim"]["inputs"][field] = h("wrong logical input")
    claim = digest_of(manifest["claim"])
    manifest["claim_digest"] = claim
    pins["claim"] = claim
    pins["stream_candidate"] = digest_of(manifest)
    events[-1]["outputs"] = {k: pins[k] for k in ("claim", "stream_candidate", "stream_checkpoint")}
    with pytest.raises(BettongError) as error:
        check((events, pins, contract, manifest, claim, head, session))
    assert error.value.code == "stream_mismatch"


@pytest.mark.parametrize(
    "phase,status",
    [
        ("build_publication_candidate", "ok"),
        ("attest_publication", "ok"),
        ("open_correction", "failed"),
        ("promote_publication", "ok"),
    ],
)
def test_disallowed_prior_history_is_refused(phase, status):
    args = subject()
    args[0][0]["phase"] = phase
    args[0][0]["status"] = status
    with pytest.raises(BettongError) as error:
        check(args)
    assert error.value.code == "stream_mismatch"


@pytest.mark.parametrize("session", ["", None])
def test_missing_session_is_refused(session):
    args = list(subject())
    args[6] = session
    with pytest.raises(BettongError) as error:
        check(args)
    assert error.value.code == "stream_mismatch"


@pytest.mark.parametrize(
    "status,code",
    [
        ("failed", "stream_mismatch"),
        ("failed", "readers_disagree"),
        ("failed", "lean_failed"),
        ("failed", "internal"),
        ("failed", "unknown_failure"),
        ("failed", None),
        ("blocked", "interrupted"),
        ("blocked", "candidate_mismatch"),
    ],
)
def test_substantive_or_unknown_failure_cannot_be_redrawn(status, code):
    events, pins, contract, manifest, claim, head, session = subject()
    attempt = {
        "phase": "attest_publication",
        "status": status,
        "actor": {"role": "verifier", "session_id": "previous-verifier"},
        "inputs": {"contract": contract["content_sha256"], **pins},
        "outputs": {},
        "investigation": contract["investigation"],
        "engine": h("engine"),
    }
    if code is not None:
        attempt["error"] = {"code": code}
    events.append(attempt)
    with pytest.raises(BettongError) as error:
        check((events, pins, contract, manifest, claim, head, session))
    assert error.value.code == "stream_mismatch"
