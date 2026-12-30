"""Exact linear systems, some unknowns whole: find a solution or a refutation, and check either with Fractions.

Finding may use Z3. Checking neither imports Z3 nor trusts anything from finding.

A System is inequalities only. A Problem also has maxima and minima of its values, and equations; it falls into
cases, each a System: one for every way to choose the member that attains each extreme, in itertools.product
order. Its certificate is JSON values: {"point": ["..."]}, the value of every unknown, for SAT, and
{"cases": [node, ...]}, one refutation for every case in that order, for UNSAT.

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
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from fractions import Fraction
from functools import cache, cached_property, lru_cache, partial
from itertools import pairwise, product
from typing import Any

from bettong.errors import BettongError, ValidationError
from bettong.exact import _MAX_CHARS, format_rational, parse_rational
from bettong.solver import _MAX_TIMEOUT_SECONDS, Verdict, _z3, check_timeout

# Rows made here hold these very objects, so that "is" can spare an arithmetic step. Other equal numbers only miss it.
_ZERO, _ONE, _MINUS = Fraction(), Fraction(1), Fraction(-1)
# A text this short is read and written under any digit limit the interpreter allows, so it is safe to remember.
_SHORT = 100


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


@dataclass(frozen=True)
class Value:
    """One unknown true value: its limits, None where it has none, and whether it is a whole number."""

    low: Fraction | None
    high: Fraction | None
    whole: bool


@dataclass(frozen=True)
class Extreme:
    """The largest (kind "max") or smallest ("min") of the values that members number."""

    kind: str
    members: tuple[int, ...]


@dataclass(frozen=True)
class Equation:
    """sum(a * value i) + sum(b * extreme j) + constant RELATION 0, the relation "=", "<=" or ">=".

    values holds the (i, a) pairs and extremes the (j, b) pairs. A number may appear twice, and a factor may be 0.
    """

    relation: str
    values: tuple[tuple[int, Fraction], ...]
    extremes: tuple[tuple[int, Fraction], ...]
    constant: Fraction


@dataclass(frozen=True)
class Problem:
    """Values, extremes of them, and the equations over both.

    It fits when there are true values, each inside its limits and whole where required, such that every equation
    holds with each extreme replaced by the actual maximum or minimum of its members.

    Raises ValidationError (system_invalid) for a number out of range, an unknown kind or relation, an extreme
    with no member or a repeated one, a limit, factor or constant that is not a Fraction, or a value of another
    wrong type. A low limit above the high one is allowed.
    """

    values: tuple[Value, ...]
    extremes: tuple[Extreme, ...]
    equations: tuple[Equation, ...]

    def __post_init__(self) -> None:
        def numbered(number: object, size: int) -> bool:
            return type(number) is int and 0 <= number < size

        def pairs(terms: object, size: int) -> bool:
            return type(terms) is tuple and all(
                type(term) is tuple
                and len(term) == 2
                and numbered(term[0], size)
                and isinstance(term[1], Fraction)
                for term in terms
            )

        def limit(number: object) -> bool:
            return number is None or isinstance(number, Fraction)

        if not (
            type(self.values) is tuple
            and type(self.extremes) is tuple
            and type(self.equations) is tuple
            and all(
                isinstance(v, Value) and limit(v.low) and limit(v.high) and type(v.whole) is bool
                for v in self.values
            )
            and all(
                isinstance(e, Extreme)
                and e.kind in ("max", "min")
                and type(e.members) is tuple
                and e.members
                and all(numbered(member, len(self.values)) for member in e.members)
                and len(set(e.members)) == len(e.members)
                for e in self.extremes
            )
            and all(
                isinstance(q, Equation)
                and q.relation in ("=", "<=", ">=")
                and pairs(q.values, len(self.values))
                and pairs(q.extremes, len(self.extremes))
                and isinstance(q.constant, Fraction)
                for q in self.equations
            )
        ):
            raise ValidationError(
                "not a problem over exact rationals",
                code="system_invalid",
                next_action="Number values and extremes from 0, and give every number as a Fraction.",
            )

    @cached_property
    def _numbers_in(self) -> list[Fraction]:
        numbers = [n for value in self.values for n in (value.low, value.high) if n is not None]
        for equation in self.equations:
            numbers += [factor for _, factor in (*equation.values, *equation.extremes)]
            numbers.append(equation.constant)
        return numbers

    @cached_property
    def _weight(self) -> int:
        """What one pass over the numbers costs: one for each, and one more for every 256 bits of it."""
        return sum(
            1 + (n.numerator.bit_length() + n.denominator.bit_length()) // 256 for n in self._numbers_in
        )

    @cached_property
    def _writable(self) -> bool:
        """True when every number has a text of at most 1000 characters. Worked out once."""
        try:
            return all(
                # Under 1600 bits each, the two take fewer than 1000 characters: no need to write them.
                max(number.numerator.bit_length(), number.denominator.bit_length()) < 1600
                or len(format_rational(number)) <= _MAX_CHARS
                for number in self._numbers_in
            )
        except ValidationError:  # more digits than the interpreter writes
            return False

    @cached_property
    def _layout(self) -> "_Layout":
        """Where the rows of every case stand, and those that all cases share. Worked out once."""
        base: list[Row | None] = []
        bound_at: dict[tuple[int, int], int] = {}  # value and side, -1 low and 1 high: the row
        for number, value in enumerate(self.values):
            for side, limit in ((-1, value.low), (1, value.high)):
                if limit is not None:
                    bound_at[number, side] = len(base)
                    base.append(Row(((number, _MINUS if side < 0 else _ONE),), -limit if side < 0 else limit))
        chosen_at: list[int] = []  # the first row of each extreme
        of_choice: dict[int, tuple[int, int]] = {}  # row: its extreme, and which of the others
        for j, extreme in enumerate(self.extremes):
            chosen_at.append(len(base))
            for k in range(len(extreme.members) - 1):
                of_choice[len(base)] = j, k
                base.append(None)
        of_equation: dict[
            int, tuple[int, int]
        ] = {}  # row: its equation, which has an extreme, and the first row
        for number, equation in enumerate(self.equations):
            if equation.extremes:
                first = len(base)
                for _ in range(2 if equation.relation == "=" else 1):
                    of_equation[len(base)] = number, first
                    base.append(None)
            else:
                base += _equation_rows(equation, ())
        positions = tuple({member: k for k, member in enumerate(e.members)} for e in self.extremes)
        whole = frozenset(number for number, value in enumerate(self.values) if value.whole)
        return _Layout(base, whole, bound_at, tuple(chosen_at), positions, of_choice, of_equation)


@dataclass(frozen=True)
class _Layout:
    base: list[Row | None]  # None where the choice of a case decides the row
    whole: frozenset[int]
    bound_at: dict[tuple[int, int], int]
    chosen_at: tuple[int, ...]
    positions: tuple[dict[int, int], ...]
    of_choice: dict[int, tuple[int, int]]
    of_equation: dict[int, tuple[int, int]]


@dataclass(frozen=True)
class Answer:
    """What solve_problem decided. certificate is None unless the verdict is SAT or UNSAT, and work is what
    check_answer counted for it.
    """

    verdict: Verdict
    certificate: dict[str, Any] | None
    detail: str
    work: int = 0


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
    return _remembered(text) if len(text) <= _SHORT else _read(text)


def _read(text: str) -> Fraction | None:
    try:
        value = parse_rational(text)
        return value if format_rational(value) == text else None
    except ValidationError:
        return None


_remembered = lru_cache(maxsize=4096)(_read)


def _numbers(point: object, size: int) -> list[Fraction] | None:
    """Return the values of a list or tuple of size canonical texts, or None for anything else."""
    # The exact types: a subclass can misreport itself. isinstance only tells mypy what that leaves.
    if type(point) not in (list, tuple) or not isinstance(point, list | tuple) or len(point) != size:
        return None
    values = [value for value in map(_number, point) if value is not None]
    return values if len(values) == size else None


def check_point(system: System, point: object) -> bool:
    """Return True when point, a list or tuple of the canonical text of every unknown, solves system.

    Anything else gives False. No errors and no side effects.
    """
    values = _numbers(point, system.size)
    return (
        values is not None
        and all(sum(a * values[v] for v, a in row.coefficients) <= row.bound for row in system.rows)
        and all(values[v].denominator == 1 for v in system.whole)
    )


def _add(total: tuple[int, int], numerator: int, denominator: int) -> tuple[int, int]:
    """Return total plus numerator/denominator, as a numerator over a common denominator that is not reduced."""
    have, below = total
    if below == denominator:
        return have + numerator, below
    common = math.lcm(below, denominator)
    return have * (common // below) + numerator * (common // denominator), common


def _cost(total: tuple[int, int]) -> int:
    """Return the units of work of a sum: more than in proportion to its length, as finding a common one costs."""
    bits = total[0].bit_length() + total[1].bit_length()
    return 1 + (bits >> 8) * (1 + (bits >> 13))


class _CaseRows:
    """The rows of _system(problem, choice), each made only when it is asked for."""

    def __init__(self, problem: Problem, choice: tuple[int, ...], work: list[int]) -> None:
        self.problem, self.choice, self.work = problem, choice, work
        self.base = problem._layout.base
        self.made: dict[int, Row] = {}

    def __len__(self) -> int:
        return len(self.base)

    def __getitem__(self, index: int) -> Row:
        found = self.base[index] or self.made.get(index)
        if found is None:
            self._make(index)
            found = self.made[index]
        return found

    def _make(self, index: int) -> None:
        layout = self.problem._layout
        if index in layout.of_choice:
            j, k = layout.of_choice[index]
            extreme, chosen = self.problem.extremes[j], self.choice[j]
            member = extreme.members[k if k < layout.positions[j][chosen] else k + 1]
            pair = (member, chosen) if extreme.kind == "max" else (chosen, member)
            self.made[index] = _at_most(*pair)
            self.work[0] -= 1
        else:
            number, first = layout.of_equation[index]
            equation = self.problem.equations[number]
            self.made.update(enumerate(_equation_rows(equation, self.choice), first))
            self.work[0] -= 3 * (len(equation.values) + len(equation.extremes))  # added, sorted and negated


_Rows = tuple[Row, ...] | _CaseRows
_Known = dict[int, tuple[list[Any], bool]]  # id of a combination: it, and whether it is a contradiction


def _contradiction(
    rows: _Rows, added: tuple[Row, ...], terms: object, work: list[int], known: _Known
) -> bool:
    """Return True when terms combine rows, and the added ones after them, into 0 <= a negative number.

    work holds the units left, and is counted down; False as well once none are left. known keeps the answers for
    combinations that only name rows which every case has: they are the same in every case.
    """
    if type(terms) is not list:
        return False
    if (before := known.get(id(terms))) is not None and before[0] is terms:
        work[0] -= 1
        return before[1]
    base = rows.base if isinstance(rows, _CaseRows) else None
    size, shared = len(rows), base is not None
    # Sums are kept as two whole numbers: exact as with Fraction, and only their signs and zeros are asked.
    coefficients: dict[int, tuple[int, int]] = {}
    bound, previous = (0, 1), -1
    for term in terms:
        if type(term) is not list or len(term) != 2:
            return False
        index, multiplier = term[0], _number(term[1])
        if type(index) is not int or not previous < index < size + len(added):
            return False
        if multiplier is None or multiplier.numerator <= 0:
            return False
        previous = index
        times, under = multiplier.numerator, multiplier.denominator
        if index < size:
            chosen = rows[index]
            shared = shared and base is not None and base[index] is not None
        else:
            chosen, shared = added[index - size], False
        bound = _add(bound, times * chosen.bound.numerator, under * chosen.bound.denominator)
        work[0] -= len(term[1]) // 64 + _cost(bound)  # reading the multiplier, and adding up the bound
        for v, a in chosen.coefficients:
            numerator, denominator = times * a.numerator, under * a.denominator
            total = coefficients.get(v)
            total = (numerator, denominator) if total is None else _add(total, numerator, denominator)
            coefficients[v] = total
            work[0] -= _cost(total)
        if work[0] < 0:
            return False
    found = bound[0] < 0 and not any(numerator for numerator, _ in coefficients.values())
    if shared:
        known[id(terms)] = terms, found
    return found


def _splits(
    rows: _Rows,
    whole: frozenset[int],
    refutation: object,
    max_splits: int,
    work: list[int],
    known: _Known,
) -> int | None:
    """Return the number of splits of a refutation of rows, or None when it is not one of at most max_splits."""
    splits = 0
    pending: list[tuple[object, tuple[Row, ...]]] = [(refutation, ())]  # a stack: trees can be deep
    while pending:
        node, added = pending.pop()
        work[0] -= 1
        # A key of another type runs its own code when compared, and could raise.
        if type(node) is not dict or any(type(key) is not str for key in node):
            return None
        if node.keys() == {"combine"}:
            if not _contradiction(rows, added, node["combine"], work, known):
                return None
        elif node.keys() == {"split", "low", "high"}:
            splits += 1
            split = node["split"]
            if splits > max_splits or type(split) is not list or len(split) != 2:
                return None
            variable, cut = split[0], _number(split[1])
            if type(variable) is not int or variable not in whole:
                return None
            if cut is None or cut.denominator != 1:
                return None
            low, high = _branches(variable, cut)
            pending += [(node["low"], (*added, low)), (node["high"], (*added, high))]
        else:
            return None
    return splits


def check_refutation(system: System, refutation: object, *, max_splits: int = 1000) -> bool:
    """Return True when refutation, in the module's format, proves that system has no solution.

    Anything else, and a tree of more than max_splits splits, gives False. No errors and no side effects.
    """
    return _splits(system.rows, system.whole, refutation, max_splits, [sys.maxsize], {}) is not None


def _case_count(problem: Problem) -> int:
    """Return the number of cases, without listing them: the product can be huge."""
    return math.prod(len(extreme.members) for extreme in problem.extremes)


def _like_terms(terms: list[tuple[int, Fraction]]) -> dict[int, Fraction]:
    """Return the factor of each value, those of a repeated one added together."""
    total: dict[int, Fraction] = {}
    for number, factor in terms:
        total[number] = total[number] + factor if number in total else factor
    return total


@lru_cache(maxsize=4096)
def _at_most(low: int, high: int) -> Row:
    """Return the row x[low] <= x[high], of two different unknowns."""
    return row({low: _ONE, high: _MINUS}, _ZERO)


def _equation_rows(equation: Equation, choice: tuple[int, ...]) -> tuple[Row, ...]:
    """Return the rows of an equation in the case in which choice[j] is the member that attains extreme j."""
    chosen_terms = [(choice[j], factor) for j, factor in equation.extremes]
    terms = _like_terms([*equation.values, *chosen_terms])
    rows = []
    if equation.relation != ">=":
        rows.append(row(terms, -equation.constant))
    if equation.relation != "<=":
        rows.append(row({number: -factor for number, factor in terms.items()}, equation.constant))
    return tuple(rows)


def _system(problem: Problem, choice: tuple[int, ...]) -> System:
    """Return the system of the case in which choice[j] is the member that attains extreme j."""
    every = _CaseRows(problem, choice, [sys.maxsize])
    rows = tuple(every[index] for index in range(len(every)))
    # Not through System(): these rows are made from a checked Problem, so its check of them cannot fail.
    system = object.__new__(System)
    system.__dict__.update(size=len(problem.values), rows=rows, whole=problem._layout.whole)
    return system


def _holds(problem: Problem, point: object) -> bool:
    """Return True when point gives every value, and with the actual extremes of those everything holds."""
    x = _numbers(point, len(problem.values))
    if x is None:
        return False
    extremes = [(max if e.kind == "max" else min)(x[m] for m in e.members) for e in problem.extremes]
    for t, value in zip(x, problem.values, strict=True):
        if (value.low is not None and t < value.low) or (value.high is not None and t > value.high):
            return False
        if value.whole and t.denominator != 1:
            return False
    for equation in problem.equations:
        left = equation.constant + sum(a * x[i] for i, a in equation.values)
        left += sum(b * extremes[j] for j, b in equation.extremes)
        if not {"=": left == 0, "<=": left <= 0, ">=": left >= 0}[equation.relation]:
            return False
    return True


def check_answer(
    problem: Problem,
    verdict: str,
    certificate: object,
    *,
    max_cases: int = 1000,
    max_splits: int = 1000,
    work: list[int] | None = None,
) -> bool:
    """Return True when certificate, in the module's format, proves verdict, "SAT" or "UNSAT", for problem.

    max_splits is over all the cases together. work, when given, holds one number: the units of work the check may
    take, which it counts down; a certificate that needs more gives False. Anything else gives False, as do a
    problem with a number of more than 1000 characters and, for UNSAT, more than max_cases cases. No errors and no
    side effects but on work.
    """
    if type(certificate) is not dict or any(type(key) is not str for key in certificate):
        return False
    if not problem._writable:
        return False
    work = [sys.maxsize] if work is None else work
    if verdict == Verdict.SAT:
        if certificate.keys() != {"point"}:
            return False
        point = certificate["point"]
        texts = point if type(point) in (list, tuple) else ()
        longest = max((len(text) for text in texts if type(text) is str), default=0)
        work[0] -= problem._weight * (1 + min(longest, _MAX_CHARS) // 64)
        return work[0] >= 0 and _holds(problem, point)
    if verdict != Verdict.UNSAT or certificate.keys() != {"cases"}:
        return False
    trees, count = certificate["cases"], _case_count(problem)
    # The counts are compared before any case is listed, so a huge product costs nothing.
    if type(trees) is not list or count > max_cases or len(trees) != count:
        return False
    left = max_splits
    known: _Known = {}
    for choice, tree in zip(product(*(e.members for e in problem.extremes)), trees, strict=True):
        work[0] -= 1 + len(choice)
        used = _splits(_CaseRows(problem, choice, work), problem._layout.whole, tree, left, work, known)
        if used is None or work[0] < 0:
            return False
        left -= used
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
    if len(text) > _SHORT:
        parse_rational(text)
    return text


def _times(a: Fraction, b: Fraction) -> Fraction:
    """Return a * b, without multiplying by 1 or -1."""
    return b if a is _ONE else -b if a is _MINUS else a * b


def _from_bounds(rows: tuple[Row, ...]) -> list[tuple[int, Fraction]] | None:
    """Return (row, multiplier) pairs that contradict one row with the bounds of one-unknown rows, or None."""
    upper: dict[int, tuple[Fraction, int, Fraction]] = {}  # unknown: tightest limit, its row, coefficient
    lower: dict[int, tuple[Fraction, int, Fraction]] = {}
    ones, others = [], []
    for index, row in enumerate(rows):
        if len(row.coefficients) != 1:
            others.append((index, row))
            continue
        ones.append((index, row))
        v, a = row.coefficients[0]
        limit = row.bound if a is _ONE else -row.bound if a is _MINUS else row.bound / a
        rising = a.numerator > 0
        side = upper if rising else lower
        if v not in side or (limit < side[v][0] if rising else limit > side[v][0]):
            side[v] = limit, index, a
    # One-unknown rows first, so that crossed bounds give a combination of two rows. Unless the tightest bounds of
    # some unknown cross, none of them can contradict: its own limit is no tighter than the tightest.
    crossed = any(v in upper and lower[v][0] > upper[v][0] for v in lower)
    for index, row in ones + others if crossed else others:
        terms = row.coefficients
        if len(terms) == 2 and row.bound is _ZERO:
            (x, a), (y, b) = terms if terms[0][1] is _ONE else terms[::-1]
            if a is _ONE and b is _MINUS:  # x - y <= 0 is contradicted only when x is surely above y
                if x not in lower or y not in upper or not lower[x][0] > upper[y][0]:
                    continue
        if all(v in (lower if a.numerator > 0 else upper) for v, a in terms):
            used = [(a, *(lower if a.numerator > 0 else upper)[v]) for v, a in terms]
            parts = [_times(a, limit) for a, limit, _, _ in used]
            if (sum(parts[1:], parts[0]) if parts else 0) > row.bound:  # even the smallest left side
                return sorted([(index, _ONE), *((other, -a / b) for a, _, other, b in used)])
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
    system: System, deadline: float, max_splits: int, load: Callable[[], tuple[Any, Any]]
) -> tuple[tuple[str, ...] | None, dict[str, Any] | None, int]:
    """Return (point, None, splits) or (None, refutation, splits) by branch and bound. load gives Z3.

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
                z3, context = load()
                xs = [z3.Real(f"x{v}", context) for v in range(system.size)]
                # An empty row left by _from_bounds always holds.
                base = [_constraint(z3, context, row, xs) for row in system.rows if row.coefficients]
            values = _solve(z3, context, [*base, *terms], xs, deadline)
            if values is None:
                combination = _multipliers(z3, context, rows, deadline)
            else:
                fractional = [v for v in sorted(system.whole) if values[v].denominator != 1]
                if not fractional:
                    return tuple(map(_write, values)), None, splits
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
    return None, root, splits


