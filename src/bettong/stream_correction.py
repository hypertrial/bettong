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
