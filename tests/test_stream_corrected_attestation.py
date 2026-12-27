"""Corrected receipts bind the fresh full pass and predecessor identities."""

import pytest

from bettong import stream_corrected
from bettong.canonical import digest_of
from bettong.errors import BettongError


def h(s):
    return digest_of(s)


def fixture():
    pins = {
        k: h(k)
        for k in (
            "supersedes",
            "stream_selection",
            "stream_transition",
            "stream_agreements",
            "results_started",
            "stream_results",
        )
    }
    claims = ("daily-max", "daily-mean")
    body = {
        "schema": "bettong.hourly-corrected-claim/1",
        "contract": h("contract"),
        "engine": h("engine"),
        "edition": h("edition"),
        "supersedes": h("prior claim"),
        "transition": {"selection": pins["stream_selection"]},
        "evidence_csv": {"digest": h("csv")},
        "audit": {
            "second_reader": {"rows": {"daily": 2, "hourly": 48}},
            "counts": {"processed": 4},
            "claims": {k: {"compatible": 2, "contradictory": 0} for k in claims},
        },
    }
    manifest = {
        "schema": "bettong.hourly-corrected-candidate/1",
        "claim": body,
        "bindings": pins,
        "claim_digest": digest_of(body),
    }
    event = {
        "hash": h("event"),
        "engine": body["engine"],
        "inputs": {"contract": body["contract"], **pins},
        "outputs": {
            "claim": manifest["claim_digest"],
            "stream_candidate": digest_of(manifest),
            "build_publication_candidate_charge": h("candidate charge"),
        },
    }
    bound = digest_of(
        [
            body["edition"],
            manifest["claim_digest"],
            event["hash"],
            pins["stream_agreements"],
            pins["results_started"],
            pins["stream_results"],
        ]
    )
    sample = {
        "candidate": manifest["claim_digest"],
        "head": event["hash"],
        "binding": bound,
        "population": body["edition"],
        "algorithm": "bettong.uniform-ordinal-shake256/1",
        "selected": h("selected"),
        "salt": h("salt"),
        "reference": h("reference"),
        "exclusions": [],
        "units": 2,
        "pairs": 4,
        "by_claim": {k: {"attempted": 2, "completed": 2, "excluded": 0} for k in claims},
        "lean": {
            "checker": h("checker"),
            "algorithm": "bettong.hourly-first-eligible/1",
            "selected": h("lean selection"),
            "questions": h("questions"),
            "other_units": 2,
            "checked": 4,
            "by_claim": {
                k: {"attempted": 2, "completed": 2, "excluded": 0, "contradictions": 0} for k in claims
            },
        },
    }
    return [
        manifest,
        event,
        sample,
        {"parts": 1, "units": 2, "hourly_rows": 48},
        "fresh",
        {"seq": 3, "hash": h("event")},
        h("checker"),
    ]


def test_receipt_exposes_corrected_bindings():
    args = fixture()
    receipt = stream_corrected.verification_receipt(*args)
    manifest, event, sample, reread, session, head, _ = args
    assert receipt["schema"] == "bettong.hourly-corrected-verification/1"
    assert receipt["predecessor"] == {
        "edition": manifest["bindings"]["supersedes"],
        "claim": manifest["claim"]["supersedes"],
    }
    assert receipt["transition"] == manifest["bindings"]["stream_transition"]
    assert receipt["agreements"] == manifest["bindings"]["stream_agreements"]
    assert receipt["evidence_csv"] == manifest["claim"]["evidence_csv"]
    assert receipt["candidate"] == digest_of(manifest) and receipt["ledger_ref"] == event["hash"]
    assert receipt["sample"] == sample and receipt["reread"] == reread and receipt["head"] == head
    assert receipt["session"] == session and receipt["recomputed"] == 4


