"""Problems with maxima and minima: solving and checking, compared with what a problem means.

A problem fits when some true values, inside their limits and whole where required, satisfy every equation
with each extreme replaced by the actual maximum or minimum of its members. The oracles below test exactly
that, on a grid or by elimination; the certificate rules are restated separately.
"""

from __future__ import annotations

import copy
import json
import random
import subprocess
import sys
from collections import Counter, OrderedDict
from dataclasses import replace
from fractions import Fraction as F
from itertools import product

import pytest
from test_linear import JUNK, number, reference, replaced, solvable, splits

from bettong import linear
from bettong.errors import BettongError, ValidationError
from bettong.linear import Equation, Extreme, Problem, System, Value, check_answer, solve_problem
from bettong.solver import Verdict

SAT, UNSAT, UNKNOWN = Verdict.SAT, Verdict.UNSAT, Verdict.UNKNOWN


def V(low=None, high=None, whole=False):
    return Value(None if low is None else F(low), None if high is None else F(high), whole)


def E(relation, constant, *values, extremes=()):
    """sum(factor * value) + sum(factor * extreme) + constant RELATION 0; terms are (number, factor)."""
    terms = tuple(tuple((i, F(c)) for i, c in part) for part in (values, extremes))
    return Equation(relation, *terms, F(constant))


def P(values, equations, *extremes):
    return Problem(tuple(values), tuple(Extreme(k, tuple(m)) for k, *m in extremes), tuple(equations))


def solve(problem, **options):
    return solve_problem(problem, **{"timeout_seconds": 30, **options})


# --- oracles -----------------------------------------------------------------------------------------


def true_fit(problem, x):
    """Whether these true values fit, by computing each actual maximum and minimum."""
    for value, at in zip(problem.values, x, strict=True):
        if value.low is not None and at < value.low or value.high is not None and at > value.high:
            return False
        if value.whole and at.denominator != 1:
            return False
    tops = [(max if e.kind == "max" else min)(x[i] for i in e.members) for e in problem.extremes]
    for q in problem.equations:
        total = q.constant + sum(c * x[i] for i, c in q.values) + sum(c * tops[i] for i, c in q.extremes)
        if not {"=": total == 0, "<=": total <= 0, ">=": total >= 0}[q.relation]:
            return False
    return True


def grid_fits(problem):
    """Complete when every value is whole with both limits."""
    ranges = [range(int(v.low), int(v.high) + 1) for v in problem.values]
    return any(true_fit(problem, [F(n) for n in x]) for x in product(*ranges))


def at_most(terms, bound):
    total = {}
    for i, c in terms:
        total[i] = total.get(i, 0) + c
    return linear.row(total, F(bound))


def limit_rows(problem):
    rows = []
    for i, v in enumerate(problem.values):
        rows += [] if v.low is None else [at_most([(i, F(-1))], -v.low)]
        rows += [] if v.high is None else [at_most([(i, F(1))], v.high)]
    return rows


def equation_rows(q, terms):
    up = at_most(terms, -q.constant)
    down = at_most([(i, -c) for i, c in terms], q.constant)
    return {"=": [up, down], "<=": [up], ">=": [down]}[q.relation]


def fits(problem):
    """Elimination, one case per choice of attaining members, each extreme kept as its own unknown."""
    n = len(problem.values)
    whole = frozenset(i for i, v in enumerate(problem.values) if v.whole)
    for chosen in product(*(e.members for e in problem.extremes)):
        rows = limit_rows(problem)
        for t, (extreme, pick) in enumerate(zip(problem.extremes, chosen, strict=True), n):
            s = F(1 if extreme.kind == "max" else -1)
            rows += [at_most([(m, s), (t, -s)], 0) for m in extreme.members]  # t bounds every member
            rows.append(at_most([(t, s), (pick, -s)], 0))  # and is attained
        for q in problem.equations:
            rows += equation_rows(q, [*q.values, *((n + i, c) for i, c in q.extremes)])
        if solvable(System(n + len(problem.extremes), tuple(rows), whole)):
            return True
    return False


def case_systems(problem):
    """The systems a certificate refutes, in order, as the certificate rules define them."""
    whole = frozenset(i for i, v in enumerate(problem.values) if v.whole)
    for chosen in product(*(e.members for e in problem.extremes)):
        rows = limit_rows(problem)
        for extreme, pick in zip(problem.extremes, chosen, strict=True):
            s = F(1 if extreme.kind == "max" else -1)
            rows += [at_most([(m, s), (pick, -s)], 0) for m in extreme.members if m != pick]
        for q in problem.equations:
            rows += equation_rows(q, [*q.values, *((chosen[i], c) for i, c in q.extremes)])
        yield System(len(problem.values), tuple(rows), whole)


