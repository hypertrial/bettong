"""Independent, bounded reference for the restricted streaming claims.

The input iterable must contain one unit's rows in source order.  This module
keeps only aggregate endpoints and shape state, including for a long series.
"""

import re
from collections.abc import Iterable

_NUMBER = re.compile(r"-?[0-9]{1,16}\.[0-9]\Z", re.ASCII)
_UNIT = re.compile(r"[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)?\Z", re.ASCII)


def _cell(value: str) -> None:
    if not isinstance(value, str) or len(value.encode("utf-8")) > 128:
        raise ValueError("invalid text cell")


def _number(value: str) -> int | None:
    _cell(value)
    if value in ("", "-999"):
        return None
    if not _NUMBER.fullmatch(value):
        raise ValueError("outside_numeric_profile")
    negative = value.startswith("-")
    digits = value[1:] if negative else value
    magnitude = int(digits[:-2]) * 20 + int(digits[-1]) * 2
    return -magnitude if negative else magnitude


def reference(
    unit: str,
    mean: str,
    maximum: str,
    hours: Iterable[tuple[str, str, str]],
    *,
    profile: str = "hourly",
) -> tuple[bytes, bytes]:
    """Return the max and mean decision records, including terminating LF.

    Numeric quantities are scaled by 20 so both ordinary and wider closed
    intervals have integer endpoints. Invalid inputs raise ValueError.
    """
    if profile not in ("hourly", "series"):
        raise ValueError("unsupported profile")
    _cell(unit)
    if not _UNIT.fullmatch(unit) or any(p in (".", "..") for p in unit.split("/")):
        raise ValueError("invalid unit")
    published = (_number(maximum), _number(mean))
    rows = count = total = 0
    max_value: int | None = None
    previous: str | None = None
    missing_key = repeated = wrong = present = gaps = missing_flag = unknown = False
    for hour, text, flag in hours:
        for cell in (hour, text, flag):
            _cell(cell)
        if profile == "series":
            if rows >= 10**12 or hour != f"{rows:012d}":
                raise ValueError("rows_unordered")
        else:
            if previous is not None and hour < previous:
                raise ValueError("rows_unordered")
            missing_key |= not hour
            repeated |= previous is not None and hour == previous
            wrong |= rows >= 24 or hour != f"{rows:02d}"
        previous = hour
        rows += 1
        value = _number(text)
        present |= value is not None
        gaps |= value is None or flag == ""
        missing_flag |= flag == ""
        unknown |= flag not in ("", "I", "C", "M", "V", "E")
        if flag in ("V", "E") and value is not None:
            count += 1
            total += value
            max_value = value if max_value is None else max(max_value, value)

    def decide(claim: str, p: int | None, is_mean: bool) -> bytes:
        if not rows:
            reason = "no_records"
        elif missing_key:
            reason = "missing_key"
        elif repeated:
            reason = "repeated_key"
        elif wrong or (profile == "hourly" and rows != 24):
            reason = "unexpected_records"
        elif p is None or missing_flag:
            reason = "missing_value"
        elif unknown:
            reason = "unlisted_code"
        elif not count:
            reason = "nothing_selected"
        else:
            reason = ""
        if reason:
            verdict = "UNAVAILABLE" if p is None or not present else "UNKNOWN"
            fields = (verdict, reason, "undecided", reason, "", "", "", "")
        else:
            assert p is not None and max_value is not None

            def intersects(radius: int) -> bool:
                if is_mean:
                    low, high = total - count * radius, total + count * radius
                    pub_low, pub_high = (p - radius) * count, (p + radius) * count
                else:
                    low, high = max_value - radius, max_value + radius
                    pub_low, pub_high = p - radius, p + radius
                return max(low, pub_low) <= min(high, pub_high)

            if intersects(1):
                verdict, reading, wider, review = "SAT", "fits", "", ""
            elif intersects(2):
                verdict, reading, wider, review = "UNSAT", "fails", "fits", "fits_wider"
            else:
                verdict, reading, wider, review = "UNSAT", "fails", "fails", ""
            if gaps:
                review = f"{review},with_gaps" if review else "with_gaps"
            fields = (verdict, "", reading, "", wider, "", review, "")
        return ("\t".join((unit, claim, *fields)) + "\n").encode("utf-8")

    return decide("daily-max", published[0], False), decide("daily-mean", published[1], True)
