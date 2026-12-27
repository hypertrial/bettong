"""Adversarial checks for the edition-wide agreement barrier."""

import hashlib
import time
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

import bettong.stream as stream
import bettong.stream_phase as phase
from bettong.canonical import digest_of
from bettong.engine import Engine
from bettong.errors import ValidationError


@pytest.fixture
def context(tmp_path, monkeypatch):
    plan = "a" * 64
    engine = Engine(Path("/engine"), "test", "1" * 64)
    parts = tuple(
        stream.Part(plan, f"p{i}", "hourly", 1, 24, f"S{i}/2023-01-01", f"S{i}/2023-01-01", c * 64, d * 64)
        for i, c, d in ((1, "b", "c"), (2, "d", "e"))
    )
    roots = {
        p.part: {"frame": str(i) * 64, "daily": "8" * 64, "hourly": "9" * 64} for i, p in enumerate(parts, 2)
    }
    readers = []
    for part in parts:
        pair = []
        for side in ("first", "second"):
            folder = tmp_path / f"{part.part}-{side}"
            folder.mkdir(mode=0o700)
            for table in ("frame", "daily", "hourly"):
                (folder / f"{table}.parquet").write_bytes(f"{part.part} {table}".encode())
            pair.append(stream.ReaderOutput(folder, {"daily": part.daily, "hourly": part.hourly}))
        readers.append(tuple(pair))
    edition = phase.Edition(
        plan, engine.sha256, tuple(phase.FrozenPart(p, roots[p.part]["frame"]) for p in parts), 2, 48
    )
    state = SimpleNamespace(events=[], bad_frame=False)

    def fake_execute(
        _engine, part, primary, work, *, deadline, second=None, agreement=None, compression=None, **kwargs
    ):
        operation = "compare" if second else "decide"
        state.events.append((operation, part.part))
        primary.inventory(part)
        if second is not None:
            second.inventory(part)
            for table in ("frame", "daily", "hourly"):
                stream._require(
                    (primary.directory / f"{table}.parquet").read_bytes()
                    == (second.directory / f"{table}.parquet").read_bytes()
                )
        result_roots = roots[part.part].copy()
        if state.bad_frame:
            result_roots["frame"] = "0" * 64
        result = stream._agreement(part, result_roots, 24)
        if second is None:
            data = b"compressed decision evidence\n"
            (work / "decisions.tsv.zst").write_bytes(data)
            result.update(
                schema="bettong.stream-result/1",
                decisions="7" * 64,
                decision_sha256="5" * 64,
                counts={"daily-max/SAT/": 1, "daily-mean/SAT/": 1},
            )
        result["digest"] = digest_of(result)
        if second is None:
            result["artifact"] = {
                "encoding": "zstd",
                "level": compression,
                "sha256": hashlib.sha256(data).hexdigest(),
                "bytes": len(data),
            }
        return result

    monkeypatch.setattr(phase, "execute_part", fake_execute)

    def directory(name):
        path = tmp_path / name
        path.mkdir(mode=0o700)
        return path

    def compare(pairs=None):
        work = directory("compare")
        digest = phase.compare(
            engine,
            edition,
            edition.digest(),
            readers if pairs is None else pairs,
            work,
            deadline=time.monotonic() + 30,
        )
        return work / "agreement.jsonl", digest

    def begin():
        state.events.append(("begin", None))
        return "6" * 64

    def decide(agreement, digest, primary=None, callback=begin):
        work = directory("decide")
        result = phase.decide(
            engine,
            edition,
            edition.digest(),
            [p[0] for p in readers] if primary is None else primary,
            work,
            deadline=time.monotonic() + 30,
            agreements=agreement,
            agreement_sha=digest,
            begin=callback,
        )
        return work / "results.jsonl", result

    return SimpleNamespace(
        parts=parts,
        roots=roots,
        readers=readers,
        edition=edition,
        engine=engine,
        state=state,
        compare=compare,
        decide=decide,
        begin=begin,
    )


def test_complete_agreement_precedes_marker_and_all_decisions(context):
    agreement, sha = context.compare()
    assert sha == hashlib.sha256(agreement.read_bytes()).hexdigest()
    results, digest = context.decide(agreement, sha)
    assert digest == hashlib.sha256(results.read_bytes()).hexdigest()
    assert context.state.events == [
        ("compare", "p1"),
        ("compare", "p2"),
        ("begin", None),
        ("decide", "p1"),
        ("decide", "p2"),
    ]


@pytest.mark.parametrize("kind", ["missing", "extra", "swapped"])
def test_incomplete_or_out_of_order_reader_pairs_refused(context, kind):
    readers = context.readers
    pairs = {"missing": readers[:1], "extra": readers + readers[:1], "swapped": readers[::-1]}[kind]
    with pytest.raises(ValidationError):
        context.compare(pairs)
    assert not any(event[0] in ("begin", "decide") for event in context.state.events)


