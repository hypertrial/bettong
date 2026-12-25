"""Exact linear systems, some unknowns whole: find a solution or a refutation, and check either with Fractions.

Finding may use Z3. Checking neither imports Z3 nor trusts anything from finding.

A refutation is JSON values, and each of its nodes is exactly one of:
- {"combine": [[i, "m"], ...]}: row numbers i, strictly increasing, and positive rationals m, such that the sum
  of m times row i has every coefficient 0 and a negative bound. That reads 0 <= a negative number.
- {"split": [v, "c"], "low": node, "high": node}: v is a whole unknown and c a whole number. low adds the row
  x[v] <= c, and high adds -x[v] <= -c-1. Added rows are numbered after the system's own, from the root down.
"""

import math
import sys
import time
from bisect import insort
from collections import deque
from collections.abc import Mapping
from dataclasses import dataclass
from fractions import Fraction
from itertools import pairwise
from typing import Any

from bettong.errors import BettongError, ValidationError
from bettong.exact import format_rational, parse_rational
from bettong.solver import _MAX_TIMEOUT_SECONDS, Verdict, _z3, check_timeout


@dataclass(frozen=True)
class Row:
    """The inequality sum(coefficient * x[variable]) <= bound.

    coefficients are (variable, non-zero coefficient) pairs with strictly increasing variables, or empty.
    System checks this, not Row.
    """

    coefficients: tuple[tuple[int, Fraction], ...]
    bound: Fraction


@dataclass(frozen=True)
class System:
    """The unknowns x[0] to x[size-1], the rows they must satisfy, and those that must be whole numbers.

    Raises ValidationError (system_invalid) for an unknown outside 0 to size-1, coefficients that are unsorted,
    repeated or zero, a coefficient or bound that is not a Fraction, or a value of another wrong type.
    """

    size: int
    rows: tuple[Row, ...]
    whole: frozenset[int] = frozenset()

    def __post_init__(self) -> None:
        def unknown(value: object) -> bool:
            return type(value) is int and 0 <= value < self.size

        def valid(row: object) -> bool:
            if not (
                isinstance(row, Row) and isinstance(row.bound, Fraction) and type(row.coefficients) is tuple
            ):
                return False
            terms = row.coefficients
            return all(
                type(term) is tuple
                and len(term) == 2
                and unknown(term[0])
                and isinstance(term[1], Fraction)
                and term[1] != 0
                for term in terms
            ) and all(first[0] < second[0] for first, second in pairwise(terms))

        if not (
            type(self.size) is int
            and self.size >= 0
            and type(self.rows) is tuple
            and all(map(valid, self.rows))
            and type(self.whole) is frozenset
            and all(map(unknown, self.whole))
        ):
            raise ValidationError(
                "not a linear system over exact rationals",
                code="system_invalid",
                next_action="Build each row with row(), and number the unknowns from 0 to size-1.",
            )


@dataclass(frozen=True)
class Found:
    """What find decided.

    point holds the text of every unknown for SAT, refutation is the proof for UNSAT, and detail says why
    UNKNOWN or TIMEOUT decided nothing: "too_many_splits", "number_too_long", "solver_gave_up" or "timeout".
    """

    verdict: Verdict
    point: tuple[str, ...] | None
    refutation: dict[str, Any] | None
    detail: str


def row(coefficients: Mapping[int, Fraction], bound: Fraction) -> Row:
    """Return the Row of coefficients by variable, sorted and without zeros. System checks its values."""
    return Row(tuple(sorted((v, a) for v, a in coefficients.items() if a != 0)), bound)


def _branches(variable: int, cut: Fraction) -> tuple[Row, Row]:
    """Return the rows x[variable] <= cut and x[variable] >= cut + 1."""
    return Row(((variable, Fraction(1)),), cut), Row(((variable, Fraction(-1)),), -cut - 1)


# Checking: everything from here to find is what a verdict rests on.


