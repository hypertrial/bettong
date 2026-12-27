"""Private first data correction. Both the promoted predecessor and the new terminal need external pins."""

import tempfile
import time
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from bettong import (
    stream_correction,
    stream_decisions,
    stream_edition,
    stream_history,
    stream_kit,
    stream_lifecycle,
    stream_plan,
    stream_promoted,
)
from bettong.canonical import digest_of
from bettong.contracts import contract_content_sha256
from bettong.ledger import Ledger, RunState
from bettong.policy import Usage
from bettong.store import Store
from bettong.stream import _hash, _require

if TYPE_CHECKING:
    from bettong.pipeline import Run

type Row = dict[str, Any]
type Pins = Mapping[str, str]


def marker(contract: Mapping[str, Any], pins: Pins, started: str, comparison: str) -> dict[str, str]:
    """Bind the entire ordered intake, including the correction opening and selection."""
    _require(stream_plan.delta_mode(contract) and _hash(started) and _hash(comparison))
    _require(
        all(_hash(pins[k]) for k in ("stream_history", "supersedes", "stream_selection", "stream_delta"))
    )
    return {
        "successor": digest_of(
            {
                "schema": "bettong.hourly-successor/1",
                "contract": contract["content_sha256"],
                "started": started,
                "comparison": comparison,
                "bindings": dict(pins),
            }
        )
    }


@stream_kit._guard
def preflight(run: "Run", request: stream_correction.Request) -> None:
    stream_correction.require_opening(run, None)
    _require(
        run.state.phase == "compare_readers"
        and isinstance(request, stream_correction.Request)
        and isinstance(request.trust, stream_promoted.Trust)
        and isinstance(request.delivery, Path)
        and request.delivery.is_absolute()
        and _hash(request.inventory)
        and callable(request.reserve)
        and run.state.digests["supersedes"] == request.trust.edition
        and run.state.ledger_head
        and run.state.ledger_head["hash"] == request.head
        and 0 < request.deadline - time.monotonic() <= 3600
    )


@stream_kit._guard
def anchor(store: Store, events: list[Row], trusted: Mapping[str, Any]) -> tuple[Row, Row, str, str]:
    """Verify the sole corrected terminal and its charged intake against the trusted ledger prefix."""
    seq = trusted.get("seq")
    _require(trusted.keys() == {"hash", "seq"} and type(seq) is int and 3 <= seq <= len(events))
    assert type(seq) is int
    start, end = events[seq - 2 : seq]
    prefix = events[: seq - 2]
    outputs = end["outputs"]
    _require(
        end["hash"] == trusted["hash"]
        and end["phase"] == "check_population"
        and end["status"] == "ok"
        and outputs.keys() == {"stream_results", "stream_transition", "check_population_charge"}
        and all(_hash(v) for v in outputs.values())
        and start["phase"] == "results_started"
        and start["status"] == "ok"
        and start["actor"] == end["actor"]
        and start["actor"]["role"] == "operator"
        and end["prev_hash"] == start["hash"]
        and start["prev_hash"] == prefix[-1]["hash"]
        and [
            e
            for e in events
            if e["inputs"].get("results_started") == start["hash"] and e["phase"] == "check_population"
        ]
        == [end]
    )
    pin = start["outputs"]["started"]
    started = store.get_asset(pin)
    contract = started["contract"]
    identity = contract_content_sha256(contract)
    comparison = next((e for e in reversed(prefix) if e["phase"] == "compare_readers"), None)
    _require(comparison is not None)
    assert comparison is not None
    pins = {**comparison["inputs"], **comparison["outputs"]}
    _require(
        comparison["status"] == "ok"
        and stream_plan.delta_mode(contract)
        and pins.pop("contract") == identity == contract["content_sha256"]
        and start["inputs"] == {"contract": identity}
        and start["engine"]
        == end["engine"]
        == comparison["engine"]
        == contract["extensions"]["x_native"]["binary"]
        and start["investigation"] == end["investigation"] == contract["investigation"]
        and pins["example_file"] == contract["example"]["sha256"]
        and started["sources"] == pins["sources"]
        and start["outputs"] == stream_decisions.marker_outputs(contract, pins, pin, comparison["hash"])
        and end["inputs"] == {"contract": identity, **pins, "results_started": start["hash"]}
    )
    saved = store.get_asset(outputs["check_population_charge"])
    state = RunState(
        contract["investigation"],
        identity,
        "compare_readers",
        pins,
        Usage.from_dict(saved["counters"]).to_dict(),
        {"seq": seq - 1, "hash": start["hash"]},
    )
    _require(saved == asdict(state))
    intake = replace(state, ledger_head={"seq": len(prefix), "hash": prefix[-1]["hash"]})
    stream_correction.validate_intake(store, prefix, contract, intake, start["actor"]["session_id"], None)
    for key in ("registry", "example"):
        store.check_asset(pins[key])
    store.check_asset(outputs["stream_transition"])
    return contract, pins, start["hash"], outputs["stream_results"]


