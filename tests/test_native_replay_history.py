"""Offline correction history is recounted and linked to its predecessor."""

from copy import deepcopy
from pathlib import Path

import pytest

from bettong import replaykit
from bettong.errors import ValidationError


@pytest.fixture
def editions(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(replaykit, "reading_fields", lambda contract, name: {"t": {"x"}})
    contract = {"claims": [{"id": "c"}]}
    first = replaykit._Edition(
        contract,
        {"claim_digest": "a", "supersedes": None},
        {"frame": [["c", "u"]], "rows": [["u", "t", "source", "r", {"x": "1"}]]},
        [{"claim": "c", "unit": "u", "verdict": "SAT"}],
    )
    second = deepcopy(first)
    second.manifest.update(claim_digest="b", supersedes="a")
    second.columns["rows"][0][4]["x"] = "2"
    second.results[0]["verdict"] = "UNSAT"
    return first, second


def test_correction_recounts_and_rejects_disconnected_history(editions) -> None:
    first, second = editions
    result = replaykit._correction_history(first, second)
    assert result["claims"]["c"] == {
        "added_after_results": 0,
        "data_changed": 1,
        "verdict_changed": 1,
        "verdict_not_recorded": 0,
    }
    for mutate in (
        lambda x: x.manifest.update(supersedes="wrong"),
        lambda x: x.columns.update(frame=[]),
        lambda x: x.columns.update(rows=deepcopy(first.columns["rows"])),
        lambda x: x.results[0].update(unit="other"),
        lambda x: x.contract.update(claims=[]),
    ):
        bad = deepcopy(second)
        mutate(bad)
        with pytest.raises(ValidationError):
            replaykit._correction_history(first, bad)


def test_history_verifier_requires_predecessor_and_truthful_history(
    editions, monkeypatch: pytest.MonkeyPatch
) -> None:
    first, second = editions
    actual = replaykit._correction_history(first, second)
    reports = [{}, actual]

    class Worker:
        def close(self):
            pass

    monkeypatch.setattr(replaykit, "Workers", lambda _: Worker())
    monkeypatch.setattr(replaykit, "worker_count", lambda _: 1)

    def verify(folder, solver, adapter, workers, claim, *, editions, trusted_edition):
        index = len(editions)
        edition = (first, second)[index]
        if claim != edition.manifest["claim_digest"] or trusted_edition != f"m{index}":
            raise ValidationError("wrong identity", code="trusted_digest_mismatch")
        editions.append(edition)
        return replaykit.KitResult(
            claim, "promoted", {}, 1, 0, (), None, {}, {}, {"history": reports[index]}, False
        )

    monkeypatch.setattr(replaykit, "_verify", verify)
    candidates = [(Path("original"), "a", "m0"), (Path("corrected"), "b", "m1")]
    assert all(item.history_checked for item in replaykit.verify_native_history(candidates))
    for bad in (
        [],
        [candidates[1]],
        [candidates[0], (Path("corrected"), "a", "m1")],
        [candidates[0], (Path("corrected"), "b", "wrong")],
    ):
        with pytest.raises(ValidationError):
            replaykit.verify_native_history(bad)
    reports[1] = {}
    with pytest.raises(ValidationError):
        replaykit.verify_native_history(candidates)
