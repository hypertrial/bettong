"""Sensitivity contracts for independently agreed bounded observations."""

import pytest

from bettong.errors import ValidationError
from bettong.sensitivity import substitution


def run(frame, rows, *, published=(100,), tolerance=50, second=None):
    return substitution(
        frame, iter(rows), iter(rows if second is None else second), published=published, tolerance=tolerance
    )


@pytest.mark.parametrize(
    "difference, agrees",
    [(-1201, False), (-1200, False), (-1199, True), (1199, True), (1200, False), (1201, False)],
)
def test_strict_mean_tolerance_without_rounding(difference, agrees):
    frame = tuple(f"sample-{i}" for i in range(24))
    rows = tuple((key, (100 + (difference if i == 0 else 0),), (100,), False) for i, key in enumerate(frame))
    result = run(frame, rows)
    assert result.count == 24
    assert result.selected == 0
    assert result.totals == (2400 + difference,)
    assert result.shift == (0,)
    assert result.lower == (0,)
    assert result.upper == (0,)
    assert result.agrees is agrees


@pytest.mark.parametrize("shift", [-24000, 24000])
def test_large_signed_shift(shift):
    result = run(("one",), (("one", (100,), (100 + shift,), True),))
    assert result.count == 1
    assert result.selected == 1
    assert result.totals == (100,)
    assert result.shift == (shift,)
    assert result.lower == (min(0, shift),)
    assert result.upper == (max(0, shift),)
    assert result.agrees is True


def test_mixed_components_and_unselected_alternatives():
    frame = ("first", "second", "third")
    rows = (
        ("first", (10, -10), (15, -20), True),
        ("second", (30, 20), (22, 24), True),
        ("third", (20, 20), (999, -999), False),
    )
    result = run(frame, rows, published=(20, 10), tolerance=50)
    assert result.count == 3
    assert result.selected == 2
    assert result.totals == (60, 30)
    assert result.shift == (-3, -6)
    assert result.lower == (-8, -10)
    assert result.upper == (5, 4)
    assert result.agrees is True


def test_agreement_requires_every_component():
    rows = (("x", (0, 50), (0, 50), False),)
    assert run(("x",), rows, published=(0, 0)).agrees is False


@pytest.mark.parametrize(
    "frame", [(), ("a", "a"), ("",), (" ",), (True,), ["a"], tuple(str(i) for i in range(1025))]
)
def test_invalid_frame(frame):
    with pytest.raises(ValidationError) as error:
        run(frame, (("a", (100,), (100,), False),))
    assert error.value.code == "sensitivity_invalid"


@pytest.mark.parametrize("published", [(), (True,), (1.0,), [1], tuple(range(65))])
def test_invalid_published(published):
    with pytest.raises(ValidationError) as error:
        run(("x",), (("x", (1,), (1,), False),), published=published)
    assert error.value.code == "sensitivity_invalid"


@pytest.mark.parametrize("tolerance", [0, -1, True, 1.0, None, "50"])
def test_invalid_tolerance(tolerance):
    with pytest.raises(ValidationError) as error:
        run(("x",), (("x", (1,), (1,), False),), tolerance=tolerance)
    assert error.value.code == "sensitivity_invalid"


@pytest.mark.parametrize("side", ["primary", "secondary"])
@pytest.mark.parametrize(
    "kind",
    [
        "short",
        "extra",
        "reordered",
        "key",
        "observed",
        "alternative",
        "selected",
        "bool-value",
        "width",
        "shape",
    ],
)
def test_complete_readers_and_strict_types(side, kind):
    frame = ("a", "b", "c")
    good = (("a", (100,), (101,), True), ("b", (99,), (99,), False), ("c", (101,), (102,), True))
    bad = list(good)
    if kind == "short":
        bad.pop()
    elif kind == "extra":
        bad.append(good[-1])
    elif kind == "reordered":
        bad[-2:] = reversed(bad[-2:])
    elif kind == "key":
        bad[-1] = ("wrong", (101,), (102,), True)
    elif kind == "observed":
        bad[-1] = ("c", (102,), (102,), True)
    elif kind == "alternative":
        bad[-1] = ("c", (101,), (103,), True)
    elif kind == "selected":
        bad[-1] = ("c", (101,), (102,), 1)
    elif kind == "bool-value":
        bad[-1] = ("c", (True,), (102,), True)
    elif kind == "width":
        bad[-1] = ("c", (101, 5), (102, 5), True)
    else:
        bad[-1] = ("c", (101,), (102,))
    first, second = (bad, good) if side == "primary" else (good, bad)
    with pytest.raises(ValidationError) as error:
        run(frame, first, second=second)
    assert error.value.code == "sensitivity_invalid"


def test_identical_malformed_readers_do_not_validate_each_other():
    bad = (("x", (True,), (1,), False),)
    with pytest.raises(ValidationError) as error:
        run(("x",), bad)
    assert error.value.code == "sensitivity_invalid"


def test_maximum_frame_accepted():
    frame = tuple(f"sample-{i}" for i in range(1024))
    rows = tuple((key, (100,), (100,), False) for key in frame)
    result = run(frame, rows)
    assert result.count == 1024
    assert result.selected == 0
    assert result.totals == (102400,)
    assert result.agrees is True
