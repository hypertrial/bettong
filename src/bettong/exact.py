"""Exact rational arithmetic: strict parsing, canonical formatting, scaling and SMT-LIB literals."""

import math
import re
from collections.abc import Sequence
from fractions import Fraction

from bettong.errors import ValidationError

_MAX_CHARS = 1000
_RATIONAL = re.compile(r"-?[0-9]+(?:/[0-9]+|\.[0-9]+)?")


def _invalid(message: str) -> ValidationError:
    return ValidationError(
        message,
        code="invalid_rational",
        next_action=f'Supply an integer, "a/b" or a plain decimal string of at most {_MAX_CHARS} characters.',
    )


def _digits(value: int) -> str:
    try:
        return str(value)
    except ValueError as error:  # Python caps int-to-string conversion length
        raise _invalid("integer has too many digits to write out") from error


def _exact(value: Fraction | int) -> Fraction:
    if isinstance(value, bool) or not isinstance(value, Fraction | int):
        raise ValidationError(
            f"exact arithmetic needs a Fraction or int, not {type(value).__name__}",
            code="invalid_rational",
            next_action="Convert the original text with parse_rational.",
        )
    return Fraction(value)


def parse_rational(value: str | int) -> Fraction:
    """Return the exact value of an integer, or of a string such as "-3", "3/4" or "0.25".

    Raises ValidationError (invalid_rational) on floats, booleans and other types, exponents,
    whitespace, a leading "+", non-ASCII digits, a zero denominator, more than 1000 characters and more
    digits than the interpreter's limit on reading integers.
    """
    if isinstance(value, bool) or not isinstance(value, str | int):
        raise _invalid(f"a rational cannot be given as {type(value).__name__}")
    text = value if isinstance(value, str) else _digits(value)
    if len(text) > _MAX_CHARS:
        raise _invalid(f"rational is longer than {_MAX_CHARS} characters")
    if not _RATIONAL.fullmatch(text):
        raise _invalid(f"not an exact rational: {text[:80]!r}")
    try:
        return Fraction(text)
    except ZeroDivisionError as error:
        raise _invalid("rational has a zero denominator") from error
    except ValueError as error:  # Python caps string-to-int conversion length, and the cap can be lowered
        raise _invalid("rational has too many digits to read") from error


def format_rational(value: Fraction) -> str:
    """Return value in lowest terms, such as "-3/4" or "5".

    Raises ValidationError (invalid_rational) when value is not a Fraction or int, or has too many
    digits to write out.
    """
    value = _exact(value)
    numerator = _digits(value.numerator)
    return numerator if value.denominator == 1 else f"{numerator}/{_digits(value.denominator)}"


def scale_to_integers(values: Sequence[Fraction]) -> tuple[int, list[int]]:
    """Return the least common denominator of values and each value multiplied by it.

    An empty sequence gives (1, []). Raises ValidationError (invalid_rational) when an item is not a
    Fraction or int.
    """
    exact = [_exact(value) for value in values]
    scale = math.lcm(*(value.denominator for value in exact))
    return scale, [value.numerator * (scale // value.denominator) for value in exact]


def interval(center: Fraction, radius: Fraction) -> tuple[Fraction, Fraction]:
    """Return the bounds (center - radius, center + radius).

    Raises ValidationError (invalid_rational when an argument is not a Fraction or int,
    negative_radius when radius is below zero).
    """
    center, radius = _exact(center), _exact(radius)
    if radius < 0:
        raise ValidationError(
            "interval radius is negative",
            code="negative_radius",
            next_action="Supply a radius of zero or more.",
        )
    return center - radius, center + radius


def contains(bounds: tuple[Fraction, Fraction], value: Fraction) -> bool:
    """Return True when value lies in the closed interval bounds, endpoints included.

    Raises ValidationError (invalid_rational) when a bound or value is not a Fraction or int.
    """
    lower, upper, point = (_exact(item) for item in (*bounds, value))
    return lower <= point <= upper


def smt_real(value: Fraction) -> str:
    """Return value as an SMT-LIB real term, such as "5.0", "(/ 1.0 2.0)" or "(- (/ 3.0 4.0))".

    Raises ValidationError (invalid_rational) when value is not a Fraction or int, or has too many
    digits to write out.
    """
    value = _exact(value)
    term = f"{_digits(abs(value.numerator))}.0"
    if value.denominator != 1:
        term = f"(/ {term} {_digits(value.denominator)}.0)"
    return f"(- {term})" if value < 0 else term