def expected_check(problem, verdict, certificate):
    """What check_answer must say about a well-typed certificate."""
    if verdict is SAT:
        x = [number(t) for t in certificate.get("point", [None])]
        shaped = set(certificate) == {"point"} and len(x) == len(problem.values) and None not in x
        return shaped and true_fit(problem, x)
    cases = list(case_systems(problem))
    nodes = certificate.get("cases", [])
    return (
        set(certificate) == {"cases"}
        and len(nodes) == len(cases)
        and all(reference(s, node) for s, node in zip(cases, nodes, strict=True))
    )


def checked(problem, answer):
    """The verdict of a finished answer, with its certificate confirmed here."""
    assert answer.verdict in (SAT, UNSAT) and answer.detail == "", (problem, answer)
    assert json.loads(json.dumps(answer.certificate)) == answer.certificate
    assert expected_check(problem, answer.verdict, answer.certificate), (problem, answer)
    assert check_answer(problem, answer.verdict, answer.certificate) is True
    return answer.verdict


# --- shapes ------------------------------------------------------------------------------------------

HOURS = [V(1, 2), V(3, 4)]


def published(low, high, relation="=", max_factor=1, more=()):
    """published RELATION max_factor * max(hours) + more, the published number being value 2."""
    q = E(relation, 0, (2, 1), *[(i, -c) for i, c in more], extremes=[(0, -max_factor)])
    return P([*HOURS, V(low, high)], [q], ("max", 0, 1))


SUM = [(0, 1), (1, 1)]
TWO = [V(0, 3, True), V(0, 3, True)]
FAR = [V(0, 1), V(5, 6), V(0, 1)]  # only value 1 can be the maximum

SHAPES = {
    # name: (problem, fits)
    "max-plus-sum": (published(9, 9, more=SUM), True),  # 3 + (1 + 2 + ... ) within 7..10
    "max-plus-sum-over": (published("101/10", 11, more=SUM), False),
    "at-most-max": (published(4, 9, "<="), True),
    "at-most-max-over": (published("9/2", 9, "<="), False),
    "at-least-max": (published(0, 3, ">="), True),
    "at-least-max-under": (published(0, "5/2", ">="), False),
    "twice-max": (published(8, 9, max_factor=2), True),
    "twice-max-under": (published(0, "11/2", max_factor=2), False),
    "minus-max": (published(-4, -4, max_factor=-1), True),
    "minus-max-over": (published("-5/2", 0, max_factor=-1), False),
    "range-of-one-record": (
        P([V(0, 9), V(1, 1)], [E("=", 0, (1, -1), extremes=[(0, 1), (1, -1)])], ("max", 0), ("min", 0)),
        False,
    ),
    "range-of-one-record-zero": (
        P([V(0, 9), V(0, 1)], [E("=", 0, (1, -1), extremes=[(0, 1), (1, -1)])], ("max", 0), ("min", 0)),
        True,
    ),
    "one-max-twice": (
        P(HOURS, [E("=", -3, extremes=[(0, 1)]), E("=", -6, extremes=[(0, 2)])], ("max", 0, 1)),
        True,
    ),
    "one-max-twice-apart": (
        P(HOURS, [E("=", -3, extremes=[(0, 1)]), E("=", -8, extremes=[(0, 2)])], ("max", 0, 1)),
        False,
    ),
    "two-extremes": (
        P(
            [V(1, 2), V(3, 4), V(5, 9), V(0, 7)],
            [E("=", -7, extremes=[(0, 1), (1, 1)])],
            ("max", 0, 1),
            ("min", 2, 3),
        ),
        True,
    ),
    "two-extremes-over": (
        P(
            [V(1, 2), V(3, 4), V(5, 9), V(0, 7)],
            [E(">=", -12, extremes=[(0, 1), (1, 1)])],
            ("max", 0, 1),
            ("min", 2, 3),
        ),
        False,
    ),
    "equal-records": (
        P([V(1, 2), V(1, 2), V(1, 2)], [E("=", -2, extremes=[(0, 1)])], ("max", 0, 1, 2)),
        True,
    ),
    "equal-records-over": (
        P([V(1, 2), V(1, 2), V(1, 2)], [E("=", -3, extremes=[(0, 1)])], ("max", 0, 1, 2)),
        False,
    ),
    "one-possible-member": (P(FAR, [E("=", "-11/2", extremes=[(0, 1)])], ("max", 0, 1, 2)), True),
    "no-possible-member": (P(FAR, [E("=", -3, extremes=[(0, 1)])], ("max", 0, 1, 2)), False),
    "whole-under-max": (P(TWO, [E("=", -4, extremes=[(0, 2)])], ("max", 0, 1)), True),
    "whole-under-max-odd": (P(TWO, [E("=", -3, extremes=[(0, 2)])], ("max", 0, 1)), False),
    "whole-under-min-odd": (P(TWO, [E("=", -3, extremes=[(0, 2)])], ("min", 0, 1)), False),
    "no-upper-limit": (P([V(2), V(0, 1)], [E("=", -50, extremes=[(0, 1)])], ("max", 0, 1)), True),
    "no-upper-limit-min": (P([V(2), V(5)], [E("<=", -1, extremes=[(0, 1)])], ("min", 0, 1)), False),
    "no-lower-limit": (P([V(high=2), V(high=1)], [E("=", 50, extremes=[(0, 1)])], ("min", 0, 1)), True),
    "no-lower-limit-max": (P([V(high=2), V(high=1)], [E(">=", -3, extremes=[(0, 1)])], ("max", 0, 1)), False),
    "several-equations": (P([V(0, 9)] * 2, [E("=", -5, (0, 1), (1, 1)), E("=", -1, (0, 1), (1, -1))]), True),
    "several-equations-clash": (
        P([V(0, 9)] * 2, [E("=", -5, (0, 1), (1, 1)), E("=", -1, (0, 1), (1, -1)), E("<=", 0, (0, 1))]),
        False,
    ),
    "repeated-value": (P([V(1, 2)], [E("=", -4, (0, 1), (0, 1))]), True),
    "repeated-value-cancels": (P([V(0, 9)], [E("=", -1, (0, 1), (0, -1))]), False),
    "repeated-extreme": (P(HOURS, [E("=", -8, extremes=[(0, 1), (0, 1)])], ("max", 0, 1)), True),
    "repeated-extreme-cancels": (
        P(HOURS, [E("=", -1, extremes=[(0, 1), (0, -1)])], ("max", 0, 1)),
        False,
    ),
    "zero-factor": (P([V(1, 2), V(5, 6)], [E("=", -2, (0, 1), (1, 0))]), True),
    "zero-factor-on-max": (P(HOURS, [E("=", -1, extremes=[(0, 0)])], ("max", 0, 1)), False),
    "constants-only": (P([], [E("=", 0), E(">=", 1), E("<=", -1)]), True),
    "constants-only-false": (P([], [E("=", 1)]), False),
    "constants-only-strict-side": (P([V(0, 1)], [E("<=", "1/1000000")]), False),
    "nothing-at-all": (P([], []), True),
    "no-equations": (P([V(1, 2), V(None, None), V(3)], []), True),
    "low-above-high": (P([V(2, 1)], [E(">=", 0, (0, 1))]), False),
    "low-above-high-unused": (P([V(0, 1), V(2, 1)], [E("=", 0, (0, 1))]), False),
    "low-above-high-zero-factor": (P([V(2, 1)], [E("=", 0, (0, 0))]), False),
    "low-above-high-no-equations": (P([V(2, 1)], []), False),
    "low-above-high-member": (P([V(2, 1), V(0, 9)], [], ("max", 0, 1)), False),
    "negative-values": (P([V(-9, -5), V(-4, -3)], [E("=", 4, extremes=[(0, 1)])], ("max", 0, 1)), True),
}


