"""First-exposure streaming decisions. Only the pipeline can commit a start or terminal event."""

import hashlib
import os
import secrets
import tempfile
import time
from collections.abc import Callable, Iterator, Mapping
from itertools import batched
from pathlib import Path
from typing import Any

from bettong import native, stream, stream_phase, stream_plan
from bettong.canonical import canonical_json_bytes, digest_of, loads_strict
from bettong.contracts import contract_content_sha256
from bettong.ledger import Ledger
from bettong.store import Store
from bettong.stream import _require
from bettong.stream_lifecycle import (
    Sources,
    _directory,
    _edition,
    _manifest,
    _raw,
    _size,
    _stage,
    retained_edition,
    source_map,
)
from bettong.stream_phase import _LINE, Edition

type Pins = Mapping[str, str]
type Row = dict[str, Any]


def marker_outputs(contract: Mapping[str, Any], pins: Pins, started: str, comparison: str) -> dict[str, str]:
    """Bind the exact comparison event and all of its reader inputs to this exposure."""
    names = {
        "stream_inventory",
        "registry",
        "sources",
        "stream_edition",
        "stream_columns",
        "stream_frame",
        "stream_agreements",
        "example",
        "example_file",
        "second_reader_program",
    }
    if "x_stream_truth" in contract["extensions"]:
        names.add("stream_truth")
        _require(pins.get("stream_truth") == contract["extensions"]["x_stream_truth"])
    if stream_plan.delta_mode(contract):
        names.update(
            {
                "register_sources_charge",
                "acquire_sources_charge",
                "decode_population_charge",
                "validate_population_charge",
                "compare_readers_charge",
                "correction_checkpoint",
                "stream_delta",
                "stream_selection",
                "stream_history",
                "supersedes",
            }
        )
    _require(pins.keys() == names and all(stream._hash(v) for v in pins.values()))
    _require(stream._hash(started) and stream._hash(comparison))
    result = {
        **pins,
        "started": started,
        "comparison": comparison,
        "plan": stream_plan.hourly_plan(contract)["digest"],
    }
    if stream_plan.delta_mode(contract):
        from bettong.stream_successor import marker

        extra = marker(contract, pins, started, comparison)
        _require(type(extra) is dict and "successor" in extra and not (result.keys() & extra.keys()))
        result.update(extra)
    return result


def _pack(store: Store, sha: str, edition: Edition, deadline: float) -> Iterator[Row]:
    """Read only authenticated, ordered and size-bounded canonical pack lines."""
    _require(stream._hash(sha))
    path = store._object("assets", sha + ".jsonl")
    _require(stream_phase._complete(path, edition, deadline) == sha)
    digest = hashlib.sha256()
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as source:
        for _ in edition.parts:
            line = source.readline(_LINE + 1)
            _require(0 < len(line) <= _LINE and time.monotonic() < deadline)
            digest.update(line)
            row = loads_strict(line)
            _require(type(row) is dict and line == canonical_json_bytes(row) + b"\n")
            yield row
        _require(not source.read(1) and digest.hexdigest() == sha)
    _require(stream_phase._complete(path, edition, deadline) == sha)


def agreements(
    store: Store, pins: Pins, edition: Edition, deadline: float, *, sparse: Sources | None = None
) -> Iterator[Row]:
    """Bind every row to both retained manifests, the acquisition and the complete frozen frame."""
    trusted = edition.digest()
    columns = store.get_asset(pins["stream_columns"])
    frames = store.get_asset(pins["stream_frame"])
    for label, saved in (("columns", columns), ("frame", frames)):
        _require(
            saved == _manifest(label, trusted, saved["parts"]) and len(saved["parts"]) == len(edition.parts)
        )
    sparse_pins = "stream_delta" in pins or "stream_selection" in pins
    _require(("stream_delta" in pins) == ("stream_selection" in pins))
    _require(bool(sparse) == sparse_pins)
    if sparse:
        expected = {part[name] for part in columns["parts"] for name in ("daily", "hourly")}
        _require(set(sparse) == expected)
    rows = _pack(store, pins["stream_agreements"], edition, deadline)
    for i, (frozen, row) in enumerate(zip(edition.parts, rows, strict=True)):
        _require(row.keys() == {"edition", "agreement", "readers"} and row["edition"] == trusted)
        body = frames["parts"][i]
        _require(row["agreement"] == {**body, "digest": digest_of(body)})
        stream._bound_agreement(frozen.part, row["agreement"])
        _require(body["roots"]["frame"] == frozen.frame)
        readers = row["readers"]
        _require(
            type(readers) is list
            and len(readers) == 2
            and all(stream._hashes(r, stream._TABLES) for r in readers)
        )
        files = readers[0]
        _require(files == columns["parts"][i] == {**frozen.part.fields()["sources"], "frame": files["frame"]})
        for name, sha in files.items():
            if sparse and name in ("daily", "hourly"):
                _require(
                    sha in sparse
                    and sparse[sha].table == name
                    and sparse[sha].part == frozen.part.part
                    and sparse[sha].units == frozen.part.units
                )
                sparse[sha].check(store, deadline)
            else:
                _require(stream._digest(_raw(store, sha), stream._LIMIT - 1) == sha)
        yield row
    store.check_asset(pins["stream_columns"])
    store.check_asset(pins["stream_frame"])


