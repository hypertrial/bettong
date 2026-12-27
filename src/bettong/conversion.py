"""Check declared affine conversions on the original tokens of a report frame."""

import re
from collections.abc import Iterable

from bettong.correspondence import Row
from bettong.errors import ValidationError

Scale = tuple[int, int, int]
Rules = tuple[tuple[str, tuple[Scale, ...]], ...]
_DECIMAL = re.compile(r"-?[0-9]+(?:[.][0-9]+)?")


def _require(valid: bool) -> None:
    if not valid:
        raise ValidationError(
            "The frozen conversion rules and projected reports do not agree.",
            code="conversion_invalid",
            next_action="Check the occurrence order, source spelling, units and exact scale for each field.",
        )


def _integer(value: object) -> bool:
    return type(value) is int and value.bit_length() <= 4096


def _field(token: str, value: int, scale: Scale) -> None:
    _require(type(scale) is tuple and len(scale) == 3 and all(map(_integer, scale)))
    multiplier, offset, divisor = scale
    _require(multiplier != 0 and divisor > 0 and _integer(value))
    _require(type(token) is str and 1 <= len(token) <= 640 and _DECIMAL.fullmatch(token) is not None)
    whole, _, fraction = token.partition(".")
    # Joining before conversion retains the minus sign for values between -1 and 0.
    numerator = int(whole + fraction)
    _require(numerator * multiplier == (value * divisor - offset) * 10 ** len(fraction))


def verify(rows: Iterable[Row], rules: Rules) -> None:
    """Require (token × multiplier + offset) / divisor == value in every cell.

    Rules give the frozen occurrence order and per-field integer coefficients.
    The calling study must establish the authority of the rules and raw tokens.
    A successful check consumes the entire stream. Reader errors propagate.
    """
    _require(type(rules) is tuple and 1 <= len(rules) <= 1025)
    seen: set[str] = set()
    reader = iter(rows)
    width = 0
    for rule in rules:
        _require(type(rule) is tuple and len(rule) == 2)
        key, scales = rule
        _require(type(key) is str and 1 <= len(key) <= 128 and bool(key.strip()) and key not in seen)
        seen.add(key)
        _require(type(scales) is tuple and 1 <= len(scales) <= 64)
        width = width or len(scales)
        _require(len(scales) == width)
        row = next(reader, None)
        if type(row) is not tuple or len(row) != 3:
            raise ValidationError("Missing or malformed report.", code="conversion_invalid")
        name, tokens, values = row
        _require(type(name) is str and name == key)
        _require(type(tokens) is tuple and type(values) is tuple and len(tokens) == len(values) == width)
        for token, value, scale in zip(tokens, values, scales, strict=True):
            _field(token, value, scale)
    end = object()
    _require(next(reader, end) is end)