def cases_of(problem):
    return len(list(product(*(e.members for e in problem.extremes))))


@pytest.mark.parametrize("name", SHAPES)
def test_shapes(name):
    problem, expected = SHAPES[name]
    assert fits(problem) is expected  # the table itself is right
    answer = solve(problem)
    assert checked(problem, answer) is (SAT if expected else UNSAT)
    if not expected:
        assert len(answer.certificate["cases"]) == cases_of(problem)


# --- random problems ---------------------------------------------------------------------------------


def random_problem(rng, *, grid):
    """Small problems with max, min, scaled and repeated terms; on a grid every value is whole and boxed."""
    size = rng.randint(1, 3)
    values = []
    for _ in range(size):
        low = rng.randint(-1, 2)
        high = low + rng.choice([0, 1, 1, 2, 2, 3] if rng.random() < 0.95 else [-1])
        if not grid and rng.random() < 0.3:
            values.append(V(F(low, 2), None) if rng.random() < 0.5 else V(None, F(high, 2)))
        else:
            whole = grid or rng.random() < 0.25
            values.append(V(low, high, whole) if whole else V(F(low, 2), F(high, 2)))
    extremes = [
        (rng.choice(["max", "min"]), *rng.sample(range(size), rng.randint(1, size)))
        for _ in range(rng.choice([0, 1, 1, 2]))
    ]
    factors = [F(n) for n in (-2, -1, -1, 0, 1, 1, 2)] + [F(1, 2), F(-3, 2)]
    equations = []
    for _ in range(rng.randint(1, 2)):
        terms = [(rng.randrange(size), rng.choice(factors)) for _ in range(rng.randint(0, 3))]
        tops = [(rng.randrange(len(extremes)), rng.choice(factors)) for _ in extremes]
        relation = rng.choice(["=", "=", "<=", ">="])
        equations.append(E(relation, F(rng.randint(-8, 8), rng.choice([1, 2])), *terms, extremes=tops))
    return P(values, equations, *extremes)