def test_second_reader_byte_disagreement_refused(context):
    (context.readers[-1][1].directory / "hourly.parquet").write_bytes(b"different bytes")
    with pytest.raises(ValidationError):
        context.compare()
    assert not any(event[0] in ("begin", "decide") for event in context.state.events)


def test_frame_root_is_bound_to_frozen_edition(context):
    context.state.bad_frame = True
    with pytest.raises(ValidationError):
        context.compare()
    assert not any(event[0] in ("begin", "decide") for event in context.state.events)


@pytest.mark.parametrize("kind", ["missing", "extra", "swapped", "damaged_last", "changed_last"])
def test_all_primary_inventories_checked_before_begin(context, kind):
    agreement, sha = context.compare()
    primary = [p[0] for p in context.readers]
    if kind == "missing":
        primary = primary[:1]
    elif kind == "extra":
        primary += primary[:1]
    elif kind == "swapped":
        primary.reverse()
    elif kind == "damaged_last":
        (primary[-1].directory / "frame.parquet").unlink()
    else:
        (primary[-1].directory / "frame.parquet").write_bytes(b"substituted after comparison")
    with pytest.raises((ValidationError, OSError)):
        context.decide(agreement, sha, primary)
    assert not any(event[0] in ("begin", "decide") for event in context.state.events)


def test_tampered_agreement_refused_before_begin(context):
    agreement, sha = context.compare()
    altered = agreement.read_bytes() + b"{}\n"
    agreement.unlink()
    agreement.write_bytes(altered)
    with pytest.raises(ValidationError):
        context.decide(agreement, sha)
    assert not any(event[0] in ("begin", "decide") for event in context.state.events)


def test_failed_begin_never_runs_decisions(context):
    agreement, sha = context.compare()

    def fail():
        context.state.events.append(("begin", None))
        raise RuntimeError("ledger failure")

    with pytest.raises(RuntimeError, match="ledger failure"):
        context.decide(agreement, sha, callback=fail)
    assert context.state.events[-1] == ("begin", None)


@pytest.mark.parametrize("change", ["empty", "part_order", "overlap", "plan", "profile", "units", "rows"])
def test_edition_rejects_invalid_partition_boundaries_and_totals(context, change):
    edition = context.edition
    a, b = edition.parts
    if change == "empty":
        edition = replace(edition, parts=())
    elif change == "part_order":
        edition = replace(edition, parts=(b, a))
    elif change == "overlap":
        edition = replace(
            edition, parts=(a, replace(b, part=replace(b.part, first=a.part.last, last=a.part.last)))
        )
    elif change == "plan":
        edition = replace(edition, parts=(a, replace(b, part=replace(b.part, plan="0" * 64))))
    elif change == "profile":
        edition = replace(edition, parts=(a, replace(b, part=replace(b.part, profile="series"))))
    elif change == "units":
        edition = replace(edition, units=3)
    else:
        edition = replace(edition, rows=49)
    with pytest.raises(ValidationError):
        edition.digest()


def test_pending_agreement_replacement_is_refused(context, monkeypatch):
    execute = phase.execute_part

    def replace_pending(engine, part, primary, work, **kwargs):
        if part.part == "p2":
            pending = work.parent / "agreement.pending"
            pending.unlink()
            pending.write_bytes(b"substituted manifest\n")
        return execute(engine, part, primary, work, **kwargs)

    monkeypatch.setattr(phase, "execute_part", replace_pending)
    with pytest.raises(ValidationError):
        context.compare()


def test_pending_agreement_in_place_mutation_is_refused(context, monkeypatch):
    execute = phase.execute_part

    def corrupt_pending(engine, part, primary, work, **kwargs):
        if part.part == "p2":
            with (work.parent / "agreement.pending").open("r+b") as other:
                other.write(b"X")
        return execute(engine, part, primary, work, **kwargs)

    monkeypatch.setattr(phase, "execute_part", corrupt_pending)
    with pytest.raises(ValidationError):
        context.compare()


def test_untrusted_edition_rejected_before_comparison(context, tmp_path):
    work = tmp_path / "untrusted"
    work.mkdir(mode=0o700)
    with pytest.raises(ValidationError):
        phase.compare(
            context.engine,
            context.edition,
            "0" * 64,
            context.readers,
            work,
            deadline=time.monotonic() + 30,
        )
    assert context.state.events == []


def test_edition_rejects_wrong_engine_identity(context, tmp_path):
    work = tmp_path / "wrong-engine"
    work.mkdir(mode=0o700)
    wrong = replace(context.engine, sha256="0" * 64)
    with pytest.raises(ValidationError):
        phase.compare(
            wrong,
            context.edition,
            context.edition.digest(),
            context.readers,
            work,
            deadline=time.monotonic() + 30,
        )
    assert context.state.events == []
