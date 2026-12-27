"""Open the first private hourly data correction against an independently held predecessor.

Opening preserves the promoted pointer. It grants no authority to decide,
publish or replace any prior result.
"""

import tempfile
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from bettong import stream_edition, stream_history, stream_kit, stream_plan, stream_promoted
from bettong.canonical import canonical_json_bytes, digest_of
from bettong.contracts import contract_content_sha256, rules_digest
from bettong.ledger import RunState
from bettong.policy import Usage
from bettong.store import Store
from bettong.stream import _hash, _require

if TYPE_CHECKING:
    from bettong.pipeline import PhaseResult, Run

Row = dict[str, Any]
_ACTION = "open private hourly correction"


@dataclass(frozen=True)
class Request:
    trust: stream_promoted.Trust
    inventory: str
    delivery: Path
    head: str
    deadline: float
    reserve: Callable[[int], None]


def _setup(events: list[Row], contract: Row, promotion: str, expected_head: str) -> list[Row]:
    """Accept only one new freeze, its optional independent example and unsuccessful opening attempts."""
    _require(events and events[-1]["hash"] == expected_head and _hash(expected_head) and _hash(promotion))
    _require(
        all(
            e["engine"] == contract["extensions"]["x_native"]["binary"]
            and e["investigation"] == contract["investigation"]
            for e in events
        )
    )
    prior = [e for e in events if e["phase"] == "promote_publication" and e["status"] == "ok"]
    _require(len(prior) == 1 and prior[0]["hash"] == promotion)
    end = prior[0]["seq"]
    suffix = events[end:]
    _require(suffix)
    author = suffix[0] if suffix[0]["phase"] == "record_example" else None
    if author is not None:
        suffix = suffix[1:]
    _require(suffix)
    freeze = suffix[0]
    identity = contract["content_sha256"]
    inputs = freeze["inputs"]
    _require(
        freeze["phase"] == "freeze_contract"
        and freeze["status"] == "ok"
        and freeze["actor"]["role"] == "operator"
        and freeze["action"] == f"freeze version {contract['version']}"
        and freeze["outputs"] == {"contract": identity}
        and inputs.keys() == {"draft", "example", "rules_digest", "example_event"}
        and inputs["rules_digest"] == rules_digest(contract)
        and inputs["draft"] in (identity, contract_content_sha256({**contract, "mode": "exploratory"}))
        and inputs["example"] == contract["example"]["sha256"]
    )
    matches = [e for e in events[: freeze["seq"] - 1] if e["hash"] == inputs["example_event"]]
    _require(len(matches) == 1)
    entry = matches[0]
    _require(
        entry["phase"] == "record_example"
        and entry["status"] == "ok"
        and entry["actor"]["role"] == "scaffolder"
        and entry["actor"]["session_id"] != freeze["actor"]["session_id"]
        and entry["outputs"] == {k: inputs[k] for k in ("example", "rules_digest")}
        and (author is None or entry == author)
    )
    _require(
        all(
            e["phase"] == "open_correction"
            and e["status"] == "failed"
            and e["actor"]["role"] == "operator"
            and not e["outputs"]
            and e["inputs"] == {"contract": identity}
            for e in suffix[1:]
        )
    )
    return events[:end]


def _reserve_opening(prefix: list[Row], request: Request) -> None:
    # The entire archived prefix is capped at 16 MiB as in promoted replay.
    # Allow a second copy for staging, bounded assets and checkpoint writes,
    # ledger growth and allocator overhead. Replay reserves separately.
    _require(sum(len(canonical_json_bytes(e)) + 1 for e in prefix) <= (16 << 20))
    request.reserve(64 << 20)
    _require(time.monotonic() < request.deadline)