@pytest.mark.parametrize("grid, seed, count", [(True, 11, 250), (False, 12, 150)], ids=["grid", "real"])
def test_random_problems_agree_with_their_meaning(grid, seed, count):
    rng = random.Random(seed)
    seen = {SAT: 0, UNSAT: 0}
    for i in range(count):
        problem = random_problem(rng, grid=grid)
        expected = grid_fits(problem) if grid else fits(problem)
        if grid and i % 10 == 0:
            assert fits(problem) is expected, problem  # the two oracles agree
        verdict = checked(problem, solve(problem))
        assert verdict is (SAT if expected else UNSAT), problem
        seen[verdict] += 1
    assert min(seen.values()) > count // 8, seen


def test_the_rows_of_a_case_are_those_made_row_by_row():
    rng = random.Random(31)
    for _ in range(3000):
        problem = random_problem(rng, grid=False)
        choices = product(*(e.members for e in problem.extremes))
        assert [linear._system(problem, choice) for choice in choices] == list(case_systems(problem)), problem


def one_off(rng, certificate):
    """A copy of certificate with one number changed, or one item of a list gone or twice."""
    changed = copy.deepcopy(certificate)
    places, pending = [], [changed]
    while pending:
        node = pending.pop()
        for key, child in node.items() if isinstance(node, dict) else enumerate(node):
            places.append((node, key))
            if isinstance(child, dict | list):
                pending.append(child)
    node, key = rng.choice([(node, key) for node, key in places if isinstance(node[key], str | int)])
    if isinstance(node, list) and rng.random() < 0.1:
        node.pop(key) if rng.random() < 0.5 else node.insert(key, node[key])
    elif isinstance(node[key], int):
        node[key] += rng.choice([-1, 1])
    else:
        node[key] = str(F(node[key]) + rng.choice([0, 1, -1, F(1, 7), F(1, 10**30)]))
    return changed


def test_the_checker_agrees_with_the_restated_rules_on_good_and_altered_certificates():
    rng = random.Random(32)
    seen = Counter()
    for _ in range(700):
        problem = random_problem(rng, grid=rng.random() < 0.5)
        answer = solve(problem)
        if answer.certificate is None:
            continue
        for certificate in (answer.certificate, *(one_off(rng, answer.certificate) for _ in range(8))):
            try:
                expected = expected_check(problem, answer.verdict, certificate)
            except (KeyError, IndexError, TypeError, ValueError):  # a shape the restated rules do not take
                continue
            assert check_answer(problem, answer.verdict, certificate) is expected, (problem, certificate)
            seen[answer.verdict, expected] += 1
    assert len(seen) == 4 and min(seen.values()) > 200, seen


def test_a_point_without_a_solver_is_found_exactly_when_one_equation_over_separate_values_fits():
    rng = random.Random(33)
    seen = Counter()
    for _ in range(3000):
        size = rng.randint(1, 4)
        values = []
        for _ in range(size):
            low = F(rng.randint(-4, 4), 2)
            values.append(V(low, low + F(rng.randint(0, 4), 2)))
        members = rng.sample(range(size), size)
        cut = rng.randint(0, size)  # the first values stand alone, the rest in at most two extremes
        half = rng.randint(cut, size)
        extremes = [
            (rng.choice(["max", "min"]), *part) for part in (members[cut:half], members[half:]) if part
        ]
        factors = [F(n) for n in (-2, -1, 0, 1, 2)] + [F(1, 3)]
        terms = [(i, rng.choice(factors)) for i in members[:cut]]
        tops = [(j, rng.choice(factors)) for j in range(len(extremes))]
        relation = rng.choice(["=", "<=", ">="])
        equation = E(relation, F(rng.randint(-8, 8), rng.choice([1, 2, 3])), *terms, extremes=tops)
        problem = P(values, [equation], *extremes)
        point = linear._between(problem)
        assert (point is not None) is fits(problem), problem
        if point is not None:
            assert true_fit(problem, point), (problem, point)
        seen[point is None, bool(extremes)] += 1
    assert min(seen.values()) > 100, seen


# --- tampering ---------------------------------------------------------------------------------------