def _attempt[T](search: Callable[[], T]) -> T | _Undecided:
    """Return search(), or how it ended without an answer."""
    try:
        return search()
    except _Undecided as stop:
        return stop
    except ValidationError as error:
        if error.code != "invalid_rational":
            raise
        return _Undecided(Verdict.UNKNOWN, "number_too_long")
    except Exception as error:  # Z3 can fail while building terms too, not only while solving
        z3 = sys.modules.get("z3")
        if z3 is None or not isinstance(error, z3.Z3Exception):
            raise
        return _stopped(str(error))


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
    outcome = _attempt(lambda: _search(system, deadline, max_splits, cache(_z3)))
    if isinstance(outcome, _Undecided):
        return Found(outcome.verdict, None, None, outcome.detail)
    point, refutation, _ = outcome
    if point is None:
        if not check_refutation(system, refutation, max_splits=max_splits):
            raise _uncertified()
        return Found(Verdict.UNSAT, None, refutation, "")
    if not check_point(system, point):
        raise _uncertified()
    return Found(Verdict.SAT, point, None, "")


def _between(problem: Problem) -> list[Fraction] | None:
    """Return a point that fits one equation, found without a solver, or None.

    Every value is real with both limits, and no value stands both in an extreme and elsewhere. So each extreme can
    be anything between the extremes of its members' limits, whatever the other terms are.
    """
    boxes = [
        (v.low, v.high)
        for v in problem.values
        if not v.whole and v.low is not None and v.high is not None and v.low <= v.high
    ]
    if len(problem.equations) != 1 or len(boxes) != len(problem.values):
        return None
    equation = problem.equations[0]
    terms = _like_terms(list(equation.values))
    seen = set(terms)
    ends = list(boxes)  # and one more for each extreme
    for extreme in problem.extremes:
        if not seen.isdisjoint(extreme.members):
            return None
        seen.update(extreme.members)
        pick = max if extreme.kind == "max" else min
        ends.append((pick(boxes[m][0] for m in extreme.members), pick(boxes[m][1] for m in extreme.members)))
    terms |= {len(boxes) + j: factor for j, factor in _like_terms(list(equation.extremes)).items()}
    # The corners that make the left side smallest and largest.
    least = [high if terms.get(i, 0) < 0 else low for i, (low, high) in enumerate(ends)]
    most = [low if terms.get(i, 0) < 0 else high for i, (low, high) in enumerate(ends)]
    bottom, top = (equation.constant + sum(a * x[i] for i, a in terms.items()) for x in (least, most))
    if (equation.relation != ">=" and bottom > 0) or (equation.relation != "<=" and top < 0):
        return None
    if equation.relation != "=":
        point = least if equation.relation == "<=" else most
    else:
        share = -bottom / (top - bottom) if top > bottom else Fraction()
        point = [low + share * (high - low) for low, high in zip(least, most, strict=True)]
    for extreme, attained in zip(problem.extremes, point[len(boxes) :], strict=True):
        for m in extreme.members:
            point[m] = min(boxes[m][1], attained) if extreme.kind == "max" else max(boxes[m][0], attained)
    return point[: len(boxes)]