@stream_kit._guard
def preflight(run: "Run", request: Request) -> None:
    """Do not let an unrelated or duplicate caller extend the committed ledger."""
    _require(
        isinstance(request, Request)
        and isinstance(request.trust, stream_promoted.Trust)
        and run.actor.role == "operator"
        and not run.state.phase
        and not run.state.digests
        and _hash(request.inventory)
        and isinstance(request.delivery, Path)
        and request.delivery.is_absolute()
        and run.store.get_pointer("stream_latest") == request.trust.edition
        and 0 < request.deadline - time.monotonic() <= 3600
    )
    prefix = _setup(run.ledger.events(), run.contract, request.trust.promotion, request.head)
    _reserve_opening(prefix, request)


def _build(run: "Run", request: Request, *, committed: bool) -> Row:
    from bettong import pipeline

    current = run.contract
    events = run.ledger.events()
    setup = events[:-1] if committed else events
    trust = request.trust
    prefix = _setup(setup, current, trust.promotion, request.head)
    deadline = min(request.deadline, time.monotonic() + pipeline._time_left(run))
    _require(
        run.actor.role == "operator"
        and not run.state.phase
        and not run.state.digests
        and current["mode"] == "frozen"
        and "x_stream_truth" in current["extensions"]
        and run.store.get_pointer("stream_latest") == trust.edition
        and run.store.get_pointer("latest") is None
        and run.store.get_pointer("candidate") is None
        and all(
            e["actor"]["role"] == "operator" or e["actor"]["session_id"] != run.actor.session_id
            for e in events
        )
        and run.adapters.formatter is None
        and run.adapters.checker is None
    )
    pipeline._require_contract_identity(run)
    pipeline._check_sources_on_disk(run.folder, current)
    stream_plan.configuration(current, run.folder)
    _require(pipeline._pinned_example(run, setup) is not None)
    inputs: dict[str, str] = {}
    pipeline._check_before_freezing(run.folder, current, setup, run.actor, inputs)
    _require(not pipeline._restrictions(run, []))
    archived, pin = stream_edition.prefix(run.store, prefix, create=not committed)
    with (
        Store(run.store.root, readonly=True) as reader,
        tempfile.TemporaryDirectory(dir=run.store.root.parent) as work,
    ):
        result = stream_history.replay_predecessor(
            reader,
            archived,
            trust,
            Path(work),
            inventory=request.inventory,
            delivery=request.delivery,
            workers=min(6, run.workers.count),
            deadline=deadline,
            reserve=request.reserve,
        )
        exposure = result["exposure"]
        previous = reader.get_asset(prefix[exposure["terminal"]["seq"] - 2]["outputs"]["started"])["contract"]
        _require(
            previous["content_sha256"] == exposure["contract"]
            and previous["extensions"]["x_stream_inventory"] != current["extensions"]["x_stream_inventory"]
            and previous["extensions"]["x_stream_truth"] != current["extensions"]["x_stream_truth"]
        )
        if stream_plan.delta_mode(current):
            selection, _ = stream_plan.delta_files(
                current, run.folder, stream_plan.configuration(current, run.folder)
            )
            _require(selection["original"] == exposure["bindings"]["stream_inventory"])
        marks = stream_history.common_marks(previous, current)
    _require(
        all(
            not m["added"] and not m["late"] and not m["dropped"] and m["claim"] == k
            for k, m in marks.items()
        )
    )
    _require(
        run.ledger.events() == events
        and run.store.get_pointer("stream_latest") == trust.edition
        and archived.events() == prefix
        and time.monotonic() < deadline
    )
    return {
        "schema": "bettong.hourly-correction-opening/1",
        "contract": current["content_sha256"],
        "version": current["version"],
        "setup_head": request.head,
        "prefix": pin,
        "predecessor": exposure,
        "shared_unit_marks": marks,
    }


@stream_kit._guard
def stage(run: "Run", request: Request) -> "PhaseResult":
    from bettong import pipeline

    run._action = _ACTION
    _require(run._judged_on is not None and run._judged_on["hash"] == request.head)
    opening = _build(run, request, committed=False)
    _require(len(canonical_json_bytes(opening)) < (1 << 20))
    digest = run.store.put_asset(opening)
    _require(
        digest == digest_of(opening)
        and run.store.get_asset(digest) == opening
        and run.ledger.head() == run._judged_on
        and time.monotonic() < request.deadline
    )
    return pipeline.PhaseResult(
        "open_correction",
        {"supersedes": request.trust.edition, "stream_history": digest},
        {"claim_digest": request.trust.subject.claim},
    )