# max(a, b) >= 3 with a in [0, 1], b in [0, 2], written out by hand to pin the order of the rows.
AT_LEAST = P([V(0, 1), V(0, 2)], [E(">=", -3, extremes=[(0, 1)])], ("max", 0, 1))
AT_LEAST_CERT = {"cases": [{"combine": [[1, "1"], [5, "1"]]}, {"combine": [[3, "1"], [5, "1"]]}]}
EQUAL_MIN = P([V(0, 1), V(0, 1)], [E("=", -2, extremes=[(0, 1)])], ("min", 0, 1))
EQUAL_MIN_CERT = {"cases": [{"combine": [[1, "1"], [6, "1"]]}, {"combine": [[3, "1"], [6, "1"]]}]}
# No lower limit on value 0, so later rows move up.
ONE_SIDED = P([V(high=1), V(0, 2)], [E(">=", -3, extremes=[(0, 1)])], ("max", 0, 1))
ONE_SIDED_CERT = {"cases": [{"combine": [[0, "1"], [4, "1"]]}, {"combine": [[2, "1"], [4, "1"]]}]}
HAND = [(AT_LEAST, AT_LEAST_CERT), (EQUAL_MIN, EQUAL_MIN_CERT), (ONE_SIDED, ONE_SIDED_CERT)]


@pytest.mark.parametrize("problem, certificate", HAND, ids=["at-least", "equal-min", "one-sided"])
def test_hand_written_certificates(problem, certificate):
    before = copy.deepcopy(certificate)
    assert not fits(problem) and expected_check(problem, UNSAT, certificate)
    assert check_answer(problem, UNSAT, certificate) is True and certificate == before


@pytest.mark.parametrize("name", [n for n, (_, ok) in SHAPES.items() if not ok])
def test_a_case_missing_added_moved_or_borrowed_is_judged_by_its_own_system(name):
    problem, _ = SHAPES[name]
    nodes = solve(problem).certificate["cases"]
    n = len(nodes)
    altered = [nodes[:i] + nodes[i + 1 :] for i in range(n)] + [nodes + [node] for node in nodes]
    altered += [nodes[::-1], nodes[1:] + nodes[:1]]
    altered += [nodes[:i] + [other] + nodes[i + 1 :] for i in range(n) for other in nodes]
    for other in altered:
        certificate = {"cases": other}
        assert check_answer(problem, UNSAT, certificate) is expected_check(problem, UNSAT, certificate), other


def test_a_borrowed_or_moved_case_is_refused():
    one, two = AT_LEAST_CERT["cases"]
    for nodes in ([], [one], [two], [two, one], [one, one], [two, two], [one, two, two], [one, two, one]):
        assert check_answer(AT_LEAST, UNSAT, {"cases": nodes}) is False


def alterations(problem):
    """Every problem that differs from this one in one limit, factor, constant, relation, kind or member."""

    def swapped(items, i, *new):
        return (*items[:i], *new, *items[i + 1 :])

    size = len(problem.values)
    for i, v in enumerate(problem.values):
        for end in ("low", "high"):
            at = getattr(v, end)
            for new in [None] if at is None else [None, at - 1, at + 1, at + F(1, 100), at - F(1, 100)]:
                yield replace(problem, values=swapped(problem.values, i, replace(v, **{end: new})))
        yield replace(problem, values=swapped(problem.values, i, replace(v, whole=not v.whole)))
    for i, e in enumerate(problem.extremes):
        kind = "min" if e.kind == "max" else "max"
        others = [swapped(e.members, k) for k in range(len(e.members)) if len(e.members) > 1]
        others += [swapped(e.members, k, m) for k in range(len(e.members)) for m in range(size)]
        others += [(*e.members, m) for m in range(size)] + [e.members[::-1]]
        for new in [replace(e, kind=kind), *(replace(e, members=m) for m in others if len(m) == len(set(m)))]:
            yield replace(problem, extremes=swapped(problem.extremes, i, new))
    for i, q in enumerate(problem.equations):
        new = [replace(q, relation=r) for r in ("=", "<=", ">=") if r != q.relation]
        new += [replace(q, constant=q.constant + d) for d in (-10, -1, F(-1, 100), F(1, 100), 1, 10)]
        for part in ("values", "extremes"):
            terms = getattr(q, part)
            for k, (j, c) in enumerate(terms):
                changed = [(j, f) for f in (-c, F(0), c + 1, c - 1, c * 2)]
                changed += [(m, c) for m in range(size if part == "values" else len(problem.extremes))]
                new += [replace(q, **{part: swapped(terms, k, t)}) for t in changed]
                new.append(replace(q, **{part: swapped(terms, k)}))
        for q2 in new:
            yield replace(problem, equations=swapped(problem.equations, i, q2))
        yield replace(problem, equations=swapped(problem.equations, i))


ALTERED = ["max-plus-sum-over", "at-most-max-over", "twice-max-under", "minus-max-over", "two-extremes-over"]
ALTERED += ["range-of-one-record", "one-max-twice-apart", "whole-under-max-odd", "no-upper-limit-min"]
ALTERED += ["max-plus-sum", "minus-max", "two-extremes", "one-possible-member", "whole-under-max"]