def decide(
    contract: Mapping[str, Any],
    folder: Path,
    store: Store,
    digests: Pins,
    begin: Callable[[], str],
    *,
    workers: int,
    deadline: float,
) -> tuple[dict[str, str], dict[str, int]]:
    """No staging survives a wave. Only the immutable primary inputs and compressed results are retained."""
    store.require_writer()
    scratch = store.root / "scratch"
    stream._private(scratch)
    pins = dict(digests)
    edition = _edition(contract, folder, store, pins)
    trusted = edition.digest()
    sparse = source_map(contract, store, pins)
    engine = native.binding(contract)
    _require(engine.sha256 == edition.engine)
    width = min(workers, 8, len(edition.parts))
    parallel = stream.Parallelism(width, width * 1_000_000_000)
    truth = store.get_asset(pins["stream_truth"])["parts"] if "stream_truth" in pins else None
    # Exhaust this independent first pass, including exact EOF, before syncing a marker.
    for _ in agreements(store, pins, edition, deadline, sparse=sparse):
        pass
    _require(digests == pins and source_map(contract, store, pins) == sparse and time.monotonic() < deadline)
    marker = begin()
    _require(stream._hash(marker))
    header = {"edition": trusted, "marker": marker, "agreements": pins["stream_agreements"]}

    def results() -> Iterator[bytes]:
        rows = enumerate(agreements(store, pins, edition, deadline, sparse=sparse))
        for group in batched(rows, width):
            start = group[0][0]
            with tempfile.TemporaryDirectory(dir=scratch) as temp:
                root = Path(temp)
                work = _directory(root, "work")
                # Charge the growing pack, all staged inputs and both copies of
                # each verdict artifact while installing it in the raw store.
                reserve = len(edition.parts) * _LINE + 131072
                for index, row in group:
                    reserve += _size(store, row["readers"][0], sparse)
                    reserve += 2 * edition.parts[index].part.units * 2048 + 131072
                store._reserve(reserve)
                jobs = []
                for index, row in group:
                    part = edition.parts[index].part
                    path = _directory(root, f"input-{index}")
                    files = row["readers"][0]
                    _stage(store, path, files, deadline, sparse=sparse)
                    primary = stream.ReaderOutput(path, part.fields()["sources"])
                    _require(primary.inventory(part) == files)
                    jobs.append(stream.Job(part, primary, agreement=row["agreement"], compression=3))
                replies = stream_phase._dispatch(engine, tuple(jobs), work, start, deadline, parallel)
                for (index, row), job, reply in zip(group, jobs, replies, strict=True):
                    _require(job.primary.inventory(job.part) == row["readers"][0])
                    if truth is not None:
                        stream_plan.check_truth(truth[index], reply)
                    path = work / f"part-{index:06d}" / "decisions.tsv.zst"
                    artifact = reply["artifact"]
                    _require(path.stat().st_size == artifact["bytes"])
                    _require(store.ingest_file(path, max_bytes=job.part.units * 2048) == artifact["sha256"])
                    line = canonical_json_bytes({**header, "result": reply})
                    _require(len(line) + 1 <= _LINE and time.monotonic() < deadline)
                    yield line

    sha = store.put_pack(results())
    for _ in _records(store, pins, edition, marker, sha, deadline, sparse=sparse):
        pass
    _require(
        digests == pins
        and source_map(contract, store, pins) == sparse
        and _edition(contract, folder, store, pins).digest() == trusted
        and time.monotonic() < deadline
    )
    return {"stream_results": sha}, {
        "units": edition.units,
        "pairs": 2 * edition.units,
        "parts": len(edition.parts),
    }