def _promise(problem: Problem, kind: str, member: int) -> tuple[bool, Fraction]:
    """Sort first the member whose limit lets it reach furthest: highest for a max, lowest for a min."""
    value = problem.values[member]
    limit = value.high if kind == "max" else value.low
    if limit is None:
        return False, Fraction()
    return True, -limit if kind == "max" else limit


def _moved(
    problem: Problem, node: dict[str, Any], old: tuple[int, ...], new: tuple[int, ...]
) -> dict[str, Any] | None:
    """Return the combination that names for the case new the rows that node names for the case old, or None.

    A guess at a refutation of new, checked like any other: cases often differ only in which limit they need.
    """
    if "combine" not in node:
        return None
    layout = problem._layout
    bounds = {index: at for at, index in layout.bound_at.items()}
    replaced = {a: b for a, b in zip(old, new, strict=True) if a != b}
    terms = []
    for index, multiplier in node["combine"]:
        if index in bounds:  # a limit of the old choice becomes that of the new one
            number, side = bounds[index]
            index = layout.bound_at.get((replaced.get(number, number), side))
        elif index in layout.of_choice:  # the same member against the new choice
            j, k = layout.of_choice[index]
            positions = layout.positions[j]
            member = problem.extremes[j].members[k if k < positions[old[j]] else k + 1]
            if member == new[j]:
                return None
            index = layout.chosen_at[j] + positions[member] - (positions[member] > positions[new[j]])
        if index is None:
            return None
        terms.append([index, multiplier])
    return {"combine": sorted(terms, key=lambda term: term[0])}