@pytest.mark.parametrize("name", ALTERED)
def test_a_certificate_for_a_slightly_different_problem(name):
    problem, ok = SHAPES[name]
    answer = solve(problem)
    changed_the_truth = False
    for other in alterations(problem):
        accepted = check_answer(other, answer.verdict, answer.certificate)
        assert accepted is expected_check(other, answer.verdict, answer.certificate), other
        truth = fits(other)
        changed_the_truth |= truth is not ok
        if accepted:
            assert truth is (answer.verdict is SAT), other
    assert changed_the_truth


@pytest.mark.parametrize("name", ["max-plus-sum", "whole-under-max", "two-extremes", "minus-max"])
def test_altered_points_are_judged_by_the_meaning(name):
    problem, _ = SHAPES[name]
    point = solve(problem).certificate["point"]
    for i, text in enumerate(point):
        for d in (F(-100), F(-1), F(-1, 2), F(-1, 1000), F(1, 1000), F(1, 2), F(1), F(100)):
            x = [*point[:i], str(F(text) + d), *point[i + 1 :]]
            assert check_answer(problem, SAT, {"point": x}) is true_fit(problem, [F(t) for t in x]), x
    assert check_answer(problem, SAT, {"point": point[:-1]}) is False
    assert check_answer(problem, SAT, {"point": [*point, "0"]}) is False


@pytest.mark.parametrize("junk", JUNK, ids=lambda j: repr(j)[:20])
def test_junk_anywhere_in_a_certificate_gives_false(junk):
    point = solve(SHAPES["max-plus-sum"][0]).certificate
    for problem, verdict, certificate in [
        (SHAPES["max-plus-sum"][0], SAT, point),
        (AT_LEAST, UNSAT, AT_LEAST_CERT),
    ]:
        for broken in replaced(certificate, junk):
            assert check_answer(problem, verdict, broken) is False, repr(broken)[:200]


def test_wrong_shape_or_verdict_gives_false():
    fitting, _ = SHAPES["max-plus-sum"]
    point = solve(fitting).certificate
    assert check_answer(fitting, UNSAT, point) is False
    assert check_answer(AT_LEAST, SAT, AT_LEAST_CERT) is False
    assert check_answer(fitting, SAT, {**point, "cases": []}) is False
    assert check_answer(AT_LEAST, UNSAT, {**AT_LEAST_CERT, "point": ["0", "0"]}) is False
    assert check_answer(AT_LEAST, UNSAT, {**AT_LEAST_CERT, "note": 1}) is False
    assert check_answer(AT_LEAST, UNSAT, AT_LEAST_CERT["cases"]) is False
    for verdict in (UNKNOWN, Verdict.TIMEOUT, Verdict.ERROR, None):
        for certificate in (None, {}, AT_LEAST_CERT, point):
            assert check_answer(AT_LEAST, verdict, certificate) is False
    # Nothing to refute is never a refutation.
    assert check_answer(P([], []), UNSAT, {"cases": []}) is False
    assert check_answer(P([], []), UNSAT, {"cases": [{"combine": []}]}) is False


class Trap:
    """A key that hashes like a real one and raises when compared."""

    def __init__(self, like):
        self.like = like

    def __hash__(self):
        return hash(self.like)

    def __eq__(self, other):
        raise RuntimeError("compared")


def test_hostile_objects_give_false():
    fitting, _ = SHAPES["max-plus-sum"]
    point = solve(fitting).certificate
    for verdict, problem, certificate in [(SAT, fitting, point), (UNSAT, AT_LEAST, AT_LEAST_CERT)]:
        [(key, value)] = certificate.items()
        assert check_answer(problem, verdict, OrderedDict(certificate)) is False
        assert check_answer(problem, verdict, {Trap(key): value}) is False


def test_checking_in_a_process_where_z3_cannot_be_imported():
    script = """
import sys
from fractions import Fraction as F
sys.modules["z3"] = None
from bettong.linear import Equation, Extreme, Problem, Value, check_answer
from bettong.solver import Verdict
values = (Value(F(0), F(1), False), Value(F(0), F(2), True))
p = Problem(values, (Extreme("max", (0, 1)),), (Equation(">=", (), ((0, F(1)),), F(-3)),))
cases = [{"combine": [[1, "1"], [5, "1"]]}, {"combine": [[3, "1"], [5, "1"]]}]
assert check_answer(p, Verdict.UNSAT, {"cases": cases}) is True
assert check_answer(p, Verdict.UNSAT, {"cases": cases[::-1]}) is False
assert check_answer(p, Verdict.SAT, {"point": ["1", "2"]}) is False
q = Problem(values, p.extremes, (Equation("<=", (), ((0, F(1)),), F(-3)),))
assert check_answer(q, Verdict.SAT, {"point": ["1/2", "2"]}) is True
assert check_answer(q, Verdict.SAT, {"point": ["1", "1/2"]}) is False
assert sys.modules["z3"] is None
"""
    done = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr


# --- limits ------------------------------------------------------------------------------------------

# Cases: 2 * 3. Nothing is above 6, so no case fits.
SIX = P(
    [V(0, 1), V(0, 2), V(0, 3)],
    [E(">=", -7, extremes=[(0, 1), (1, 1)])],
    ("max", 0, 1),
    ("max", 0, 1, 2),
)
# Both cases need splitting.
ODD = SHAPES["whole-under-max-odd"][0]
# 2x - 2y = 1 over whole numbers never stops splitting.
ENDLESS = P([V(whole=True), V(whole=True)], [E("=", -1, (0, 2), (1, -2))])


def no_answer(answer, verdict, detail):
    assert (answer.verdict, answer.detail, answer.certificate) == (verdict, detail, None)


def test_the_case_limit():
    certificate = solve(SIX, max_cases=6).certificate
    assert len(certificate["cases"]) == 6
    assert check_answer(SIX, UNSAT, certificate, max_cases=6) is True
    assert check_answer(SIX, UNSAT, certificate, max_cases=5) is False
    for limit in (5, 0, -1):
        no_answer(solve(SIX, max_cases=limit), UNKNOWN, "too_many_cases")
    assert check_answer(SIX, UNSAT, certificate, max_cases=-1) is False
    assert check_answer(AT_LEAST, UNSAT, AT_LEAST_CERT, max_cases=1) is False


def test_a_point_has_no_cases_to_limit():
    problem, _ = SHAPES["max-plus-sum"]
    assert check_answer(problem, SAT, solve(problem).certificate, max_cases=0, max_splits=0) is True


def test_the_split_limit_is_over_all_cases_together():
    certificate = solve(ODD).certificate
    per_case = [splits(node) for node in certificate["cases"]]
    total = sum(per_case)
    assert min(per_case) > 0
    assert solve(ODD, max_splits=total).certificate == certificate
    assert check_answer(ODD, UNSAT, certificate, max_splits=total) is True
    for limit in (total - 1, max(per_case), 0, -1):
        assert check_answer(ODD, UNSAT, certificate, max_splits=limit) is False
        no_answer(solve(ODD, max_splits=limit), UNKNOWN, "too_many_splits")
    assert check_answer(AT_LEAST, UNSAT, AT_LEAST_CERT, max_splits=-1) is True


def test_a_vast_number_of_cases_is_refused_at_once():
    problem = P([V(0, 1)] * 10, [E(">=", -2, extremes=[(0, 1)])], *[("max", *range(10))] * 40)
    no_answer(solve(problem), UNKNOWN, "too_many_cases")
    for nodes in ([], [{"combine": []}] * 1001):
        assert check_answer(problem, UNSAT, {"cases": nodes}) is False
        assert check_answer(problem, UNSAT, {"cases": nodes}, max_cases=10**50) is False


def test_splits_and_time_run_out():
    no_answer(solve(ENDLESS, max_splits=5), UNKNOWN, "too_many_splits")
    no_answer(solve(ENDLESS, timeout_seconds=1e-9), Verdict.TIMEOUT, "timeout")
    no_answer(solve(ENDLESS, timeout_seconds=0.2, max_splits=10**9), Verdict.TIMEOUT, "timeout")
    many = P([V(0, 1)] * 8, [E("=", -2, extremes=[(0, 1)])], *[("max", *range(8))] * 3)
    no_answer(solve(many, timeout_seconds=1e-9), Verdict.TIMEOUT, "timeout")


@pytest.mark.parametrize(
    "problem",
    [
        P([V(10**1200, 10**1200)], [E("=", -(10**1200), (0, 1))]),
        P([V(10**1200, 10**1200, True)], []),
        P([V(10**5000, 10**5000)], []),
    ],
    ids=["point", "whole-point", "unwritable-point"],
)
def test_numbers_too_long_to_record(problem):
    no_answer(solve(problem), UNKNOWN, "number_too_long")


@pytest.mark.parametrize("digits, accepted", [(999, True), (1001, False)])  # -n adds a sign
def test_no_certificate_is_accepted_for_a_number_over_1000_characters(digits, accepted):
    n = 10 ** (digits - 1)
    at_n = P([V(n, n)], [E("=", -n, (0, 1))])
    assert check_answer(at_n, SAT, {"point": [str(n)]}) is accepted

    def beyond(limit):  # nothing in 0..1 reaches the limit
        return P([V(0, 1)], [E(">=", -limit, (0, 1))])

    certificate = solve(beyond(2)).certificate
    assert check_answer(beyond(n), UNSAT, certificate) is accepted