@pytest.mark.parametrize(
    "fault",
    [
        "schema",
        "supersedes",
        "selection",
        "inputs",
        "charge",
        "parts_zero",
        "parts_bool",
        "units",
        "hourly",
        "sample_none",
        "salt",
        "selection_digest",
        "binding",
        "sample_head",
        "pairs",
        "excluded",
        "claim_count",
        "lean_checker",
        "lean_questions",
        "lean_count",
        "lean_excluded",
    ],
)
def test_damage_is_refused(fault):
    args = fixture()
    manifest, event, sample, reread, _, _, _ = args
    if fault == "schema":
        manifest["schema"] = "wrong"
    elif fault == "supersedes":
        manifest["claim"]["supersedes"] = "invalid"
    elif fault == "selection":
        manifest["claim"]["transition"]["selection"] = h("wrong")
    elif fault == "inputs":
        event["inputs"]["stream_transition"] = h("wrong")
    elif fault == "charge":
        event["outputs"]["build_publication_candidate_charge"] = "invalid"
    elif fault == "parts_zero":
        reread["parts"] = 0
    elif fault == "parts_bool":
        reread["parts"] = True
    elif fault == "units":
        reread["units"] = 1
    elif fault == "hourly":
        reread["hourly_rows"] = 47
    elif fault == "sample_none":
        args[2] = None
    elif fault == "salt":
        sample["salt"] = "invalid"
    elif fault == "selection_digest":
        sample["selected"] = "invalid"
    elif fault == "binding":
        sample["binding"] = h("wrong")
    elif fault == "sample_head":
        sample["head"] = h("wrong")
    elif fault == "pairs":
        sample["pairs"] = 3
    elif fault == "excluded":
        sample["exclusions"] = ["unit"]
    elif fault == "claim_count":
        sample["by_claim"]["daily-max"]["completed"] = 1
    elif fault == "lean_checker":
        sample["lean"]["checker"] = h("wrong")
    elif fault == "lean_questions":
        sample["lean"]["questions"] = "invalid"
    elif fault == "lean_count":
        sample["lean"]["checked"] = 3
    else:
        sample["lean"]["by_claim"]["daily-max"]["excluded"] = 1
    with pytest.raises(BettongError) as error:
        stream_corrected.verification_receipt(*args)
    assert error.value.code == "stream_mismatch"


def test_manifest_captures_original_review_head_before_verifier_draw(tmp_path, monkeypatch):
    import time
    from types import SimpleNamespace

    from bettong import findings, pipeline, stream_audit

    terminal = {"seq": 1, "hash": h("terminal")}
    review = {"seq": 2, "hash": h("review")}
    committed = {"seq": 3, "hash": h("commit"), "phase": "build_publication_candidate"}
    events = [terminal, review, committed]
    head = {"seq": 3, "hash": committed["hash"]}
    verification = stream_audit.Verification(events, committed, lambda _: None)
    request = SimpleNamespace(
        terminal=terminal["hash"],
        head=head["hash"],
        prior=SimpleNamespace(deadline=time.monotonic() + 30, reserve=lambda _: None),
    )
    run = SimpleNamespace(
        ledger=SimpleNamespace(events=lambda: events, head=lambda: head),
        _judged_on=head,
        actor=SimpleNamespace(session_id="verifier"),
        contract={},
        store=SimpleNamespace(root=tmp_path / "data"),
        adapters=SimpleNamespace(formatter=None),
    )

    def select(*args, **kwargs):
        assert kwargs["verification"] is verification
        verification.sample = {"done": True}
        return [], []

    def build(store, contract, pins, reviews, bound, deadline, **kwargs):
        assert verification.sample == {"done": True}
        return {"head": bound}

    monkeypatch.setattr(pipeline, "_proofs", lambda *a: iter([terminal]))
    monkeypatch.setattr(pipeline, "_established", lambda *a: {})
    monkeypatch.setattr(pipeline, "_restrictions", lambda *a: [])
    monkeypatch.setattr(pipeline, "_time_left", lambda *a: 20)
    monkeypatch.setattr(pipeline, "_stream_selected", select)
    monkeypatch.setattr(findings, "rulings", lambda *a: {})
    monkeypatch.setattr(findings, "judge_corrected_hourly", lambda *a, **kw: {})
    monkeypatch.setattr(stream_corrected, "build", build)
    assert pipeline._corrected_manifest(run, request, verification) == {"head": review}
    with pytest.raises(BettongError):
        verification.before(events)