def _search_cases(problem: Problem, deadline: float, max_splits: int) -> tuple[Verdict, dict[str, Any]]:
    """Return the verdict and certificate of problem: the first case that fits, or a refutation of every case."""
    point = _between(problem)
    if point is not None:
        try:
            return Verdict.SAT, {"point": [_write(x) for x in point]}
        except ValidationError as error:  # too long to write: the search may find a shorter one
            if error.code != "invalid_rational":
                raise
    load = cache(_z3)  # one context for all the cases
    promising = [sorted(e.members, key=partial(_promise, problem, e.kind)) for e in problem.extremes]
    trees: dict[tuple[int, ...], dict[str, Any] | None] = {}
    left = max_splits
    tree: dict[str, Any] | None = None
    last: tuple[int, ...] = ()
    unlimited = [sys.maxsize]
    known: _Known = {}
    for choice in product(*promising):
        if time.monotonic() >= deadline:
            raise _Undecided(Verdict.TIMEOUT, "timeout")
        rows = _CaseRows(problem, choice, unlimited)
        used = None
        # The last refutation often does for this case too, as it is or with the rows of this choice.
        if tree is not None:
            used = _splits(rows, problem._layout.whole, tree, left, unlimited, known)
            if used is None and (moved := _moved(problem, tree, last, choice)) is not None:
                used = _splits(rows, problem._layout.whole, moved, left, unlimited, known)
                tree = moved
        if used is None:
            found, tree, used = _search(_system(problem, choice), deadline, left, load)
            if found is not None:
                return Verdict.SAT, {"point": list(found)}
        trees[choice], left, last = tree, left - used, choice
    return Verdict.UNSAT, {
        "cases": [trees[choice] for choice in product(*(e.members for e in problem.extremes))]
    }


