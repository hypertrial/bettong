"""Externally anchored validation of the charged corrected review suffix."""

import time
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from bettong import findings, stream_correction, stream_kit, stream_plan, stream_promoted, stream_successor
from bettong.canonical import digest_of
from bettong.errors import PolicyDeniedError
from bettong.ledger import RunState
from bettong.policy import Usage
from bettong.stream import _hash, _require

if TYPE_CHECKING:
    from bettong.pipeline import Run


@dataclass(frozen=True)
class Request:
    prior: stream_correction.Request
    terminal: str
    head: str


def with_capacity(request: Request) -> Request:
    """Translate only a reservation callback refusal, never an evidence read failure."""

    def reserve(size: int) -> None:
        try:
            request.prior.reserve(size)
        except OSError:
            raise PolicyDeniedError(
                "Insufficient private scratch capacity.",
                code="store_cap_exceeded",
                retryable=True,
            ) from None

    return replace(request, prior=replace(request.prior, reserve=reserve))


def _role(phase: str) -> str:
    if phase == "attest_publication":
        return "verifier"
    if phase in ("review_sheets", "review_contradictions"):
        return "falsifier"
    return "operator"


def _attested(
    run: "Run", events: list[dict[str, Any]], pins: dict[str, str], candidate: dict[str, Any]
) -> None:
    """Reconcile a charged verifier event before accepting recovery of its state."""
    from bettong import stream_candidate, stream_corrected, stream_corrected_subject

    event = events[-1]
    receipt = run.store.get_asset(event["outputs"]["stream_verification"])
    manifest = run.store.get_asset(pins["stream_candidate"])
    session = event["actor"]["session_id"]
    expected = stream_corrected_subject.validate(
        events[:-1],
        pins,
        run.contract,
        manifest,
        pins["claim"],
        {"seq": candidate["seq"], "hash": candidate["hash"]},
        session,
    )
    _require(expected == candidate)
    audit = manifest["claim"]["audit"]
    inventory = run.store.get_asset(pins["stream_inventory"])
    counts = {
        "units": audit["second_reader"]["rows"]["daily"],
        "hourly_rows": audit["second_reader"]["rows"]["hourly"],
        "parts": len(inventory["parts"]),
    }
    rebuilt = stream_corrected.verification_receipt(
        manifest,
        candidate,
        receipt["sample"],
        counts,
        session,
        {"seq": event["seq"] - 1, "hash": event["prev_hash"]},
        run.contract["extensions"]["x_native"]["checker"],
    )
    stream_candidate.check_attested(rebuilt, receipt, manifest, events, candidate)


