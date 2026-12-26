"""Exact rational parsing, formatting, scaling and SMT-LIB literals."""

import sys
from fractions import Fraction
from typing import Any

import pytest

from bettong.errors import ValidationError
from bettong.exact import format_rational, parse_rational, scale_to_integers, smt_real


@pytest.mark.parametrize(
    ("text", "value"),
    [
        ("-3", Fraction(-3)),
        ("0", Fraction(0)),
        ("-0", Fraction(0)),
        ("3/4", Fraction(3, 4)),
        ("-3/4", Fraction(-3, 4)),
        ("2/4", Fraction(1, 2)),  # unreduced input is accepted
        ("0.25", Fraction(1, 4)),
        ("-0.5", Fraction(-1, 2)),
        ("10.000", Fraction(10)),
        (7, Fraction(7)),
        (-12, Fraction(-12)),
        (0, Fraction(0)),
    ],
)
def test_parse_accepts_exact_forms(text: str | int, value: Fraction) -> None:
    result = parse_rational(text)
    assert type(result) is Fraction
    assert result == value


@pytest.mark.parametrize(
    "value",
    [
        0.5,  # float
        True,  # bool is an int subclass
        None,
        "1e3",  # exponent
        "1E3",
        "2.5e-1",
        " 3",  # whitespace
        "3 ",
        "3\n",
        "3 /4",
        "3/ 4",
        "- 3",
        "+3",  # leading plus
        "+3/4",
        "\u0663",  # Arabic-Indic digit three
        "\uff13/4",  # fullwidth digit three
        "1/0",  # zero denominator
        "-1/0",
        "0/0",
        "",
        "-",
        "/3",
        "3/",
        "1.5/2",  # decimal numerator in a fraction
        "1/-2",
        "1..2",
        "--3",
    ],
)
def test_parse_rejects_malformed_values(value: Any) -> None:
    with pytest.raises(ValidationError) as info:
        parse_rational(value)
    assert info.value.code == "invalid_rational"


def test_parse_length_limit_is_1000_characters() -> None:
    assert parse_rational("1" * 1000) == Fraction(int("1" * 1000))
    for too_long in ("1" * 1001, "-" + "1" * 1000):
        with pytest.raises(ValidationError) as info:
            parse_rational(too_long)
        assert info.value.code == "invalid_rational"


@pytest.mark.parametrize(
    "value", [pytest.param(10**5000, id="beyond-digit-limit"), pytest.param(10**1000, id="1001-digits")]
)
def test_parse_rejects_integers_too_long_to_write_out(value: int) -> None:
    # 10**1000 has 1001 digits; 10**5000 exceeds Python's int-to-string digit limit.
    with pytest.raises(ValidationError) as info:
        parse_rational(value)
    assert info.value.code == "invalid_rational"


def test_parse_under_a_lowered_digit_limit_raises_a_bettong_error() -> None:
    old = sys.get_int_max_str_digits()
    sys.set_int_max_str_digits(640)
    try:
        for value in ("1" * 700, "1/" + "1" * 700, "0." + "1" * 700, 10**700):
            with pytest.raises(ValidationError) as info:
                parse_rational(value)
            assert info.value.code == "invalid_rational"
    finally:
        sys.set_int_max_str_digits(old)


def test_parse_accepts_integer_with_exactly_1000_digits() -> None:
    assert parse_rational(10**999) == 10**999


@pytest.mark.parametrize(
    ("value", "text"),
    [
        (Fraction(-3, 4), "-3/4"),
        (Fraction(5), "5"),
        (Fraction(0), "0"),
        (Fraction(4, 2), "2"),  # always lowest terms
        (Fraction(6, -4), "-3/2"),
        (Fraction(-1, 3), "-1/3"),
    ],
)
def test_format_uses_lowest_terms_and_round_trips(value: Fraction, text: str) -> None:
    assert format_rational(value) == text
    assert parse_rational(text) == value


@pytest.mark.parametrize(
    "value",
    [
        pytest.param(Fraction(10**5000), id="huge-numerator"),
        pytest.param(Fraction(1, 10**5000), id="huge-denominator"),
    ],
)
def test_format_rejects_digits_too_long_to_write_out(value: Fraction) -> None:
    with pytest.raises(ValidationError) as info:
        format_rational(value)
    assert info.value.code == "invalid_rational"


@pytest.mark.parametrize(
    ("values", "scale", "scaled"),
    [
        ([Fraction(5)], 1, [5]),
        ([Fraction(1, 2), Fraction(1, 3), Fraction(-5, 6)], 6, [3, 2, -5]),
        ([Fraction(0), Fraction(-1, 4), Fraction(3, 8)], 8, [0, -2, 3]),
        # Denominators beyond float precision stay exact.
        (
            [Fraction(1, 2**61 - 1), Fraction(1, 2**61)],
            (2**61 - 1) * 2**61,
            [2**61, 2**61 - 1],
        ),
    ],
)
def test_scale_to_integers_uses_least_common_denominator(
    values: list[Fraction], scale: int, scaled: list[int]
) -> None:
    result_scale, result = scale_to_integers(values)
    assert (result_scale, result) == (scale, scaled)
    assert [Fraction(n, result_scale) for n in result] == values


def test_scale_to_integers_empty_input() -> None:
    assert scale_to_integers([]) == (1, [])


@pytest.mark.parametrize(
    ("value", "term"),
    [
        (Fraction(5), "5.0"),
        (Fraction(0), "0.0"),
        (Fraction(1, 2), "(/ 1.0 2.0)"),
        (Fraction(-5), "(- 5.0)"),
        (Fraction(-3, 4), "(- (/ 3.0 4.0))"),
        (Fraction(-1, 2), "(- (/ 1.0 2.0))"),
    ],
)
def test_smt_real_literals(value: Fraction, term: str) -> None:
    assert smt_real(value) == term


@pytest.mark.parametrize(
    "value",
    [
        pytest.param(Fraction(10**5000), id="huge-numerator"),
        pytest.param(Fraction(1, 10**5000), id="huge-denominator"),
    ],
)
def test_smt_real_rejects_digits_too_long_to_write_out(value: Fraction) -> None:
    with pytest.raises(ValidationError) as info:
        smt_real(value)
    assert info.value.code == "invalid_rational"


def _format(value: Any) -> object:
    return format_rational(value)


def _smt(value: Any) -> object:
    return smt_real(value)


def _scale(value: Any) -> object:
    return scale_to_integers([Fraction(1), value])


@pytest.mark.parametrize("bad", [0.5, True, "1/2", None], ids=["float", "bool", "str", "none"])
@pytest.mark.parametrize(
    "call",
    [
        _format,
        _smt,
        _scale,
    ],
    ids=lambda f: f.__name__,
)
def test_non_fraction_arguments_are_rejected(call: Any, bad: Any) -> None:
    with pytest.raises(ValidationError) as info:
        call(bad)
    assert info.value.code == "invalid_rational"


def test_int_arguments_are_exact() -> None:
    assert format_rational(5) == "5"
    assert smt_real(-5) == "(- 5.0)"
    assert scale_to_integers([1, Fraction(1, 2)]) == (2, [2, 1])
