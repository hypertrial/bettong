"""Sparse corrected CSV preserves exact projection and cleans bounded staging."""

import hashlib
import shutil
import time

import pytest
import test_stream_csv as base

from bettong import stream_csv, stream_lifecycle
from bettong.errors import BettongError

case = base.case


class Staged:
    table = "daily"

    def __init__(self, source, part, *, fault=None):
        self.source, self.part, self.fault = source, part, fault
        self.paths = []

    def budget(self):
        return 1_000_000

    def stage(self, store, path, deadline, reserve):
        self.paths.append(path)
        reserve(self.budget())
        if self.fault == "missing":
            raise OSError("missing source")
        shutil.copyfile(self.source, path)
        if self.fault == "corrupt":
            path.write_bytes(b"corrupted")


@pytest.fixture
def sparse_case(case, tmp_path, monkeypatch):
    pins = {"results_started": "a", "stream_results": "b"}
    work = tmp_path / "scratch"
    work.mkdir(mode=0o700)
    for index, frozen in enumerate(case.edition.parts):
        frozen.part.part = f"p{index:06d}"
    monkeypatch.setattr(stream_lifecycle, "source_map", lambda *args: {})
    monkeypatch.setattr(stream_csv.stream_decisions, "_records", lambda *args, **kwargs: iter(case.records))
    baseline = b"".join(stream_csv.pieces(None, case.contract, pins, deadline=time.monotonic() + 30))
    sources = {}
    for frozen, (agreement, _) in zip(case.edition.parts, case.records, strict=True):
        sha = agreement["readers"][0]["daily"]
        sources[sha] = Staged(case.paths[sha], frozen.part.part)
    monkeypatch.setattr(stream_lifecycle, "source_map", lambda *args: sources)
    return case, pins, work, sources, baseline


def _run(case, pins, work, reserve):
    return stream_csv.pieces(
        None, case.contract, pins, deadline=time.monotonic() + 30, work=work, reserve=reserve
    )


def test_sparse_projection_and_descriptor_match_complete_original(sparse_case):
    case, pins, work, sources, expected = sparse_case
    reservations = []
    assert b"".join(_run(case, pins, work, reservations.append)) == expected
    assert reservations == [1_000_000]
    assert not list(work.iterdir())
    receipt = stream_csv.descriptor(
        None, case.contract, pins, deadline=time.monotonic() + 30, work=work, reserve=reservations.append
    )
    assert receipt == {"sha256": hashlib.sha256(expected).hexdigest(), "bytes": len(expected)}
    assert not list(work.iterdir())
    assert all(len(source.paths) == 4 for source in sources.values())


@pytest.mark.parametrize("fault", ["missing", "corrupt", "wrong_part", "unmapped"])
def test_invalid_sparse_source_refused_and_cleaned(sparse_case, fault):
    case, pins, work, sources, _ = sparse_case
    first = next(iter(sources.values()))
    if fault in ("missing", "corrupt"):
        first.fault = fault
    elif fault == "wrong_part":
        first.part = "wrong"
    else:
        sources.pop(next(iter(sources)))
    with pytest.raises((BettongError, OSError)):
        b"".join(_run(case, pins, work, lambda _: None))
    assert not list(work.iterdir())


def test_generator_close_cleans_active_staging(sparse_case):
    case, pins, work, sources, _ = sparse_case
    iterator = _run(case, pins, work, lambda _: None)
    next(iterator)  # header
    next(iterator)  # first result, while staged file remains open
    assert any(source.paths for source in sources.values())
    iterator.close()
    assert not list(work.iterdir())


def test_reservation_failure_precedes_staging(sparse_case):
    case, pins, work, sources, _ = sparse_case

    def deny(_):
        raise OSError("reservation denied")

    with pytest.raises(OSError):
        b"".join(_run(case, pins, work, deny))
    assert not any(source.paths for source in sources.values())
    assert not list(work.iterdir())


def test_missing_work_or_reservation_refused(sparse_case):
    case, pins, work, _, _ = sparse_case
    for kwargs in ({}, {"work": work}, {"reserve": lambda _: None}):
        with pytest.raises(BettongError):
            list(stream_csv.pieces(None, case.contract, pins, deadline=time.monotonic() + 30, **kwargs))


def test_reordered_sparse_parts_refused(sparse_case):
    case, pins, work, _, _ = sparse_case
    case.edition.parts = tuple(reversed(case.edition.parts))
    case.records.reverse()
    with pytest.raises(BettongError):
        b"".join(_run(case, pins, work, lambda _: None))
    assert not list(work.iterdir())
