"""Independent certificates for the bounded 24-hour streaming profile."""

from fractions import Fraction
from typing import Any

from bettong.canonical import canonical_json_bytes
from bettong.exact import format_rational
from bettong.linear import (
    Equation,
    Extreme,
    Problem,
    Row,
    Value,
    _from_bounds,
    _system,
    check_answer,
)
from bettong.stream_reference import _number, reference


def questions(
    unit: str,
    mean: str,
    maximum: str,
    hours: tuple[tuple[str, str, str], ...],
    claim: str,
    expected: bytes,
) -> tuple[bytes, ...]:
    """Build checked Lean questions for a decisive exact-hourly decision.

    The result includes the ordinary question and, for UNSAT, the wider one.
    Inputs are independently validated against the bounded reference first.
    """
    if (
        type(hours) is not tuple
        or len(hours) != 24
        or any(type(row) is not tuple or len(row) != 3 or row[0] != f"{i:02d}" for i, row in enumerate(hours))
    ):
        raise ValueError("expected exactly 24 ordered hourly keys")
    if claim not in ("daily-max", "daily-mean") or type(expected) is not bytes:
        raise ValueError("invalid claim or decision")
    actual = reference(unit, mean, maximum, hours)[claim == "daily-mean"]
    if actual != expected:
        raise ValueError("decision does not match independent reference")
    fields = actual.decode("utf-8").rstrip("\n").split("\t")
    if fields[2] not in ("SAT", "UNSAT"):
        raise ValueError("decision is not decisive")
    centres = [
        Fraction(value, 20)
        for _, text, flag in hours
        if flag in ("E", "V") and (value := _number(text)) is not None
    ]
    published = _number(mean if claim == "daily-mean" else maximum)
    if not centres or published is None:
        raise ValueError("missing selected or published value")
    p = Fraction(published, 20)
    output = []
    for radius, verdict in [(1, fields[2])] + (
        [(2, "SAT" if fields[6] == "fits" else "UNSAT")] if fields[2] == "UNSAT" else []
    ):
        r = Fraction(radius, 20)
        n = len(centres)
        values = tuple(Value(x - r, x + r, False) for x in (*centres, p))
        if claim == "daily-mean":
            equation = Equation(
                "=", tuple((i, Fraction(1)) for i in range(n)) + ((n, Fraction(-n)),), (), Fraction(0)
            )
            problem = Problem(values, (), (equation,))
        else:
            equation = Equation("=", ((n, Fraction(-1)),), ((0, Fraction(1)),), Fraction(0))
            problem = Problem(values, (Extreme("max", tuple(range(n))),), (equation,))
        if verdict == "SAT":
            if claim == "daily-mean":
                average = sum(centres, Fraction()) / n
                target = max(average - r, p - r)
                point = [x + target - average for x in centres] + [target]
            else:
                target = max(max(centres) - r, p - r)
                attaining = max(range(n), key=lambda i: centres[i])
                point = [min(x + r, target) for x in centres]
                point[attaining] = target
                point.append(target)
            certificate: dict[str, Any] = {"point": [format_rational(x) for x in point]}
        else:
            cases = []
            for choice in range(n) if claim == "daily-max" else (None,):
                system = _system(problem, (choice,) if choice is not None else ())
                combination = _from_bounds(system.rows)
                if combination is None and choice is not None:
                    # A different member's lower bound can force the chosen maximum
                    # above the published upper bound, using the max-choice row.
                    member = max(range(n), key=lambda i: centres[i])

                    def row_index(
                        coefficients: tuple[tuple[int, Fraction], ...],
                        bound: Fraction,
                        rows: tuple[Row, ...] = system.rows,
                    ) -> int:
                        return next(
                            i
                            for i, row in enumerate(rows)
                            if row.coefficients == coefficients and row.bound == bound
                        )

                    one = Fraction(1)
                    terms = [
                        row_index(((member, -one),), -(centres[member] - r)),
                        row_index(((n, one),), p + r),
                        row_index(tuple(sorted(((choice, one), (n, -one)))), Fraction()),
                    ]
                    if member != choice:
                        terms.append(row_index(tuple(sorted(((member, one), (choice, -one)))), Fraction()))
                    combination = [(i, one) for i in sorted(terms)]
                if combination is None:
                    raise ValueError("could not construct refutation")
                cases.append({"combine": [[i, format_rational(m)] for i, m in combination]})
            certificate = {"cases": cases}
        if not check_answer(problem, verdict, certificate):
            raise ValueError("constructed certificate failed independent check")

        def text(x: Fraction | None) -> str | None:
            return None if x is None else format_rational(x)

        payload = {
            "problem": {
                "values": [(text(v.low), text(v.high), v.whole) for v in problem.values],
                "extremes": [(e.kind, e.members) for e in problem.extremes],
                "equations": [
                    (
                        q.relation,
                        [(i, text(a)) for i, a in q.values],
                        [(i, text(a)) for i, a in q.extremes],
                        text(q.constant),
                    )
                    for q in problem.equations
                ],
            },
            "verdict": verdict,
            "certificate": certificate,
            "max_cases": 1000,
            "max_splits": 1000,
        }
        output.append(canonical_json_bytes(payload))
    return tuple(output)