@pytest.mark.parametrize("problem", [AT_LEAST, SHAPES["max-plus-sum"][0]], ids=["unsat", "sat"])
def test_an_answer_that_fails_its_check_is_never_returned(monkeypatch, problem):
    monkeypatch.setattr(linear, "check_answer", lambda *args, **kwargs: False)
    with pytest.raises(BettongError) as caught:
        solve(problem)
    assert caught.value.code == "certificate_invalid"


def test_the_same_problem_gives_the_same_answer():
    def run():
        rng = random.Random(13)
        return [solve(random_problem(rng, grid=i % 2 == 0)) for i in range(30)]

    first = run()
    solve(SIX)
    assert repr(run()) == repr(first)


# --- the shortcut without a solver -------------------------------------------------------------------


@pytest.mark.parametrize(
    "problem",
    [
        P([V(1, 2), V(3, 4)], [E("=", -5, (0, 1), (1, 1))]),
        P([V(1, 2), V(3, 4)], [E("=", 3, (0, 1), (1, -1))]),
        P([V(1, 2), V(3, 4)], [E("=", -5, (0, -1), (1, 2), (1, 0))]),
        P([V(1, 2), V(3, 4)], [E("=", -4, (0, 1), (1, 1))]),  # exactly the smallest corner
        P([V(1, 2), V(3, 4)], [E("=", -6, (0, 1), (1, 1))]),  # exactly the largest
        P([V(1, 2), V(3, 4)], [E("<=", -4, (0, 1), (1, 1))]),
        P([V(1, 2), V(3, 4)], [E(">=", -6, (0, 1), (1, 1))]),
        P([V(1, 2)], [E("=", -3, (0, 1), (0, 1))]),
        P([V(-7, -7), V(0, 1)], [E("<=", 0, (0, 1), (1, 1))]),
        P([], [E("=", 0)]),
    ],
)
def test_a_single_plain_equation_needs_no_solver(monkeypatch, problem):
    monkeypatch.setitem(sys.modules, "z3", None)
    assert fits(problem) and checked(problem, solve(problem)) is SAT


# --- structure ---------------------------------------------------------------------------------------

X = (V(0, 1),)
ONE = F(1)


@pytest.mark.parametrize(
    "values, extremes, equations",
    [
        (X, (), (E("=", 0, (1, 1)),)),
        (X, (), (E("=", 0, (-1, 1)),)),
        (X, (), (E("=", 0, extremes=[(0, 1)]),)),
        (X, (Extreme("max", (0,)),), (E("=", 0, extremes=[(1, 1)]),)),
        (X, (Extreme("max", (0,)),), (E("=", 0, extremes=[(-1, 1)]),)),
        (X, (), (E("==", 0),)),
        (X, (), (E("<", 0),)),
        (X, (Extreme("max", ()),), ()),
        (X, (Extreme("max", (1,)),), ()),
        (X, (Extreme("max", (-1,)),), ()),
        (X, (Extreme("max", (0, 0)),), ()),
        (X, (Extreme("mean", (0,)),), ()),
        ((Value(0, ONE, False),), (), ()),
        ((Value(ONE, 1.0, False),), (), ()),
        (X, (), (Equation("=", ((0, 1),), (), ONE),)),
        (X, (), (Equation("=", ((0, 1.0),), (), ONE),)),
        (X, (), (Equation("=", (), (), 0),)),
    ],
)
def test_invalid_structure_is_refused(values, extremes, equations):
    with pytest.raises(ValidationError) as caught:
        solve(Problem(values, extremes, equations))
    assert caught.value.code == "system_invalid"


def test_a_point_too_long_to_write_leaves_the_search_to_find_a_shorter_one():
    p, q = 10**400 + 1, 10**400 + 3
    problem = P([V(F(1, p), 1), V(F(1, q), 1)], [E("=", -1, (0, 1), (1, 1))])
    assert any(len(str(x)) > 1000 for x in linear._between(problem))
    answer = linear.solve_problem(problem, timeout_seconds=30)
    assert answer.verdict == linear.Verdict.SAT
    assert linear.check_answer(problem, answer.verdict, answer.certificate)


def test_a_check_takes_the_work_that_was_counted_and_stops_without_it():
    problem = P([V(0, 1), V(0, 2)], [E(">=", -4, extremes=[(0, 1)])], ("max", 0, 1))
    answer = linear.solve_problem(problem, timeout_seconds=30)
    assert answer.verdict == linear.Verdict.UNSAT and answer.work > 0
    for work, expected in [(answer.work, True), (answer.work - 1, False), (0, False)]:
        assert linear.check_answer(problem, answer.verdict, answer.certificate, work=[work]) is expected