def _number(text: object) -> Fraction | None:
    """Return the value of canonical rational text, or None for anything else."""
    if type(text) is not str:
        return None
    try:
        value = parse_rational(text)
        return value if format_rational(value) == text else None
    except ValidationError:
        return None


def check_point(system: System, point: object) -> bool:
    """Return True when point, a list or tuple of the canonical text of every unknown, solves system.

    Anything else gives False. No errors and no side effects.
    """
    # The exact types: a subclass can misreport itself. isinstance only tells mypy what that leaves.
    if type(point) not in (list, tuple) or not isinstance(point, list | tuple) or len(point) != system.size:
        return False
    values = [value for value in map(_number, point) if value is not None]
    return (
        len(values) == system.size
        and all(sum(a * values[v] for v, a in row.coefficients) <= row.bound for row in system.rows)
        and all(values[v].denominator == 1 for v in system.whole)
    )


def _contradiction(rows: tuple[Row, ...], terms: object) -> bool:
    """Return True when terms combine rows into 0 <= a negative number."""
    if type(terms) is not list:
        return False
    coefficients: dict[int, Fraction] = {}
    bound, previous = Fraction(), -1
    for term in terms:
        if type(term) is not list or len(term) != 2:
            return False
        index, multiplier = term[0], _number(term[1])
        if type(index) is not int or not previous < index < len(rows):
            return False
        if multiplier is None or multiplier <= 0:
            return False
        previous = index
        bound += multiplier * rows[index].bound
        for v, a in rows[index].coefficients:
            coefficients[v] = coefficients.get(v, Fraction()) + multiplier * a
    return bound < 0 and not any(coefficients.values())


def check_refutation(system: System, refutation: object, *, max_splits: int = 1000) -> bool:
    """Return True when refutation, in the module's format, proves that system has no solution.

    Anything else, and a tree of more than max_splits splits, gives False. No errors and no side effects.
    """
    splits = 0
    pending: list[tuple[object, tuple[Row, ...]]] = [(refutation, ())]  # a stack: trees can be deep
    while pending:
        node, added = pending.pop()
        # A key of another type runs its own code when compared, and could raise.
        if type(node) is not dict or any(type(key) is not str for key in node):
            return False
        if node.keys() == {"combine"}:
            if not _contradiction(system.rows + added, node["combine"]):
                return False
        elif node.keys() == {"split", "low", "high"}:
            splits += 1
            split = node["split"]
            if splits > max_splits or type(split) is not list or len(split) != 2:
                return False
            variable, cut = split[0], _number(split[1])
            if type(variable) is not int or variable not in system.whole:
                return False
            if cut is None or cut.denominator != 1:
                return False
            low, high = _branches(variable, cut)
            pending += [(node["low"], (*added, low)), (node["high"], (*added, high))]
        else:
            return False
    return True


# Finding.


class _Undecided(Exception):
    """Ends a search that decides nothing."""

    def __init__(self, verdict: Verdict, detail: str) -> None:
        super().__init__(detail)
        self.verdict, self.detail = verdict, detail


def _stopped(reason: str) -> _Undecided:
    """Return how a search ends when Z3 gives no answer, for the reason it gave."""
    if "timeout" in reason or "canceled" in reason:
        return _Undecided(Verdict.TIMEOUT, "timeout")
    return _Undecided(Verdict.UNKNOWN, "solver_gave_up")


def _uncertified() -> BettongError:
    return BettongError(
        "the solver's answer does not pass its own check",
        code="certificate_invalid",
        next_action="Report this as a Bettong defect, with the system that caused it.",
    )


def _write(value: Fraction) -> str:
    """Return value as text. Raises ValidationError (invalid_rational) when it is too long to read back."""
    text = format_rational(value)
    parse_rational(text)
    return text