def _records(
    store: Store,
    pins: Pins,
    edition: Edition,
    marker: str,
    sha: str,
    deadline: float,
    *,
    sparse: Sources | None = None,
) -> Iterator[tuple[Row, Row]]:
    header = {"edition": edition.digest(), "marker": marker, "agreements": pins["stream_agreements"]}
    truth = store.get_asset(pins["stream_truth"])["parts"] if "stream_truth" in pins else None
    for index, (frozen, record, row) in enumerate(
        zip(
            edition.parts,
            _pack(store, sha, edition, deadline),
            agreements(store, pins, edition, deadline, sparse=sparse),
            strict=True,
        )
    ):
        result = record["result"]
        _require(record == {**header, "result": result})
        artifact = result["artifact"]
        body = {k: v for k, v in result.items() if k not in ("artifact", "digest")}
        _require(result["digest"] == digest_of(body))
        expected = {k: v for k, v in row["agreement"].items() if k != "digest"}
        _require(
            body
            == {
                **expected,
                "schema": "bettong.stream-result/1",
                "decisions": body["decisions"],
                "decision_sha256": body["decision_sha256"],
                "counts": body["counts"],
            }
        )
        _require(stream._hash(body["decisions"]) and stream._hash(body["decision_sha256"]))
        stream._counts(body["counts"], frozen.part.units)
        if truth is not None:
            stream_plan.check_truth(truth[index], result)
        path = _raw(store, artifact["sha256"])
        _require(
            artifact
            == {
                "encoding": "zstd",
                "level": 3,
                "bytes": path.stat().st_size,
                "sha256": stream._digest(path, frozen.part.units * 2048),
            }
        )
        yield row, result


def _anchor(store: Store, events: list[Row], trusted: Mapping[str, Any]) -> tuple[Row, Row, str, str]:
    """Select the exact successful terminal from an independently identified chain prefix."""
    seq = trusted.get("seq")
    _require(trusted.keys() == {"hash", "seq"} and type(seq) is int and 3 <= seq <= len(events))
    assert type(seq) is int
    terminal = events[seq - 1]
    marker = events[seq - 2]
    if "successor" in marker.get("outputs", {}):
        from bettong.stream_successor import anchor

        return anchor(store, events, trusted)
    _require(
        terminal["hash"] == trusted["hash"]
        and terminal["phase"] == "check_population"
        and terminal["status"] == "ok"
        and terminal["outputs"].keys() == {"stream_results"}
    )
    _require(
        marker["phase"] == "results_started"
        and marker["status"] == "ok"
        and marker["actor"] == terminal["actor"]
        and marker["actor"]["role"] == "operator"
        and terminal["inputs"].get("results_started") == marker["hash"]
    )
    _require(
        sum(
            e["phase"] == "check_population" and e["inputs"].get("results_started") == marker["hash"]
            for e in events
        )
        == 1
    )
    _require(not any(e["phase"] in ("results_started", "open_correction") for e in events[: seq - 2]))
    start = marker["outputs"]["started"]
    started = store.get_asset(start)
    contract = started["contract"]
    identity = contract_content_sha256(contract)
    _require(identity == contract["content_sha256"] and marker["inputs"] == {"contract": identity})
    _require(all(e["investigation"] == contract["investigation"] for e in events))
    compare = next(
        (
            e
            for e in reversed(events[: seq - 2])
            if e["phase"]
            in (
                "register_sources",
                "acquire_sources",
                "decode_population",
                "validate_population",
                "compare_readers",
            )
        ),
        None,
    )
    _require(compare is not None)
    assert compare is not None
    _require(compare["phase"] == "compare_readers" and compare["status"] == "ok")
    _require(
        compare["engine"]
        == marker["engine"]
        == terminal["engine"]
        == contract["extensions"]["x_native"]["binary"]
    )
    pins = {**compare["inputs"], **compare["outputs"]}
    _require(pins.pop("contract") == identity and pins["example_file"] == contract["example"]["sha256"])
    _require(
        started["sources"] == pins["sources"]
        and marker["outputs"] == marker_outputs(contract, pins, start, compare["hash"])
    )
    _require(terminal["inputs"] == {"contract": identity, **pins, "results_started": marker["hash"]})
    store.check_asset(pins["example"])
    store.check_asset(pins["registry"])
    return contract, pins, marker["hash"], terminal["outputs"]["stream_results"]


def recompute(
    store: Store, ledger: Ledger, trusted: Mapping[str, Any], work: Path, *, workers: int, deadline: float
) -> int:
    """Recompute one committed first exposure, without the lab or results of any earlier pass.

    The caller supplies an independently trusted check_population head. The pair
    count includes inconclusive readings. This does not verify a publication.
    """
    count, _ = _recompute(store, ledger, trusted, work, workers, deadline, sample=False)
    return count


def check_sampled_results(
    store: Store, ledger: Ledger, trusted: Mapping[str, Any], work: Path, *, workers: int, deadline: float
) -> Row:
    """Check a committed result set with full recomputation, an independent draw and Lean.

    The digest here names the first decision manifest. A publication candidate
    requires a new verifier session and a new draw after its own commitment.
    """
    count, receipt = _recompute(store, ledger, trusted, work, workers, deadline, sample=True)
    _require(receipt is not None)
    return {"schema": "bettong.first-exposure-check/1", "recomputed": count, "sample": receipt}


