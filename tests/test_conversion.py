"""Adversarial tests for exact conversion of a frozen synthetic frame."""

from collections.abc import Callable, Iterator
from typing import Any, cast

import pytest

from bettong.conversion import verify
from bettong.errors import ValidationError


def refused(rows: Any, rules: Any) -> ValidationError:
    with pytest.raises(ValidationError) as error:
        verify(rows, rules)
    assert error.value.code == "conversion_invalid"
    return error.value


def test_exact_affine_conversion_and_ordered_stream() -> None:
    rules = (("a", ((10, 0, 1), (2, 1, 3))), ("b", ((-10, 0, 1), (1, -1, 2))))
    rows = (("a", ("-1.20", "1"), (-12, 1)), ("b", ("0.50", "3"), (-5, 1)))
    assert cast(Callable[..., object], verify)(iter(rows), rules) is None


def test_all_allowed_frame_and_width_boundaries() -> None:
    rules = tuple((f"id-{i}", ((1, 0, 1),) * 64) for i in range(1025))
    rows = ((key, ("0",) * 64, (0,) * 64) for key, _ in rules)
    assert cast(Callable[..., object], verify)(rows, rules) is None
    assert (
        cast(Callable[..., object], verify)((("x" * 128, ("0" * 640,), (0,)),), (("x" * 128, ((1, 0, 1),)),))
        is None
    )
    huge = (1 << 4096) - 1
    assert cast(Callable[..., object], verify)((("x", ("1",), (huge,)),), (("x", ((huge, 0, 1),)),)) is None


@pytest.mark.parametrize(
    "raw", ["", "+1", ".1", "1.", " 1", "1 ", "1e0", "1_0", "--1", "１", "1\n", "0" * 641, 1, None]
)
def test_rejects_non_decimal_or_out_of_bounds_raw(raw: Any) -> None:
    refused((("a", (raw,), (1,)),), (("a", ((1, 0, 1),)),))


@pytest.mark.parametrize(
    ("raw", "rule", "value"),
    [
        ("0.5", (1, 0, 1), 0),
        ("-0.5", (1, 0, 1), -1),
        ("1.2", (10, 0, 1), 13),
        ("1", (1, 0, 1), True),
        ("1", (1, 0, 1), 1.0),
        ("1", (1 << 4096, 0, 1), 1 << 4096),
        ("1", (1, 0, 1), 1 << 4096),
    ],
)
def test_rejects_rounding_wrong_values_and_invalid_integers(raw: Any, rule: Any, value: Any) -> None:
    refused((("a", (raw,), (value,)),), (("a", (rule,)),))


@pytest.mark.parametrize(
    "rules",
    [
        (),
        [("a", ((1, 0, 1),))],
        (("", ((1, 0, 1),)),),
        ((" ", ((1, 0, 1),)),),
        (("x" * 129, ((1, 0, 1),)),),
        ((1, ((1, 0, 1),)),),
        (("a", ((1, 0, 1),)), ("a", ((1, 0, 1),))),
        tuple((str(i), ((1, 0, 1),)) for i in range(1026)),
        (("a", ()),),
        (("a", ((1, 0, 1),) * 65),),
        (("a", [(1, 0, 1)]),),
        (("a", ([1, 0, 1],)),),
        (("a", ((0, 0, 1),)),),
        (("a", ((1, 0, 0),)),),
        (("a", ((1, 0, -1),)),),
        (("a", ((True, 0, 1),)),),
        (("a", ((1, False, 1),)),),
        (("a", ((1, 0, True),)),),
        (("a", ((1, 1 << 4096, 1),)),),
        (("a", ((1, 0, 1 << 4096),)),),
        (("a", ((1, 0),)),),
        (("a", ((1, 0, 1),)), ("b", ((1, 0, 1), (1, 0, 1)))),
    ],
)
def test_rejects_invalid_rule_frames(rules: Any) -> None:
    refused((("a", ("1",), (1,)),), rules)


@pytest.mark.parametrize(
    "rows",
    [
        (),
        (("a", ("1",), (1,)),),
        (("a", ("1",), (1,)), ("b", ("2",), (2,)), ("c", ("3",), (3,))),
        (("b", ("2",), (2,)), ("a", ("1",), (1,))),
        (("a", ("1",), (1,)), ("a", ("2",), (2,))),
        (("a", ("1",), (1,)), ("b", ("2",), (3,))),
        (("a", ("1",), (1,)), ("b", ("2", "3"), (2, 3))),
        (("a", ("1",), (1,)), ("b", ["2"], (2,))),
        (("a", ("1",), (1,)), ("b", ("2",), [2])),
        (("a", ("1",), (1,)), ("b", ("2",))),
    ],
)
def test_rejects_missing_extra_reordered_or_malformed_rows(rows: Any) -> None:
    refused(iter(rows), (("a", ((1, 0, 1),)), ("b", ((1, 0, 1),))))


def test_reader_failure_propagates_even_after_last_expected_row() -> None:
    class ReaderFailure(Exception):
        pass

    def reader() -> Iterator[tuple[str, tuple[str, ...], tuple[int, ...]]]:
        yield ("a", ("1",), (1,))
        raise ReaderFailure("reader failed")

    with pytest.raises(ReaderFailure):
        verify(reader(), (("a", ((1, 0, 1),)),))


def test_invalid_input_is_not_disclosed_in_validation_error() -> None:
    private_id = "private-widget-identifier"
    private_value = "12345678901234567890.123"
    error = refused(((private_id, (private_value,), (0,)),), ((private_id, ((1, 0, 1),)),))
    for rendered in (str(error), repr(error.to_dict())):
        assert private_id not in rendered
        assert private_value not in rendered