@stream_kit._guard
def resume_opening(run: "Run", request: Request, *, trusted_event: str) -> Row:
    """Recover the single synced opening after a crash before its state write.

    Revalidate the exact history and predecessor replay. Do not append again.
    """
    from bettong import pipeline

    run.store.require_writer()
    _require(
        not run._commit_pending
        and isinstance(request, Request)
        and _hash(trusted_event)
        and stream_plan.active(run.contract)
        and isinstance(request.trust, stream_promoted.Trust)
        and isinstance(request.delivery, Path)
        and request.delivery.is_absolute()
        and 0 < request.deadline - time.monotonic() <= 3600
    )
    events = run.ledger.events()
    _require(len(events) >= 2)
    event = events[-1]
    outputs = event["outputs"]
    head = {"seq": len(events), "hash": trusted_event}
    _require(
        event["hash"] == trusted_event
        and event["status"] == "ok"
        and event["phase"] == "open_correction"
        and event["action"] == _ACTION
        and event["prev_hash"] == request.head
        and run.state.ledger_head == {"seq": len(events) - 1, "hash": request.head}
        and event["actor"] == asdict(run.actor)
        and run.actor.role == "operator"
        and event["engine"] == pipeline.native.binding(run.contract).sha256
        and event["investigation"] == run.state.investigation
        and event["inputs"] == {"contract": run.state.contract_content_sha256}
        and outputs.keys() == {"supersedes", "stream_history", "correction_checkpoint"}
        and outputs["supersedes"] == request.trust.edition
    )
    saved = run.store.get_asset(outputs["correction_checkpoint"])
    counters = saved["counters"]
    _require(
        saved == asdict(replace(run.state, counters=counters))
        and run.state.counters == run.usage.to_dict()
        and counters.keys() == run.state.counters.keys()
        and all(
            n <= run.state.counters[k] if k == "runtime_seconds" else n == run.state.counters[k]
            for k, n in counters.items()
        )
    )
    _reserve_opening(_setup(events[:-1], run.contract, request.trust.promotion, request.head), request)
    run._started = time.monotonic()
    run._commit_pending = True
    try:
        opening = _build(run, request, committed=True)
        _require(
            digest_of(opening) == outputs["stream_history"]
            and run.store.get_asset(outputs["stream_history"]) == opening
        )
        pipeline._time_left(run)
    finally:
        pipeline._charge_runtime(run)
        run.state = replace(run.state, counters=run.usage.to_dict())
        run.state.save(run.state_path)
    with run.ledger.unchanged(head):
        _require(
            run.store.get_pointer("stream_latest") == request.trust.edition
            and time.monotonic() < request.deadline
        )
        state = replace(run.state, phase="open_correction", ledger_head=head, digests=outputs)
        state.save(run.state_path)
        run.state = state
        run._commit_pending = False
    return opening


_RESERVE = "reserve_sparse_acquisition"


def reserve_acquisition(run: "Run", objects: int, size: int) -> None:
    """Debit a complete immutable request before installing its first patch.

    A crashed or failed attempt retains this conservative charge. The marker
    advances only the ledger head, never the successful intake phase or pins.
    """
    from bettong import pipeline

    _require(run._judged_on == run.state.ledger_head == run.ledger.head())
    run.usage.charge(run.policy, objects=objects, total_bytes=size)
    predecessor = replace(run.state, counters=run.usage.to_dict())
    charge = run.store.put_asset(asdict(predecessor))
    predecessor.save(run.state_path)
    run.state = predecessor
    run._commit_pending = True
    head = pipeline._append(
        run.ledger,
        run.contract,
        run.actor,
        _RESERVE,
        "reserve complete sparse acquisition",
        inputs={"contract": run.state.contract_content_sha256, **run.state.digests},
        outputs={_RESERVE + "_charge": charge},
        expected_head=run._judged_on,
    )
    run.state = replace(predecessor, ledger_head=head)
    run.state.save(run.state_path)
    run._judged_on = head
    run._commit_pending = False