@dataclass(frozen=True)
class Archive:
    """Caller-verified enclosing inventory with a nested predecessor ledger."""

    trust: stream_promoted.Trust
    inventory: str
    head: str
    deadline: float
    reserve: Callable[[int], None]
    work: Path


@stream_kit._guard
def predecessor(
    store: Store,
    events: list[Row],
    contract: Row,
    pins: Pins,
    request: stream_correction.Request | Archive,
    workers: int,
    deadline: float,
) -> tuple[Row, Row]:
    """Replay the externally pinned first promotion before evaluating the replacement."""
    _require(
        store.readonly and request.head == events[-1]["hash"] and 0 < deadline - time.monotonic() <= 3600
    )
    opening = store.get_asset(pins["stream_history"])
    exposure = opening["predecessor"]
    prefix = events[: exposure["head"]["seq"]]
    _require(prefix[-1]["hash"] == request.trust.promotion and pins["supersedes"] == request.trust.edition)
    archived, pin = stream_edition.prefix(store, prefix, create=False)
    _require(pin == opening["prefix"])
    previous = store.get_asset(prefix[exposure["terminal"]["seq"] - 2]["outputs"]["started"])["contract"]
    marks = stream_history.common_marks(previous, contract)
    _require(
        marks == opening["shared_unit_marks"]
        and all(
            m == {"claim": k, "added": False, "earlier": 0, "late": [], "dropped": []}
            for k, m in marks.items()
        )
        and digest_of(contract["regression"]) == exposure["golden"] == digest_of(previous["regression"])
        and not exposure["restrictions"]
    )
    edition = stream_lifecycle.retained_edition(contract, store, pins)
    _require(stream_lifecycle.source_map(contract, store, pins))
    for expected in contract["regression"]["expected"].values():
        _require(
            all(key < edition.parts[0].part.first or key > edition.parts[-1].part.last for key in expected)
        )
    if isinstance(request, Archive):
        parent, delivery = request.work, None
    else:
        parent, delivery = store.root.parent, request.delivery
    with tempfile.TemporaryDirectory(dir=parent) as work:
        result = stream_history.replay_predecessor(
            store,
            archived,
            request.trust,
            Path(work),
            inventory=request.inventory,
            delivery=delivery,
            archived=isinstance(request, Archive),
            workers=min(6, workers),
            deadline=deadline,
            reserve=request.reserve,
        )
    _require(result["exposure"] == exposure and archived.events() == prefix and time.monotonic() < deadline)
    return exposure, previous


@stream_kit._guard
def transition(store: Store, earlier: tuple[Row, Row], pins: Row, contract: Row, deadline: float) -> Row:
    from bettong import stream_transition

    exposure, previous = earlier
    changes = stream_transition.compare(store, exposure, pins, contract, deadline, previous_contract=previous)
    return {
        "schema": "bettong.hourly-transition/1",
        "history": pins["stream_history"],
        "selection": pins["stream_selection"],
        "marker": pins["results_started"],
        "results": pins["stream_results"],
        "changes": changes,
    }