def _from_bounds(rows: tuple[Row, ...]) -> list[tuple[int, Fraction]] | None:
    """Return (row, multiplier) pairs that contradict one row with the bounds of one-unknown rows, or None."""
    upper: dict[int, tuple[Fraction, int, Fraction]] = {}  # unknown: tightest limit, its row, coefficient
    lower: dict[int, tuple[Fraction, int, Fraction]] = {}
    for index, row in enumerate(rows):
        if len(row.coefficients) == 1:
            v, a = row.coefficients[0]
            limit, side = row.bound / a, upper if a > 0 else lower
            if v not in side or (limit < side[v][0] if a > 0 else limit > side[v][0]):
                side[v] = limit, index, a
    # One-unknown rows first, so that crossed bounds give a combination of two rows.
    for index, row in sorted(enumerate(rows), key=lambda item: len(item[1].coefficients) != 1):
        if all(v in (lower if a > 0 else upper) for v, a in row.coefficients):
            used = [(a, *(lower if a > 0 else upper)[v]) for v, a in row.coefficients]
            if sum(a * limit for a, limit, _, _ in used) > row.bound:  # even the smallest left side
                return sorted([(index, Fraction(1)), *((other, -a / b) for a, _, other, b in used)])
    return None


def _solve(
    z3: Any, context: Any, constraints: list[Any], unknowns: list[Any], deadline: float
) -> list[Fraction] | None:
    """Return values of unknowns that satisfy the linear real constraints, or None when there are none."""
    left = deadline - time.monotonic()
    if left <= 0:
        raise _Undecided(Verdict.TIMEOUT, "timeout")
    solver = z3.SolverFor("QF_LRA", ctx=context)
    solver.set("timeout", math.ceil(left * 1000))
    solver.add(constraints)
    answer = solver.check()
    if answer == z3.unsat:
        return None
    if answer != z3.sat:
        raise _stopped(solver.reason_unknown())
    model = solver.model()
    return [parse_rational(model.eval(x, model_completion=True).as_string()) for x in unknowns]


def _constraint(z3: Any, context: Any, row: Row, xs: list[Any]) -> Any:
    """Return the Z3 term of a row that has coefficients."""
    left = z3.Sum([z3.RealVal(_write(a), context) * xs[v] for v, a in row.coefficients])
    return left <= z3.RealVal(_write(row.bound), context)


def _multipliers(z3: Any, context: Any, rows: tuple[Row, ...], deadline: float) -> list[tuple[int, Fraction]]:
    """Return (row, multiplier) pairs that contradict rows which have no solution together (Farkas)."""
    # shortcut: sought over every row at once; narrow to an unsat core if large systems are slow.
    ys = [z3.Real(f"y{index}", context) for index in range(len(rows))]
    columns: dict[int, list[Any]] = {}
    for y, row in zip(ys, rows, strict=True):
        for v, a in row.coefficients:
            columns.setdefault(v, []).append(z3.RealVal(_write(a), context) * y)
    total = z3.Sum([z3.RealVal(_write(row.bound), context) * y for y, row in zip(ys, rows, strict=True)])
    constraints = [y >= 0 for y in ys] + [z3.Sum(column) == 0 for column in columns.values()]
    values = _solve(z3, context, [*constraints, total == -1], ys, deadline)
    if values is None:
        raise _uncertified()
    return [(index, value) for index, value in enumerate(values) if value > 0]


