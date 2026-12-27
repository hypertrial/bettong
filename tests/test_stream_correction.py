"""Correction setup accepts only the exact approved ledger suffix."""

import copy

import pytest
from instances import contract as make_contract

from bettong.contracts import rules_digest
from bettong.errors import BettongError
from bettong.stream_correction import _setup as _raw_setup


def _setup(events, contract, promotion, head):
    import hashlib

    def h(value):
        return hashlib.sha256(value.encode()).hexdigest()

    events = copy.deepcopy(events)
    for index, event in enumerate(events, 1):
        event["seq"] = index
        event["hash"] = h(event["hash"])
        if "example_event" in event["inputs"]:
            event["inputs"]["example_event"] = h(event["inputs"]["example_event"])
    return _raw_setup(events, contract, h(promotion), h(head))


@pytest.fixture
def scenario():
    contract = make_contract()
    contract.update(version=2, content_sha256="c" * 64, extensions={"x_native": {"binary": "b" * 64}})
    example = contract["example"]["sha256"]
    rules = rules_digest(contract)

    def event(phase, hash_, role, *, status="ok", inputs=None, outputs=None, action=""):
        return {
            "phase": phase,
            "hash": hash_,
            "investigation": contract["investigation"],
            "engine": "b" * 64,
            "actor": {"role": role, "agent_id": role, "session_id": role},
            "status": status,
            "inputs": inputs or {},
            "outputs": outputs or {},
            "action": action,
        }

    recorded = event(
        "record_example",
        "example-event",
        "scaffolder",
        inputs={"contract": contract["content_sha256"]},
        outputs={"example": example, "rules_digest": rules},
    )
    promoted = event("promote_publication", "promotion", "operator")
    frozen = event(
        "freeze_contract",
        "freeze",
        "operator",
        action="freeze version 2",
        inputs={
            "draft": contract["content_sha256"],
            "example": example,
            "rules_digest": rules,
            "example_event": "example-event",
        },
        outputs={"contract": contract["content_sha256"]},
    )
    return contract, recorded, promoted, frozen, event


def test_reused_example_and_failed_retries_are_accepted(scenario):
    contract, example, promotion, freeze, event = scenario
    retry = event(
        "open_correction",
        "retry",
        "operator",
        status="failed",
        inputs={"contract": contract["content_sha256"]},
    )
    events = [example, promotion, freeze, retry]
    assert len(_setup(events, contract, "promotion", "retry")) == 2


def test_new_example_after_promotion_is_accepted(scenario):
    contract, example, promotion, freeze, _ = scenario
    assert len(_setup([promotion, example, freeze], contract, "promotion", "freeze")) == 1


@pytest.mark.parametrize(
    "fault",
    [
        "head",
        "promotion_hash",
        "promotion_failed",
        "duplicate_promotion",
        "extra_activity",
        "extra_marker",
        "freeze_actor",
        "example_actor",
        "freeze_failed",
        "freeze_action",
        "freeze_draft",
        "freeze_example",
        "freeze_rules",
        "freeze_event",
        "freeze_output",
        "freeze_extra_input",
        "freeze_extra_output",
        "example_output",
        "example_status",
        "retry_actor",
        "retry_output",
        "retry_contract",
        "retry_success",
        "investigation",
        "engine",
        "missing_freeze",
        "missing_example",
        "example_after_freeze",
    ],
)
def test_setup_rejects_untrusted_or_unexpected_history(scenario, fault):
    contract, example, promotion, freeze, event = copy.deepcopy(scenario)
    events = [promotion, example, freeze]
    head, trusted = "freeze", "promotion"
    if fault == "head":
        head = "stale"
    elif fault == "promotion_hash":
        trusted = "different"
    elif fault == "promotion_failed":
        promotion["status"] = "failed"
    elif fault == "duplicate_promotion":
        events.insert(0, event("promote_publication", "earlier", "operator"))
    elif fault == "extra_activity":
        events.append(event("decode_population", "extra", "operator"))
        head = "extra"
    elif fault == "extra_marker":
        events.insert(1, event("results_started", "extra", "operator"))
    elif fault == "freeze_actor":
        freeze["actor"]["role"] = "verifier"
    elif fault == "example_actor":
        example["actor"]["role"] = "operator"
    elif fault == "freeze_failed":
        freeze["status"] = "failed"
    elif fault == "freeze_action":
        freeze["action"] = "freeze version 1"
    elif fault == "freeze_draft":
        freeze["inputs"]["draft"] = "wrong"
    elif fault == "freeze_example":
        freeze["inputs"]["example"] = "wrong"
    elif fault == "freeze_rules":
        freeze["inputs"]["rules_digest"] = "wrong"
    elif fault == "freeze_event":
        freeze["inputs"]["example_event"] = "wrong"
    elif fault == "freeze_output":
        freeze["outputs"]["contract"] = "wrong"
    elif fault == "freeze_extra_input":
        freeze["inputs"]["extra"] = "value"
    elif fault == "freeze_extra_output":
        freeze["outputs"]["extra"] = "value"
    elif fault == "example_output":
        example["outputs"]["rules_digest"] = "wrong"
    elif fault == "example_status":
        example["status"] = "failed"
    elif fault.startswith("retry_"):
        retry = event(
            "open_correction",
            "retry",
            "operator",
            status="failed",
            inputs={"contract": contract["content_sha256"]},
        )
        if fault == "retry_actor":
            retry["actor"]["role"] = "verifier"
        elif fault == "retry_output":
            retry["outputs"] = {"supersedes": "edition"}
        elif fault == "retry_contract":
            retry["inputs"]["contract"] = "wrong"
        else:
            retry["status"] = "ok"
        events.append(retry)
        head = "retry"
    elif fault == "investigation":
        promotion["investigation"] = "other"
    elif fault == "engine":
        example["engine"] = "different"
    elif fault == "missing_freeze":
        events.remove(freeze)
        head = "example-event"
    elif fault == "missing_example":
        events.remove(example)
    elif fault == "example_after_freeze":
        events = [promotion, freeze, example]
        head = "example-event"
    with pytest.raises(BettongError):
        _setup(events, contract, trusted, head)


def test_freezing_exploratory_draft_after_recording_example(scenario):
    from bettong.contracts import contract_content_sha256

    contract, example, promotion, freeze, _ = scenario
    draft = {**contract, "mode": "exploratory"}
    freeze["inputs"]["draft"] = contract_content_sha256(draft)
    example["inputs"]["contract"] = contract_content_sha256(
        {k: v for k, v in draft.items() if k != "example"}
    )
    assert len(_setup([promotion, example, freeze], contract, "promotion", "freeze")) == 1
    example["outputs"]["rules_digest"] = freeze["inputs"]["rules_digest"] = "0" * 64
    with pytest.raises(BettongError):
        _setup([promotion, example, freeze], contract, "promotion", "freeze")


def test_prefix_reservation_excludes_later_events_and_refuses_before_writes(monkeypatch):
    import time
    from types import SimpleNamespace

    from bettong import stream_correction

    charged = []
    request = SimpleNamespace(deadline=time.monotonic() + 30, reserve=charged.append)
    length = 16 << 20
    monkeypatch.setattr(stream_correction, "canonical_json_bytes", lambda e: range(e["size"]))
    prefix = [{"size": length - 2}]
    stream_correction._reserve_opening(prefix, request)
    stream_correction._reserve_opening([{"size": length - 1}], request)
    with pytest.raises(BettongError):
        stream_correction._reserve_opening(prefix + [{"size": 1}], request)
    assert charged == [64 << 20, 64 << 20]