def _recompute(
    store: Store,
    ledger: Ledger,
    trusted: Mapping[str, Any],
    work: Path,
    workers: int,
    deadline: float,
    *,
    sample: bool,
    commitment: Row | None = None,
    charge: Callable[[int], None] | None = None,
    observe: Callable[[Row, Path], None] | None = None,
    select: Callable[[Path, Path, Row], None] | None = None,
    reserve: Callable[[int], None] | None = None,
) -> tuple[int, Row | None]:
    _require(store.readonly and 0 < deadline - time.monotonic() <= 3600)
    stream._private(work)
    _require(not any(work.iterdir()) and not work.is_relative_to(store.root.resolve(strict=True)))
    snapshot = dict(trusted)
    events = ledger.events()
    contract, pins, marker, sha = _anchor(store, events, snapshot)
    edition = retained_edition(contract, store, pins)
    sparse = source_map(contract, store, pins)
    if sparse:
        _require(reserve is not None)
        columns = store.get_asset(pins["stream_columns"])["parts"]
        width = min(workers, 8, len(edition.parts))
        _require(width > 0 and len(columns) == len(edition.parts))
        budgets = [
            _size(store, row, sparse) + 2 * part.part.units * 2048 + 131072
            for row, part in zip(columns, edition.parts, strict=True)
        ]
        assert reserve is not None
        reserve(sum(sorted(budgets, reverse=True)[:width]))
    engine = native.binding(contract)
    _require(engine.sha256 == edition.engine)
    sampling = None
    subject, reference = sha, snapshot["hash"]
    if commitment is not None:
        # Keep the population anchor separate from the post-review draw.
        _require(
            sample
            and charge is not None
            and snapshot["seq"] < commitment["seq"] <= len(events)
            and commitment == events[commitment["seq"] - 1]
            and commitment["phase"] == "build_publication_candidate"
            and commitment["status"] == "ok"
            and commitment["inputs"]["stream_results"] == sha
            and commitment["inputs"]["results_started"] == marker
            and commitment["inputs"]["contract"] == contract["content_sha256"]
        )
        subject, reference = commitment["outputs"]["claim"], commitment["hash"]
    if sample:
        from bettong.stream_sample import Sample

        evidence = stream_phase.Evidence(pins["stream_agreements"], marker, sha)
        sampling = Sample(
            edition,
            edition.digest(),
            evidence,
            subject,
            reference,
            secrets.token_hex(32),
            deadline,
            engine,
            charge=charge,
        )
    width = min(workers, 8, len(edition.parts))
    parallel = stream.Parallelism(width, width * 1_000_000_000)
    count = 0
    records = enumerate(_records(store, pins, edition, marker, sha, deadline, sparse=sparse))
    for group in batched(records, width):
        with tempfile.TemporaryDirectory(dir=work) as temp:
            root = Path(temp)
            jobs = []
            for index, (row, result) in group:
                part = edition.parts[index].part
                path = _directory(root, f"input-{index}")
                files = row["readers"][0]
                _stage(store, path, files, deadline, sparse=sparse)
                primary = stream.ReaderOutput(path, part.fields()["sources"])
                _require(primary.inventory(part) == files)
                artifact = result["artifact"]
                jobs.append(
                    stream.Job(
                        part,
                        primary,
                        agreement=row["agreement"],
                        compression=3,
                        replay=(_raw(store, artifact["sha256"]), result["digest"]),
                        trusted_artifact=artifact,
                    )
                )
            replies = stream_phase._dispatch(
                engine, tuple(jobs), _directory(root, "work"), group[0][0], deadline, parallel
            )
            for (index, (row, result)), job, reply in zip(group, jobs, replies, strict=True):
                _require(canonical_json_bytes(reply) == canonical_json_bytes(result))
                count += reply["pairs"]
                if observe is not None:
                    observe(reply, _raw(store, result["artifact"]["sha256"]))
                if sampling is not None or select is not None:
                    artifact = _raw(store, result["artifact"]["sha256"])
                    if select is not None:
                        select(job.primary.directory, artifact, reply)
                    if sampling is not None:
                        sampling.part(index, job.primary, artifact, result["decision_sha256"])
                    _require(job.primary.inventory(job.part) == row["readers"][0])
                    _require(stream._digest(artifact, job.part.units * 2048) == result["artifact"]["sha256"])
    receipt = sampling.receipt() if sampling is not None else None
    for _ in _records(store, pins, edition, marker, sha, deadline, sparse=sparse):
        pass
    _require(source_map(contract, store, pins) == sparse)
    _require(retained_edition(contract, store, pins).digest() == edition.digest())
    _require(_anchor(store, events, snapshot) == (contract, pins, marker, sha))
    _require(ledger.events() == events and trusted == snapshot and count == 2 * edition.units)
    _require(not any(work.iterdir()) and time.monotonic() < deadline)
    return count, receipt
