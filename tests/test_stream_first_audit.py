"""First-exposure audit projection from fully replayed decision bytes."""

import hashlib
import time
from types import SimpleNamespace

import pyarrow as pa
import pytest

from bettong import stream_audit
from bettong.errors import ValidationError


def _line(unit, claim, verdict, *, reason="", reading="fits", wider="", flags=""):
    return ("\t".join((unit, claim, verdict, reason, reading, "", wider, "", flags, "")) + "\n").encode()


def _write(path, data):
    with pa.output_stream(str(path), compression="zstd") as output:
        output.write(data)


def _result(data, units, pairs):
    return {"units": units, "pairs": pairs, "decision_sha256": hashlib.sha256(data).hexdigest()}


def _refused(call):
    with pytest.raises(ValidationError) as error:
        call()
    assert error.value.code == "stream_mismatch"


def test_wider_counts_both_claims_across_decompression_blocks(tmp_path):
    # The last rows cross the 256 KiB read boundary; flags may include gaps.
    rows = []
    for n in range(4000):
        unit = f"widget-{n:05}/day"
        rows.append(
            _line(unit, "daily-max", "UNSAT", reading="fails", wider="fits", flags="fits_wider,with_gaps")
        )
        rows.append(_line(unit, "daily-mean", "UNSAT", reading="fails", wider="fits", flags="fits_wider"))
    data = b"".join(rows)
    assert len(data) > 1 << 18
    path = tmp_path / "decisions.zst"
    _write(path, data)
    assert stream_audit._wider(path, _result(data, 4000, 8000), time.monotonic() + 30) == {
        "daily-max": 4000,
        "daily-mean": 4000,
    }


def test_wider_does_not_count_other_outcomes_or_gap_only(tmp_path):
    data = b"".join(
        [
            _line("a", "daily-max", "UNSAT", reading="fails", wider="fails"),
            _line("a", "daily-mean", "SAT", flags="with_gaps"),
            _line("b", "daily-max", "UNKNOWN", reason="missing", reading="undecided"),
            _line("b", "daily-mean", "UNSAT", reading="fails", wider="fits", flags="fits_wider,with_gaps"),
        ]
    )
    path = tmp_path / "decisions.zst"
    _write(path, data)
    assert stream_audit._wider(path, _result(data, 2, 4), time.monotonic() + 30) == {
        "daily-max": 0,
        "daily-mean": 1,
    }


@pytest.mark.parametrize(
    "damage", ["missing_newline", "missing_row", "altered", "wrong_hash", "wrong_pairs", "oversized"]
)
def test_wider_refuses_incomplete_or_unbound_logical_bytes(tmp_path, damage):
    data = _line("a", "daily-max", "SAT") + _line("a", "daily-mean", "SAT")
    expected = _result(data, 1, 2)
    actual = data
    if damage == "missing_newline":
        actual = data[:-1]
        expected = _result(actual, 1, 2)
    elif damage == "missing_row":
        actual = data.splitlines(keepends=True)[0]
        expected = _result(actual, 1, 2)
    elif damage == "altered":
        actual = data.replace(b"SAT", b"UNSAT", 1)
    elif damage == "wrong_hash":
        expected["decision_sha256"] = "0" * 64
    elif damage == "wrong_pairs":
        expected["pairs"] = 3
    else:
        actual = b"x" * 2049 + b"\n"
        expected = _result(actual, 1, 1)
    path = tmp_path / "decisions.zst"
    _write(path, actual)
    _refused(lambda: stream_audit._wider(path, expected, time.monotonic() + 30))


def test_wider_refuses_expired_deadline(tmp_path):
    data = _line("a", "daily-max", "SAT")
    path = tmp_path / "decisions.zst"
    _write(path, data)
    _refused(lambda: stream_audit._wider(path, _result(data, 1, 1), time.monotonic() - 1))