@stream_kit._guard
def require_opening(run: "Run", phase: str | None) -> None:
    """Admit only a complete, charged successor of the exact archived promotion."""
    events = run.ledger.events()
    pins = run.state.digests
    _require(
        stream_plan.delta_mode(run.contract)
        and run.store.max_total_bytes is not None
        and run.state.ledger_head == run.ledger.head()
        and run.store.get_pointer("stream_latest") == pins["supersedes"]
        and run.store.get_pointer("latest") is None
        and run.store.get_pointer("candidate") is None
        and run.actor.role == "operator"
        and run.contract["content_sha256"] == run.state.contract_content_sha256
    )
    validate_intake(run.store, events, run.contract, run.state, run.actor.session_id, phase)
    _require(run.ledger.head() == {"seq": len(events), "hash": events[-1]["hash"]})


def validate_intake(
    store: Store, events: list[Row], contract: Row, state: RunState, session: str, phase: str | None
) -> None:
    """Check a complete intake prefix, including all charged attempts, without a live pointer."""
    from bettong import native

    pins = state.digests
    _require(state.ledger_head == {"seq": len(events), "hash": events[-1]["hash"]})
    openings = [e for e in events if e["phase"] == "open_correction" and e["status"] == "ok"]
    _require(len(openings) == 1)
    event = openings[0]
    opening = store.get_asset(pins["stream_history"])
    exposure = opening["predecessor"]
    subject = exposure["subject"]
    prefix = _setup(events[: event["seq"] - 1], contract, subject["promotion"], event["prev_hash"])
    _, archived = stream_edition.prefix(store, prefix, create=False)
    prior = prefix[-1]
    edition = store.get_asset(pins["supersedes"])
    checkpoint = store.get_asset(pins["correction_checkpoint"])
    _require(
        event["inputs"] == {"contract": state.contract_content_sha256}
        and event["outputs"]
        == {k: pins[k] for k in ("supersedes", "stream_history", "correction_checkpoint")}
        and event["action"] == _ACTION
        and event["actor"]["role"] == "operator"
        and event["engine"] == native.binding(contract).sha256 == prior["engine"]
        and event["investigation"] == contract["investigation"]
        and opening["schema"] == "bettong.hourly-correction-opening/1"
        and opening["contract"] == state.contract_content_sha256
        and opening["version"] == contract["version"]
        and opening["prefix"] == archived
        and opening["setup_head"] == event["prev_hash"]
        and checkpoint["ledger_head"] == {"hash": event["prev_hash"], "seq": event["seq"] - 1}
        and checkpoint["contract_content_sha256"] == state.contract_content_sha256
        and not checkpoint["phase"]
        and not checkpoint["digests"]
        and subject["edition"] == prior["outputs"]["edition"] == pins["supersedes"]
        and subject["claim"] == prior["outputs"]["claim"] == edition["claim_digest"]
        and exposure["bindings"] == edition["bindings"]
        and exposure["head"] == {"seq": prior["seq"], "hash": prior["hash"]}
        and all(e["actor"]["role"] == "operator" or e["actor"]["session_id"] != session for e in events)
    )
    # Reconstruct the whole successful suffix rather than accepting a state
    # assembled from authenticated events belonging to different attempts.
    known = {**event["inputs"], **event["outputs"]}
    previous = "open_correction"
    phases = (
        "register_sources",
        "acquire_sources",
        "decode_population",
        "validate_population",
        "compare_readers",
    )
    pos = 0
    reserved = False
    counters = Usage.from_dict(checkpoint["counters"]).to_dict()
    for item in events[event["seq"] :]:
        _require(
            (
                pos == len(phases)
                and item["phase"] == "check_population"
                and item["status"] in ("blocked", "failed")
                and "results_started" not in item["inputs"]
                or pos < len(phases)
                and (
                    item["phase"] == phases[pos]
                    or (phases[pos] == "acquire_sources" and item["phase"] == _RESERVE)
                )
            )
            and item["actor"]["role"] == "operator"
            and item["engine"] == event["engine"]
            and item["investigation"] == event["investigation"]
            and item["status"] in ("ok", "failed", "blocked")
        )
        key = item["phase"] + "_charge"
        saved = store.get_asset(item["outputs"][key])
        charged = Usage.from_dict(saved["counters"]).to_dict()
        _require(
            all(charged[k] >= v for k, v in counters.items())
            and saved
            == asdict(
                RunState(
                    state.investigation,
                    known["contract"],
                    previous,
                    {k: v for k, v in known.items() if k != "contract"},
                    charged,
                    {"seq": item["seq"] - 1, "hash": item["prev_hash"]},
                )
            )
        )
        if item["phase"] == _RESERVE:
            _require(
                item["status"] == "ok"
                and item["inputs"] == known
                and item["outputs"].keys() == {key}
                and item["action"] == "reserve complete sparse acquisition"
                and charged["objects"] > counters["objects"]
                and charged["total_bytes"] > counters["total_bytes"]
            )
            counters = charged
            reserved = True
            continue
        counters = charged
        if item["status"] == "ok":
            _require(item["phase"] != "acquire_sources" or reserved)
            expected = dict(known)
            if item["phase"] == "compare_readers":
                expected["example_file"] = contract["example"]["sha256"]
            _require(item["inputs"] == expected and known.keys().isdisjoint(item["outputs"]))
            known.update(item["inputs"])
            known.update(item["outputs"])
            previous = phases[pos]
            pos += 1
        else:
            _require(item["outputs"].keys() == {key} and item["inputs"].get("contract") == known["contract"])
        reserved = False
    _require(all(state.counters[k] >= v for k, v in counters.items()))
    if phase is not None:
        _require(pos < len(phases) and phases[pos] == phase)
    _require(previous == state.phase and known == {"contract": state.contract_content_sha256, **pins})