@stream_kit._guard
def require(run: "Run", request: Request, phase: str | None) -> None:
    """Validate the complete charged suffix against independently supplied anchors."""
    from bettong import pipeline

    run.store.require_writer()
    pipeline._require_contract_identity(run)
    events = run.ledger.events()
    _require(
        isinstance(request, Request)
        and isinstance(request.prior, stream_correction.Request)
        and isinstance(request.prior.trust, stream_promoted.Trust)
        and isinstance(request.prior.trust.subject, stream_kit.Trust)
        and isinstance(request.prior.delivery, Path)
        and request.prior.delivery.is_absolute()
        and _hash(request.prior.inventory)
        and callable(request.prior.reserve)
        and _hash(request.terminal)
        and _hash(request.head)
        and 0 < request.prior.deadline - time.monotonic() <= 3600
        and stream_plan.delta_mode(run.contract)
        and run.store.max_total_bytes is not None
        and run.store.get_pointer("stream_latest") == request.prior.trust.edition
        and run.store.get_pointer("latest") is None
        and run.store.get_pointer("candidate") is None
        and events
        and run.state.ledger_head == run.ledger.head() == {"seq": len(events), "hash": request.head}
    )
    terminals = [e for e in events if e["hash"] == request.terminal]
    _require(len(terminals) == 1)
    terminal = terminals[0]
    seq = terminal["seq"]
    contract, pins, marker, results = stream_successor.anchor(
        run.store, events, {"seq": seq, "hash": request.terminal}
    )
    _require(
        contract == run.contract
        and events[seq - 2]["prev_hash"] == request.prior.head
        and pins["supersedes"] == request.prior.trust.edition
    )
    opening = run.store.get_asset(pins["stream_history"])
    subject = opening["predecessor"]["subject"]
    _require(
        subject["edition"] == request.prior.trust.edition
        and subject["promotion"] == request.prior.trust.promotion
        and subject["inventory"] == request.prior.inventory
        and all(subject[k] == v for k, v in asdict(request.prior.trust.subject).items())
    )
    base = run.store.get_asset(terminal["outputs"]["check_population_charge"])
    counters = Usage.from_dict(base["counters"]).to_dict()
    known = {**pins, "results_started": marker, **terminal["outputs"]}
    current_phase = "check_population"
    qualified = None
    candidate = None
    stages = {
        "build_audit_report": {"stream_audit"},
        "qualify_investigation": {"review", "stream_qualification"},
        "review_sheets": {"review"},
        "review_contradictions": {"findings"},
        "build_publication_candidate": {"claim", "stream_candidate"},
        "attest_publication": {"stream_verification"},
    }
    nonoperators = {e["actor"]["session_id"] for e in events if e["actor"]["role"] != "operator"}
    for event in events[seq:]:
        name = event["phase"]
        _require(name in stages and event["status"] in ("ok", "failed", "blocked"))
        _require(
            event["engine"] == terminal["engine"] and event["investigation"] == contract["investigation"]
        )
        role = _role(name)
        _require(event["actor"]["role"] == role)
        if role == "falsifier":
            findings.independent(events, event["actor"]["session_id"])
        elif role == "verifier":
            _require(
                all(
                    e["actor"]["session_id"] != event["actor"]["session_id"]
                    for e in events[: event["seq"] - 1]
                )
            )
        else:
            _require(event["actor"]["session_id"] not in nonoperators)
        if name == "build_audit_report":
            _require(current_phase == "check_population")
            expected = known
        elif name == "attest_publication":
            _require(current_phase == "build_publication_candidate" and candidate is not None)
            expected = known
        elif name == "qualify_investigation":
            _require(current_phase == "build_audit_report")
            expected = known
        else:
            _require(
                qualified is not None and current_phase in ("qualify_investigation", "review_contradictions")
            )
            assert qualified is not None
            expected = qualified
        charge = name + "_charge"
        outputs = event["outputs"]
        _require(charge in outputs and all(_hash(x) for x in outputs.values()))
        saved = run.store.get_asset(outputs[charge])
        charged = Usage.from_dict(saved["counters"]).to_dict()
        _require(
            all(charged[k] >= v for k, v in counters.items())
            and saved
            == asdict(
                RunState(
                    run.state.investigation,
                    run.state.contract_content_sha256,
                    current_phase,
                    known,
                    charged,
                    {"seq": event["seq"] - 1, "hash": event["prev_hash"]},
                )
            )
        )
        counters = charged
        expected_inputs = {"contract": run.state.contract_content_sha256, **expected}
        if event["status"] == "ok":
            _require(event["inputs"] == expected_inputs and outputs.keys() == stages[name] | {charge})
            for key, pin in outputs.items():
                if key != "claim":
                    run.store.check_asset(pin)
            if name == "attest_publication":
                assert candidate is not None
                _attested(run, events[: event["seq"]], known, candidate)
            if name == "build_publication_candidate":
                candidate = event
                manifest = run.store.get_asset(outputs["stream_candidate"])
                claim = manifest["claim"]
                _require(
                    manifest["schema"] == "bettong.hourly-corrected-candidate/1"
                    and manifest["bindings"] == expected
                    and manifest["status"] == "candidate"
                    and manifest["head"] == saved["ledger_head"]
                    and manifest["claim_digest"] == outputs["claim"] == digest_of(claim)
                    and claim["schema"] == "bettong.hourly-corrected-claim/1"
                    and claim["supersedes"] == subject["claim"]
                    and claim["contract"] == contract["content_sha256"]
                    and claim["selection"] == expected["review"]
                    and claim["engine"] == terminal["engine"]
                    and claim["transition"]["selection"] == pins["stream_selection"]
                    and claim["transition"]["previous_results"] == opening["predecessor"]["results"]
                )
            if name == "review_sheets":
                _require(outputs["review"] == expected["review"])
            if name != "review_sheets":
                known = {**expected, **outputs}
                current_phase = name
                if name == "qualify_investigation":
                    qualified = known.copy()
        elif name == "qualify_investigation" and outputs.keys() != {charge}:
            _require(
                event["status"] == "blocked"
                and event["error"]["code"] == "not_qualified"
                and event["inputs"] == expected_inputs
                and outputs.keys() == stages[name] | {charge}
            )
            report = run.store.get_asset(outputs["stream_qualification"])
            run.store.check_asset(outputs["review"])
            _require(
                report["schema"] == "bettong.hourly-corrected-qualification/1"
                and report["contract"] == contract["content_sha256"]
                and report["audit"] == known["stream_audit"]
                and report["results"] == results
                and report["review"] == outputs["review"]
                and report["head"] == saved["ledger_head"]
                and type(report["failures"]) is list
                and report["failures"]
            )
        else:
            _require(
                outputs.keys() == {charge}
                and event["inputs"].items() <= expected_inputs.items()
                and (
                    name not in ("build_publication_candidate", "attest_publication")
                    or event["inputs"] == expected_inputs
                )
                and event["inputs"].get("contract") == run.state.contract_content_sha256
            )
    _require(
        current_phase == run.state.phase
        and known == run.state.digests
        and all(run.state.counters[k] >= v for k, v in counters.items())
    )
    if phase is not None:
        _require(phase in stages)
        role = _role(phase)
        _require(run.actor.role == role)
        if role == "falsifier":
            findings.independent(events, run.actor.session_id)
        elif role == "verifier":
            _require(all(e["actor"]["session_id"] != run.actor.session_id for e in events))
        else:
            _require(run.actor.session_id not in nonoperators)
        if phase == "build_audit_report":
            _require(current_phase == "check_population")
        elif phase == "attest_publication":
            _require(current_phase == "build_publication_candidate" and candidate is not None)
        elif phase == "qualify_investigation":
            _require(current_phase == "build_audit_report")
        else:
            _require(
                qualified is not None and current_phase in ("qualify_investigation", "review_contradictions")
            )


