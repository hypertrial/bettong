"""Pinned handoff retrieval never substitutes for fresh verification."""

from pathlib import Path

import pytest
from test_reconcile_handoff import case as case
from test_reconcile_handoff import frozen, invoke

from bettong.errors import BettongError
from bettong.reconcile_index import lookup


def test_lookup_pinned_handoff(case, capsys):
    pin, calls = case
    freeze = frozen(capsys)
    status, envelope = invoke(
        capsys,
        "investigate",
        "--plan",
        pin,
        "--frozen",
        freeze["freeze"]["sha256"],
        "--verify",
        "--handoff",
        "--summary",
    )
    assert status == 0
    data = envelope["data"]
    args = (pin, data["evidence"], data["report"]["sha256"], data["index"]["sha256"])
    count = len(calls)
    item = lookup(*args, job=0, ordinal=1)
    assert item["mode"] == "existing evidence"
    assert item["findings"][0]["finding"]["difference"] == "-1"
    assert [x["ordinal"] for x in lookup(*args, offset=0, limit=1)["findings"]] == [1]
    assert [x["ordinal"] for x in lookup(*args, offset=1, limit=1)["findings"]] == [2]
    assert len(calls) == count
    with pytest.raises(BettongError) as error:
        lookup(*args, job=1, ordinal=1)
    assert error.value.code == "reconciliation_invalid"
    report = Path(data["report"]["path"])
    report.write_bytes(report.read_bytes() + b"tampered")
    with pytest.raises(BettongError) as error:
        lookup(*args, ordinal=1)
    assert error.value.code == "reconciliation_mismatch"


def test_lookup_rejects_changed_index_and_swapped_pins(case, capsys):
    pin, _ = case
    freeze = frozen(capsys)
    status, envelope = invoke(
        capsys,
        "investigate",
        "--plan",
        pin,
        "--frozen",
        freeze["freeze"]["sha256"],
        "--verify",
        "--handoff",
        "--summary",
    )
    assert status == 0
    data = envelope["data"]
    args = (pin, data["evidence"], data["report"]["sha256"], data["index"]["sha256"])
    with pytest.raises(BettongError) as error:
        lookup(pin, "0" * 64, *args[2:])
    assert error.value.code == "reconciliation_mismatch"
    index = Path(data["index"]["path"])
    index.write_bytes(index.read_bytes() + b" ")
    with pytest.raises(BettongError) as error:
        lookup(*args)
    assert error.value.code == "reconciliation_mismatch"


def test_exception_priority_keeps_ordinals_and_lists_overflow():
    from bettong.reconcile_handoff import summary

    result = {
        "mode": "replayed",
        "plan": "p",
        "evidence": "e",
        "qualification": "pending",
        "independent_review": "pending",
        "groups": {
            "a": {
                "verdict": "SAT",
                "proof": "accepted",
                "difference": "0",
                "recomputed": "1",
                "reported": "1",
            },
            "b": {"verdict": "UNKNOWN", "proof": "inapplicable", "missing": ["x" * 128] * 256},
            "c": {
                "verdict": "UNSAT",
                "proof": "accepted",
                "difference": "-1",
                "recomputed": "1",
                "reported": "2",
            },
        },
    }
    result = summary(result)
    assert [entry["index"] for entry in result["preview"]] == [2, 0]
    assert result["omitted_ordinals"] == [1]
    assert result["omitted_exception_pages"] == [{"offset": 0, "limit": 10}]
    assert result["omitted_entries"] == 1
    assert result["verdicts"] == {"SAT": 1, "UNKNOWN": 1, "UNSAT": 1}


def test_trusted_identity_avoids_full_scans_and_rejects_changes(case, capsys, monkeypatch):
    from bettong import reconcile, reconcile_index

    pin, _ = case
    freeze = frozen(capsys)
    status, envelope = invoke(
        capsys,
        "investigate",
        "--plan",
        pin,
        "--frozen",
        freeze["freeze"]["sha256"],
        "--verify",
        "--handoff",
        "--summary",
    )
    assert status == 0
    data = envelope["data"]
    args = (pin, data["evidence"], data["report"]["sha256"], data["index"]["sha256"])
    identity = reconcile_index.capture_identity(args[0], args[2], args[3])
    original_hash = reconcile_index.hashlib.sha256
    sizes = []

    def hashing(raw=b""):
        sizes.append(len(raw))
        return original_hash(raw)

    def no_manifest_scan(*args):
        raise AssertionError("index was reread")

    monkeypatch.setattr(reconcile, "_asset", no_manifest_scan)
    monkeypatch.setattr(reconcile_index.hashlib, "sha256", hashing)
    selected = lookup(*args, job=0, ordinal=1, identity=identity)
    assert selected["findings"][0]["ordinal"] == 1
    assert len(sizes) == 2  # one pinned job index block and one finding
    assert sizes[0] < Path(data["index"]["path"]).stat().st_size
    assert sizes[1] < Path(data["report"]["path"]).stat().st_size
    assert [item["ordinal"] for item in lookup(*args, job=0, identity=identity)["findings"]] == [1, 2]
    with pytest.raises(BettongError) as error:
        lookup(args[0], args[1], args[2], "0" * 64, identity=identity)
    assert error.value.code == "reconciliation_mismatch"
    report = Path(data["report"]["path"])
    report.write_bytes(report.read_bytes() + b"x")
    with pytest.raises(BettongError) as error:
        lookup(*args, ordinal=1, identity=identity)
    assert error.value.code == "reconciliation_mismatch"
