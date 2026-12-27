"""Batch mapping and bounded failure behavior."""

from fractions import Fraction

import pytest

from bettong import native
from bettong.errors import ValidationError
from bettong.linear import Equation, Problem


def problem(value: int) -> Problem:
    return Problem((), (), (Equation("=", (), (), Fraction(value)),))


def test_batch_preserves_order_skips_and_value_not_tested(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = []

    def evaluate(engine, plan, problems, *, timeout):
        calls.append([p.equations[0].constant for p in problems])
        return [{"fits": p.equations[0].constant == 0} for p in problems]

    monkeypatch.setattr(native, "evaluate", evaluate)
    monkeypatch.setattr(native, "MAX_PAIRS", 2)
    slots = [{} for _ in range(6)]
    pending = [
        (problem(0), True, slots[0]),
        ("unlisted_code", True, slots[1]),
        (problem(1), False, slots[2]),
        (problem(0), False, slots[3]),
        (problem(-1), True, slots[4]),
        (problem(0), True, slots[5]),
    ]
    native._batch(None, "a" * 64, iter(pending))
    assert calls == [[0, 1], [0, -1], [0]]
    assert slots == [
        {"result": "fits", "reason": ""},
        {"result": "undecided", "reason": "unlisted_code"},
        {"result": "fails", "reason": ""},
        {"result": "undecided", "reason": "value_not_tested"},
        {"result": "fails", "reason": ""},
        {"result": "fits", "reason": ""},
    ]


def test_batch_refuses_short_reply_and_failed_call(monkeypatch: pytest.MonkeyPatch) -> None:
    slots = [{}, {}]
    monkeypatch.setattr(native, "evaluate", lambda *a, **k: [{"fits": True}])
    with pytest.raises(ValidationError) as error:
        native._batch(None, "a" * 64, [(problem(0), True, slot) for slot in slots])
    assert error.value.code == "native_mismatch" and slots == [{}, {}]

    def fail(*args, **kwargs):
        raise ValidationError("failed", code="engine_invalid")

    monkeypatch.setattr(native, "evaluate", fail)
    with pytest.raises(ValidationError) as error:
        native._batch(None, "a" * 64, [(problem(0), True, slots[0])])
    assert error.value.code == "engine_invalid" and slots == [{}, {}]


def test_too_large_problem_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(native, "evaluate", lambda *a, **k: pytest.fail("engine called"))
    with pytest.raises(ValidationError) as error:
        native._batch(None, "a" * 64, [("problem_too_large", True, {})])
    assert error.value.code == "native_limit"


def test_batch_splits_on_serialized_byte_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = []

    def evaluate(engine, plan, problems, *, timeout):
        calls.append(len(problems))
        return [{"fits": True} for _ in problems]

    monkeypatch.setattr(native, "evaluate", evaluate)
    cost = len(native.encode(native._wire(problem(0)))) + 1
    monkeypatch.setattr(native, "MAX_BYTES", 512 + cost * 2)
    slots = [{} for _ in range(5)]
    native._batch(None, "a" * 64, [(problem(0), True, slot) for slot in slots])
    assert calls == [2, 2, 1]
    assert all(slot == {"result": "fits", "reason": ""} for slot in slots)
