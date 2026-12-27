"""A corrected subject is bound to the promoted predecessor and charged candidate."""

from types import SimpleNamespace

import pytest
from test_stream_subject import h
from test_stream_subject import subject as first_subject

from bettong import stream_corrected_subject
from bettong.canonical import digest_of
from bettong.errors import BettongError


@pytest.fixture(autouse=True)
def bindings(monkeypatch):
    monkeypatch.setattr(
        stream_corrected_subject.native, "binding", lambda _: SimpleNamespace(sha256=h("engine"))
    )
    monkeypatch.setattr(stream_corrected_subject.stream_plan, "hourly_plan", lambda _: {"digest": h("plan")})


def subject():
    events, pins, contract, manifest, _, _, session = first_subject()
    proof, review, candidate = events[1:]
    pins.pop("stream_checkpoint")
    additions = {
        k: h(k)
        for k in (
            "supersedes",
            "stream_history",
            "stream_selection",
            "correction_checkpoint",
            "stream_transition",
            "check_population_charge",
            "build_audit_report_charge",
        )
    }
    pins.update(additions)
    inputs = {k: v for k, v in pins.items() if k not in ("claim", "stream_candidate")}
    proof["inputs"] = {
        "contract": contract["content_sha256"],
        **{k: v for k, v in inputs.items() if k not in ("review", "stream_qualification")},
    }
    proof["outputs"] = {
        "review": pins["review"],
        "stream_qualification": pins["stream_qualification"],
        "qualify_investigation_charge": h("qualification charge"),
    }
    inputs["qualify_investigation_charge"] = proof["outputs"]["qualify_investigation_charge"]
    pins.update(proof["outputs"])
    prior_claim = h("prior claim")
    promote = {
        "phase": "promote_publication",
        "status": "ok",
        "seq": 1,
        "hash": h("promotion"),
        "actor": {"role": "operator", "session_id": "promotion"},
        "engine": h("engine"),
        "investigation": contract["investigation"],
        "inputs": {"contract": h("prior contract")},
        "outputs": {
            "claim": prior_claim,
            "edition": pins["supersedes"],
            "delivery_checkpoint": h("delivery"),
            "destination": h("destination"),
        },
    }
    opening = {
        "phase": "open_correction",
        "status": "ok",
        "seq": 2,
        "hash": h("opening"),
        "actor": {"role": "operator", "session_id": "opening"},
        "inputs": {"contract": contract["content_sha256"]},
        "outputs": {k: pins[k] for k in ("supersedes", "stream_history", "correction_checkpoint")},
        "engine": h("engine"),
        "investigation": contract["investigation"],
    }
    proof.update(seq=3, hash=h("qualification"))
    review.update(seq=4, hash=h("review event"))
    manifest.update(
        schema="bettong.hourly-corrected-candidate/1",
        head={"seq": 4, "hash": review["hash"]},
        bindings=inputs.copy(),
    )
    manifest["claim"].update(
        schema="bettong.hourly-corrected-claim/1",
        supersedes=prior_claim,
        transition={
            "selection": pins["stream_selection"],
            "previous_results": h("prior results"),
            "previous_golden": h("golden"),
            "previous_contract": h("prior contract"),
            "previous_reviews": h("prior reviews"),
        },
    )
    manifest["claim_digest"] = digest_of(manifest["claim"])
    pins["claim"] = manifest["claim_digest"]
    pins["stream_candidate"] = digest_of(manifest)
    pins["build_publication_candidate_charge"] = h("candidate charge")
    candidate.update(
        seq=5,
        prev_hash=review["hash"],
        inputs={"contract": contract["content_sha256"], **inputs},
        outputs={k: pins[k] for k in ("claim", "stream_candidate", "build_publication_candidate_charge")},
    )
    return (
        [promote, opening, proof, review, candidate],
        pins,
        contract,
        manifest,
        pins["claim"],
        {"seq": 5, "hash": candidate["hash"]},
        session,
    )


def test_corrected_subject_is_returned():
    args = subject()
    assert stream_corrected_subject.validate(*args) == args[0][-1]