@stream_kit._guard
def resume_phase(run: "Run", *, trusted_event: str) -> None:
    """Finish one interrupted sparse intake checkpoint using the independently held event hash."""
    from bettong import pipeline

    run.store.require_writer()
    pipeline._require_contract_identity(run)
    state = run.state
    prior = state.ledger_head
    _require(prior and _hash(trusted_event) and not run._commit_pending)
    assert prior is not None
    events = run.ledger.events()
    _require(len(events) == prior["seq"] + 1)
    event = events[-1]
    phase = event["phase"]
    outputs = event["outputs"]
    _require(
        event["hash"] == trusted_event
        and event["prev_hash"] == prior["hash"]
        and event["actor"] == asdict(run.actor)
        and event["inputs"]["contract"] == state.contract_content_sha256
        and phase
        in (
            _RESERVE,
            "register_sources",
            "acquire_sources",
            "decode_population",
            "validate_population",
            "compare_readers",
            "check_population",
        )
        and (
            phase != "check_population"
            or (
                event["status"] in ("blocked", "failed")
                and "results_started" not in event["inputs"]
                and state.phase == "compare_readers"
            )
        )
        and run.store.get_asset(outputs[phase + "_charge"]) == asdict(state)
        and run.usage.to_dict() == state.counters
    )
    head = {"hash": trusted_event, "seq": len(events)}
    recovered = replace(state, ledger_head=head)
    if event["status"] == "ok" and phase != _RESERVE:
        pins = {**event["inputs"], **outputs}
        del pins["contract"]
        recovered = replace(recovered, phase=phase, digests=pins)
    with run.ledger.unchanged(head):
        run.state = recovered
        try:
            require_opening(run, None)
            for name, pin in outputs.items():
                if name == "stream_agreements":
                    from bettong.store import MAX_PACK_BYTES
                    from bettong.stream import _digest

                    _require(_digest(run.store._object("assets", pin + ".jsonl"), MAX_PACK_BYTES) == pin)
                elif name != "second_reader_program":
                    run.store.check_asset(pin)
            recovered.save(run.state_path)
        except BaseException:
            run.state = state
            raise