@stream_kit._guard
def recompute(
    store: Store,
    ledger: Ledger,
    trusted: Mapping[str, Any],
    request: stream_correction.Request,
    work: Path,
    *,
    workers: int,
) -> Row:
    """Recompute both exposures against independent anchors. This does not attest or promote."""
    events = ledger.events()
    snapshot = dict(trusted)
    contract, pins, started, results = anchor(store, events, snapshot)
    terminal = events[snapshot["seq"] - 1]
    deadline = request.deadline
    earlier = predecessor(store, events[: snapshot["seq"] - 2], contract, pins, request, workers, deadline)
    count, _ = stream_decisions._recompute(
        store, ledger, snapshot, work, workers, deadline, sample=False, reserve=request.reserve
    )
    value = transition(
        store, earlier, {**pins, "results_started": started, "stream_results": results}, contract, deadline
    )
    _require(
        store.get_asset(terminal["outputs"]["stream_transition"]) == value
        and ledger.events() == events
        and snapshot == trusted
        and time.monotonic() < deadline
    )
    return {"recomputed": count, "transition": value}


@stream_kit._guard
def resume_terminal(run: "Run", request: stream_correction.Request, *, trusted_event: str) -> Row:
    """Recover a durable success after its final state write was interrupted. Never append again."""
    from bettong import pipeline

    run.store.require_writer()
    pipeline._require_contract_identity(run)
    state = run.state
    events = run.ledger.events()
    head = {"seq": len(events), "hash": trusted_event}
    _require(
        _hash(trusted_event)
        and not run._commit_pending
        and run.actor.role == "operator"
        and state.phase == "compare_readers"
        and state.counters == run.usage.to_dict()
        and run.store.max_total_bytes is not None
        and stream_plan.delta_mode(run.contract)
        and run.store.get_pointer("stream_latest") == request.trust.edition
        and run.store.get_pointer("latest") is None
        and run.store.get_pointer("candidate") is None
        and len(events) >= 3
        and events[-1]["actor"] == asdict(run.actor)
        and state.ledger_head == {"seq": len(events) - 1, "hash": events[-2]["hash"]}
    )
    contract, pins, started, _ = anchor(run.store, events, head)
    terminal = events[-1]
    saved = run.store.get_asset(terminal["outputs"]["check_population_charge"])
    _require(
        contract == run.contract
        and pins == state.digests
        and saved == asdict(replace(state, counters=saved["counters"]))
        and all(
            v <= state.counters[k] if k == "runtime_seconds" else v == state.counters[k]
            for k, v in saved["counters"].items()
        )
    )
    run._started = time.monotonic()
    run._commit_pending = True
    try:
        deadline = min(request.deadline, time.monotonic() + pipeline._time_left(run))
        with (
            Store(run.store.root, readonly=True) as reader,
            tempfile.TemporaryDirectory(dir=run.store.root.parent) as tmp,
        ):
            report = recompute(
                reader,
                run.ledger,
                head,
                replace(request, deadline=deadline),
                Path(tmp),
                workers=run.workers.count,
            )
        pipeline._time_left(run)
    finally:
        pipeline._charge_runtime(run)
        run.state = replace(state, counters=run.usage.to_dict())
        run.state.save(run.state_path)
    with run.ledger.unchanged(head):
        _require(
            time.monotonic() < deadline and run.store.get_pointer("stream_latest") == request.trust.edition
        )
        recovered = replace(
            run.state,
            ledger_head=head,
            phase="check_population",
            digests={**pins, "results_started": started, **terminal["outputs"]},
        )
        recovered.save(run.state_path)
        run.state = recovered
        run._commit_pending = False
    return report