def _audit_case(monkeypatch, tmp_path, *, stale=False, count=4, suffix=None):
    contract = {
        "investigation": "synthetic",
        "content_sha256": "c" * 64,
        "mode": "frozen",
        "second_reader": {"files": []},
        "claims": [
            {"id": name, "check": "linear", "readings": [{"id": "kept-hours"}]}
            for name in ("daily-max", "daily-mean")
        ],
    }
    terminal = {"seq": 1}
    initial = [{"phase": "prepared"}, *(suffix or [])]

    class Ledger:
        def __init__(self):
            self.current = initial.copy()

        def events(self):
            return self.current.copy()

    ledger = Ledger()
    edition = SimpleNamespace(units=2, rows=48, engine="engine", plan="plan", digest=lambda: "edition")
    monkeypatch.setattr(
        stream_audit.stream_decisions, "_anchor", lambda *args: (contract, {}, "marker", "manifest")
    )
    monkeypatch.setattr(stream_audit, "retained_edition", lambda *args: edition)
    monkeypatch.setattr(stream_audit, "listed_sha256", lambda files: "reader")
    monkeypatch.setattr(stream_audit.audit, "_documents", lambda contract: [])
    monkeypatch.setattr(stream_audit.audit, "gate_failures", lambda *args: [])
    data = b"".join(
        [
            _line("a", "daily-max", "UNSAT", reading="fails", wider="fits", flags="fits_wider,with_gaps"),
            _line("a", "daily-mean", "SAT", flags="with_gaps"),
            _line("b", "daily-max", "UNSAT", reading="fails", wider="fails"),
            _line("b", "daily-mean", "UNKNOWN", reason="missing", reading="undecided"),
        ]
    )
    path = tmp_path / "decisions.zst"
    _write(path, data)
    result = _result(data, 2, 4)
    result["counts"] = {
        "daily-max/UNSAT/": 2,
        "daily-max/decided_with_gaps": 1,
        "daily-mean/SAT/": 1,
        "daily-mean/UNKNOWN/missing": 1,
        "daily-mean/decided_with_gaps": 1,
    }

    def recompute(
        store,
        active_ledger,
        active_terminal,
        work,
        workers,
        deadline,
        *,
        sample,
        observe,
        select=None,
        commitment=None,
        charge=None,
    ):
        assert (
            active_ledger is ledger
            and active_terminal == terminal
            and sample is False
            and commitment is None
            and charge is None
        )
        observe(result, path)
        if stale:
            ledger.current.append({"phase": "changed"})
        return count, None

    monkeypatch.setattr(stream_audit.stream_decisions, "_recompute", recompute)
    return lambda: stream_audit.build(
        None,
        ledger,
        terminal,
        tmp_path,
        workers=1,
        deadline=time.monotonic() + 30,
        window="day",
        example={},
        restrictions=[],
    )


def test_build_projects_fully_replayed_counts_and_headline(monkeypatch, tmp_path):
    report = _audit_case(monkeypatch, tmp_path)()
    assert report["verdict_totals"] == {
        "SAT": 1,
        "UNSAT": 2,
        "UNKNOWN": 1,
        "TIMEOUT": 0,
        "UNAVAILABLE": 0,
        "ERROR": 0,
    }
    assert report["reasons"] == {"daily-mean/UNKNOWN/missing": 1}
    assert report["claims"]["daily-max"]["contradictory"] == 2
    assert report["claims"]["daily-mean"]["inconclusive"] == 1
    maximum = report["headline"]["claims"]["daily-max"]
    mean = report["headline"]["claims"]["daily-mean"]
    assert (maximum["units"], maximum["fits_wider"], maximum["firm"], maximum["decided_with_gaps"]) == (
        2,
        1,
        1,
        1,
    )
    assert (mean["units"], mean["fits"], mean["undecided"], mean["decided_with_gaps"]) == (2, 1, 1, 1)
    assert mean["fits_by_reading"] == {"kept-hours": 1}


def test_build_refuses_stale_head_and_incomplete_replay(monkeypatch, tmp_path):
    _refused(_audit_case(monkeypatch, tmp_path, stale=True))
    _refused(_audit_case(monkeypatch, tmp_path, count=3))


@pytest.mark.parametrize(
    "phase", ["compare_readers", "acquire_sources", "check_population", "open_correction"]
)
def test_audit_refuses_intervening_activity(monkeypatch, tmp_path, phase):
    _refused(_audit_case(monkeypatch, tmp_path, suffix=[{"phase": phase, "status": "failed"}]))


def test_audit_permits_only_its_own_retry(monkeypatch, tmp_path):
    report = _audit_case(
        monkeypatch, tmp_path, suffix=[{"phase": "build_audit_report", "status": "failed"}]
    )()
    assert report["counts"]["processed"] == 4