@stream_kit._guard
def resume(run: "Run", request: Request) -> None:
    """Recover exactly one synced suffix event without appending another."""
    run.store.require_writer()
    state = run.state
    events = run.ledger.events()
    _require(
        not run._commit_pending
        and state.ledger_head is not None
        and len(events) == state.ledger_head["seq"] + 1
    )
    assert state.ledger_head is not None
    event = events[-1]
    name = event["phase"]
    _require(
        event["hash"] == request.head
        and event["prev_hash"] == state.ledger_head["hash"]
        and event["actor"] == asdict(run.actor)
        and name
        in (
            "build_audit_report",
            "qualify_investigation",
            "review_sheets",
            "review_contradictions",
            "build_publication_candidate",
            "attest_publication",
        )
        and run.store.get_asset(event["outputs"][name + "_charge"]) == asdict(state)
        and run.usage.to_dict() == state.counters
    )
    head = {"seq": len(events), "hash": request.head}
    recovered = replace(state, ledger_head=head)
    if event["status"] == "ok" and name != "review_sheets":
        pins = {**event["inputs"], **event["outputs"]}
        del pins["contract"]
        recovered = replace(recovered, phase=name, digests=pins)
    with run.ledger.unchanged(head):
        run.state = recovered
        try:
            require(run, request, None)
            for key, pin in event["outputs"].items():
                if key != "claim":
                    run.store.check_asset(pin)
            recovered.save(run.state_path)
        except BaseException:
            run.state = state
            raise