def _search(
    system: System, deadline: float, max_splits: int
) -> tuple[tuple[str, ...] | None, dict[str, Any] | None]:
    """Return (point, None) or (None, refutation) by branch and bound.

    The deepest open node is taken first, the newest and so the low side first. That alone can follow an endless
    branch past a solution close to the root, so while the deepest is more than three splits per whole unknown
    down, every other node is the shallowest, the longest waiting. Bounded searches rarely get that deep.
    """
    z3 = context = None
    xs: list[Any] = []
    base: list[Any] = []
    root: dict[str, Any] = {}
    # Each entry: the node to fill, the rows of its path and their Z3 terms.
    pending: deque[tuple[dict[str, Any], tuple[Row, ...], tuple[Any, ...]]] = deque([(root, (), ())])
    splits, deepest = 0, True
    while pending:
        if time.monotonic() >= deadline:
            raise _Undecided(Verdict.TIMEOUT, "timeout")
        deepest = not deepest or len(pending[-1][1]) <= 3 * len(system.whole)
        node, added, terms = pending.pop() if deepest else pending.popleft()
        rows = system.rows + added
        combination = _from_bounds(rows)
        if combination is None:
            if z3 is None:
                z3, context = _z3()
                xs = [z3.Real(f"x{v}", context) for v in range(system.size)]
                # An empty row left by _from_bounds always holds.
                base = [_constraint(z3, context, row, xs) for row in system.rows if row.coefficients]
            values = _solve(z3, context, [*base, *terms], xs, deadline)
            if values is None:
                combination = _multipliers(z3, context, rows, deadline)
            else:
                fractional = [v for v in sorted(system.whole) if values[v].denominator != 1]
                if not fractional:
                    return tuple(map(_write, values)), None
                splits += 1
                if splits > max_splits:
                    raise _Undecided(Verdict.UNKNOWN, "too_many_splits")
                # The value nearest a whole number; min keeps the lowest unknown on a tie.
                variable = min(fractional, key=lambda v: abs(values[v] - round(values[v])))
                cut = Fraction(math.floor(values[variable]))
                node.update(split=[variable, _write(cut)], low={}, high={})
                low, high = _branches(variable, cut)
                for child, branch in (("high", high), ("low", low)):  # the later of two equals is deeper
                    term = _constraint(z3, context, branch, xs)
                    entry = (node[child], (*added, branch), (*terms, term))
                    insort(pending, entry, key=lambda open_node: len(open_node[1]))  # ordered by depth
                continue
        node["combine"] = [[index, _write(multiplier)] for index, multiplier in combination]
    return None, root


def find(system: System, *, timeout_seconds: float, max_splits: int = 1000) -> Found:
    """Return a solution of system, a refutation of it, or why neither was found.

    Params: timeout_seconds limits the whole search; max_splits limits its splits on whole unknowns, in total.
    A system that the bounds of its one-unknown rows refute, at every node, needs no Z3.

    Returns Found with SAT, UNSAT, UNKNOWN (too_many_splits; number_too_long: a number too long to write;
    solver_gave_up: Z3 failed, or gave up for a reason other than time) or TIMEOUT. Every point and refutation has passed check_point or check_refutation. The same input gives the
    same result with one version of Z3.

    Raises ValidationError (invalid_timeout), PreconditionError (solver_missing) when Z3 is needed and unusable,
    and BettongError (certificate_invalid: a result failed its check, which is a defect).

    Side effect: when Z3 is used, resets its global parameters to their defaults, in the whole process.
    """
    check_timeout(timeout_seconds)
    deadline = time.monotonic() + min(timeout_seconds, _MAX_TIMEOUT_SECONDS)
    try:
        point, refutation = _search(system, deadline, max_splits)
    except _Undecided as stop:
        return Found(stop.verdict, None, None, stop.detail)
    except ValidationError as error:
        if error.code != "invalid_rational":
            raise
        return Found(Verdict.UNKNOWN, None, None, "number_too_long")
    except Exception as error:  # Z3 can fail while building terms too, not only while solving
        z3 = sys.modules.get("z3")
        if z3 is None or not isinstance(error, z3.Z3Exception):
            raise
        failed = _stopped(str(error))
        return Found(failed.verdict, None, None, failed.detail)
    if point is None:
        if not check_refutation(system, refutation, max_splits=max_splits):
            raise _uncertified()
        return Found(Verdict.UNSAT, None, refutation, "")
    if not check_point(system, point):
        raise _uncertified()
    return Found(Verdict.SAT, point, None, "")