@pytest.mark.parametrize(
    "fault",
    [
        "head",
        "claim",
        "operator",
        "candidate_input",
        "charge",
        "opening",
        "predecessor",
        "prior_claim",
        "transition",
        "qualification",
    ],
)
def test_altered_identity_is_refused(fault):
    args = list(subject())
    events, pins, contract, manifest, claim, head, session = args
    if fault == "head":
        head["hash"] = h("wrong")
    elif fault == "claim":
        args[4] = h("wrong")
    elif fault == "operator":
        events[-1]["actor"]["role"] = "verifier"
    elif fault == "candidate_input":
        events[-1]["inputs"]["stream_results"] = h("wrong")
    elif fault == "charge":
        events[-1]["outputs"]["build_publication_candidate_charge"] = h("wrong")
    elif fault == "opening":
        events[1]["outputs"]["stream_history"] = h("wrong")
    elif fault == "predecessor":
        events[0]["outputs"]["edition"] = h("wrong")
    elif fault == "qualification":
        events[2]["status"] = "failed"
    else:
        if fault == "prior_claim":
            manifest["claim"]["supersedes"] = h("wrong")
        else:
            manifest["claim"]["transition"]["selection"] = h("wrong")
        manifest["claim_digest"] = digest_of(manifest["claim"])
        args[4] = pins["claim"] = manifest["claim_digest"]
        pins["stream_candidate"] = digest_of(manifest)
        events[-1]["outputs"].update(claim=pins["claim"], stream_candidate=pins["stream_candidate"])
    with pytest.raises(BettongError) as error:
        stream_corrected_subject.validate(*args)
    assert error.value.code == "stream_mismatch"


def retry(args, code="interrupted"):
    events, pins, contract, _, _, _, _ = args
    event = {
        "phase": "attest_publication",
        "status": "failed",
        "error": {"code": code},
        "actor": {"role": "verifier", "session_id": "earlier-verifier"},
        "inputs": {"contract": contract["content_sha256"], **pins},
        "outputs": {"attest_publication_charge": h("attest charge")},
        "engine": h("engine"),
        "investigation": contract["investigation"],
    }
    events.append(event)
    return event


@pytest.mark.parametrize("code", ["interrupted", "write_failed", "store_cap_exceeded"])
def test_charged_infrastructure_retry(code):
    args = subject()
    retry(args, code)
    assert stream_corrected_subject.validate(*args) == args[0][-2]


@pytest.mark.parametrize(
    "fault",
    [
        "blocked",
        "success",
        "role",
        "missing_charge",
        "extra_output",
        "wrong_inputs",
        "substantive",
        "missing_error",
    ],
)
def test_bad_retry_refused(fault):
    args = subject()
    event = retry(args)
    if fault == "blocked":
        event["status"] = "blocked"
    elif fault == "success":
        event["status"] = "ok"
    elif fault == "role":
        event["actor"]["role"] = "operator"
    elif fault == "missing_charge":
        event["outputs"] = {}
    elif fault == "extra_output":
        event["outputs"]["attestation"] = h("partial")
    elif fault == "wrong_inputs":
        event["inputs"]["claim"] = h("wrong")
    elif fault == "substantive":
        event["error"]["code"] = "stream_mismatch"
    else:
        del event["error"]
    with pytest.raises(BettongError) as error:
        stream_corrected_subject.validate(*args)
    assert error.value.code == "stream_mismatch"


def test_session_must_be_fresh():
    args = list(subject())
    args[6] = args[0][1]["actor"]["session_id"]
    with pytest.raises(BettongError) as error:
        stream_corrected_subject.validate(*args)
    assert error.value.code == "same_session"


def test_formatter_refusal_requires_matching_action():
    args = subject()
    event = retry(args, "stream_formatter_unsupported")
    event["action"] = "check hourly formatter"
    assert stream_corrected_subject.validate(*args) == args[0][-2]
    event["action"] = "other"
    with pytest.raises(BettongError) as error:
        stream_corrected_subject.validate(*args)
    assert error.value.code == "stream_mismatch"


def test_retry_session_cannot_reuse_prior_actor():
    args = subject()
    event = retry(args)
    event["actor"]["session_id"] = args[0][1]["actor"]["session_id"]
    with pytest.raises(BettongError) as error:
        stream_corrected_subject.validate(*args)
    assert error.value.code == "stream_mismatch"


@pytest.mark.parametrize("field", ["engine", "investigation", "contract", "role"])
def test_promoted_predecessor_metadata_is_bound(field):
    args = subject()
    promotion = args[0][0]
    if field == "contract":
        promotion["inputs"]["contract"] = h("wrong")
    elif field == "role":
        promotion["actor"]["role"] = "verifier"
    else:
        promotion[field] = h("wrong")
    with pytest.raises(BettongError) as error:
        stream_corrected_subject.validate(*args)
    assert error.value.code == "stream_mismatch"