def _solve_problem(
    problem: Problem,
    *,
    timeout_seconds: float,
    max_cases: int = 1000,
    max_splits: int = 1000,
    max_check_work: int | None = None,
) -> Answer:
    """Return whether problem fits, with a certificate of the answer.

    Params: timeout_seconds limits the whole call; max_cases limits the number of cases; max_splits limits the
    splits on whole values of all the cases together. One equation over real values with both limits needs no Z3
    to fit, when no value stands both in an extreme and elsewhere.

    Cases are tried most promising first, and a refutation is used again for the next case when it holds there, as
    it is or with that case's rows, so that order decides which refutation a case gets.

    Returns Answer with SAT and {"point": ...}, UNSAT and {"cases": ...}, or no certificate: UNKNOWN
    (too_many_cases; too_many_splits; number_too_long; solver_gave_up) or TIMEOUT. The first case that decides
    nothing ends the call. Every certificate has passed check_answer. The same input gives the same result with
    one version of Z3.

    Raises ValidationError (invalid_timeout), PreconditionError (solver_missing) when Z3 is needed and unusable,
    and BettongError (certificate_invalid: a result failed its check, which is a defect).

    Side effect: when Z3 is used, resets its global parameters to their defaults, in the whole process.
    """
    check_timeout(timeout_seconds)
    deadline = time.monotonic() + min(timeout_seconds, _MAX_TIMEOUT_SECONDS)
    if _case_count(problem) > max_cases:
        return Answer(Verdict.UNKNOWN, None, "too_many_cases")
    if not problem._writable:
        return Answer(Verdict.UNKNOWN, None, "number_too_long")
    outcome = _attempt(lambda: _search_cases(problem, deadline, max_splits))
    if isinstance(outcome, _Undecided):
        return Answer(outcome.verdict, None, outcome.detail)
    verdict, certificate = outcome
    budget = sys.maxsize if max_check_work is None else max_check_work
    work = [budget]
    if not check_answer(problem, verdict, certificate, max_cases=max_cases, max_splits=max_splits, work=work):
        if work[0] < 0:
            return Answer(Verdict.UNKNOWN, None, "check_work_exhausted", budget)
        raise _uncertified()
    return Answer(verdict, certificate, "", budget - work[0])


def solve_problem(
    problem: Problem, *, timeout_seconds: float, max_cases: int = 1000, max_splits: int = 1000
) -> Answer:
    """Solve and check a linear problem; see the internal implementation for details."""
    return _solve_problem(
        problem, timeout_seconds=timeout_seconds, max_cases=max_cases, max_splits=max_splits
    )
