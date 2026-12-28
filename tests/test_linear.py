"""Exact linear systems: finding and checking, compared with oracles written here.

The oracles (enumeration of whole values, Fourier-Motzkin elimination and a plain reference checker) use
nothing from the module under test.
"""

from __future__ import annotations

import copy
import itertools
import json
import math
import random
import subprocess
import sys
from collections import Counter, OrderedDict
from fractions import Fraction as F
from itertools import product

import pytest

from bettong import linear
from bettong.errors import BettongError, PreconditionError, ValidationError
from bettong.solver import Verdict

Row, System, row = linear.Row, linear.System, linear.row
find, check_point, check_refutation = linear.find, linear.check_point, linear.check_refutation


def S(size, *rows, whole=()):
    """A system from (coefficient list, bound) pairs."""
    built = tuple(row({i: F(c) for i, c in enumerate(cs)}, F(b)) for cs, b in rows)
    return System(size, built, frozenset(whole))


def solve(system, **options):
    return find(system, **{"timeout_seconds": 30, **options})


# --- oracles -----------------------------------------------------------------------------------------


def holds(system, x):
    return all(x[v].denominator == 1 for v in system.whole) and all(
        sum((c * x[v] for v, c in r.coefficients), F(0)) <= r.bound for r in system.rows
    )


def dense(system):
    return [([dict(r.coefficients).get(v, F(0)) for v in range(system.size)], r.bound) for r in system.rows]


def eliminate(rows, v):
    """One Fourier-Motzkin step; of rows with the same left side only the tightest is kept."""
    positive = [r for r in rows if r[0][v] > 0]
    negative = [r for r in rows if r[0][v] < 0]
    out = [r for r in rows if r[0][v] == 0]
    for (a, b), (c, d) in product(positive, negative):
        s, t = 1 / a[v], -1 / c[v]
        out.append(([s * p + t * q for p, q in zip(a, c, strict=True)], s * b + t * d))
    best = {}
    for cs, b in out:
        scale = next((abs(c) for c in cs if c), F(1))
        key = tuple(c / scale for c in cs)
        best[key] = min(b / scale, best.get(key, b / scale))
    return [(list(k), b) for k, b in best.items()]


def real_solvable(rows, size):
    for v in range(size):
        rows = eliminate(rows, v)
    return all(b >= 0 for _, b in rows)


def solvable(system, clip=40):
    """Whole unknowns by trying every value in their projected range, the rest by elimination.

    True is always right. False is complete when every whole unknown is bounded; `clip` cuts off the rest.
    """

    def search(rows, pending):
        if not real_solvable(rows, system.size):
            return False
        if not pending:
            return True
        v, rest = pending[0], pending[1:]
        projected = rows
        for other in range(system.size):
            if other != v:
                projected = eliminate(projected, other)
        low = max((b / cs[v] for cs, b in projected if cs[v] < 0), default=F(-clip))
        high = min((b / cs[v] for cs, b in projected if cs[v] > 0), default=F(clip))
        unit = [F(int(i == v)) for i in range(system.size)]
        return any(
            search(rows + [(unit, F(k)), ([-u for u in unit], F(-k))], rest)
            for k in range(math.ceil(low), math.floor(high) + 1)
        )

    return search(dense(system), sorted(system.whole))


def number(text):
    """The rational that a canonical text stands for, or None."""
    if not isinstance(text, str) or len(text) > 1000:
        return None
    try:
        value = F(text)
    except (ValueError, ZeroDivisionError):
        return None
    return value if str(value) == text else None


def reference(system, node, added=()):
    """The refutation rules, restated recursively. Only for well-typed JSON trees."""
    rows = [dict(r.coefficients) for r in system.rows]
    bounds = [r.bound for r in system.rows]
    for coefficients, bound in added:
        rows.append(coefficients)
        bounds.append(bound)
    if set(node) == {"combine"}:
        indices = [i for i, _ in node["combine"]]
        multipliers = [number(m) for _, m in node["combine"]]
        if indices != sorted(set(indices)) or not all(0 <= i < len(rows) for i in indices):
            return False
        if not all(m is not None and m > 0 for m in multipliers):
            return False
        total = {}
        for i, m in zip(indices, multipliers, strict=True):
            for v, c in rows[i].items():
                total[v] = total.get(v, 0) + m * c
        bound = sum(m * bounds[i] for i, m in zip(indices, multipliers, strict=True))
        return not any(total.values()) and bound < 0
    if set(node) != {"split", "low", "high"}:
        return False
    v, c = node["split"][0], number(node["split"][1])
    if v not in system.whole or c is None or c.denominator != 1:
        return False
    return reference(system, node["low"], (*added, ({v: F(1)}, c))) and reference(
        system, node["high"], (*added, ({v: F(-1)}, -c - 1))
    )


def splits(node):
    return 0 if "combine" in node else 1 + splits(node["low"]) + splits(node["high"])


def combine(*indices, m=None):
    return {"combine": [[i, m[k] if m else "1"] for k, i in enumerate(indices)]}


def split(v, c, low, high):
    return {"split": [v, c], "low": low, "high": high}


# --- known refutations -------------------------------------------------------------------------------

QUARTERS = S(1, ([1], "3/4"), ([-1], "-1/4"), whole=[0])
QUARTERS_TREE = split(0, "0", combine(1, 2), combine(0, 2))
# x + y in [1/2, 3/4] with x, y >= 0 and whole: two nested splits, so path numbering matters.
NESTED = S(2, ([1, 1], "3/4"), ([-1, -1], "-1/2"), ([-1, 0], 0), ([0, -1], 0), whole=[0, 1])
NESTED_TREE = split(0, "0", split(1, "0", combine(1, 4, 5), combine(0, 2, 5)), combine(0, 3, 4))
# y = x, y in [1/4, 3/4], x whole and y real.
MIXED = S(2, ([-1, 1], 0), ([1, -1], 0), ([0, 1], "3/4"), ([0, -1], "-1/4"), whole=[0])
MIXED_TREE = split(0, "0", combine(0, 3, 4), combine(1, 2, 4))
SCALED = S(1, ([3], 1), ([-2], -1))
SCALED_TREE = combine(0, 1, m=["2", "3"])
NEGATIVE = S(1, ([1], "-5/4"), ([-1], "7/4"), whole=[0])
NEGATIVE_TREE = split(0, "-2", combine(1, 2), combine(0, 2))
EMPTY_ROW = S(1, ([0], -1))
TINY = F(1, 10**400)
HAIR = S(1, ([1], 0), ([-1], -TINY))
HUGE = S(2, ([10**400, 1], 0), ([-1, 0], -1), ([0, -1], 0))

KNOWN = {
    "quarters": (QUARTERS, QUARTERS_TREE),
    "nested": (NESTED, NESTED_TREE),
    "mixed": (MIXED, MIXED_TREE),
    "scaled": (SCALED, SCALED_TREE),
    "scaled-fractions": (SCALED, combine(0, 1, m=["1/3", "1/2"])),
    "negative-split": (NEGATIVE, NEGATIVE_TREE),
    "empty-row": (EMPTY_ROW, combine(0)),
    "tiny": (HAIR, combine(0, 1)),
    "huge": (HUGE, combine(0, 1, 2, m=["1", str(10**400), "1"])),
    "duplicate-rows": (S(1, ([1], 0), ([1], 0), ([-1], -1), ([-1], -1)), combine(1, 3)),
    "unused-split": (
        S(2, ([1, 0], 0), ([-1, 0], -1), whole=[1]),
        split(1, "7", combine(0, 1), combine(0, 1)),
    ),
    "same-variable-twice": (
        QUARTERS,
        split(0, "0", split(0, "0", combine(1, 2), combine(1, 2)), combine(0, 2)),
    ),
}


@pytest.mark.parametrize("name", KNOWN)
def test_known_refutations_are_accepted_and_left_unchanged(name):
    system, tree = KNOWN[name]
    before = copy.deepcopy(tree)
    assert reference(system, tree) and not solvable(system)  # the example itself is right
    assert check_refutation(system, tree) is True
    assert check_refutation(system, tree) is True and tree == before


# --- refutations that must be refused ----------------------------------------------------------------

POINT_ONE = S(1, ([1], 1), ([-1], -1), whole=[0])  # x = 1
POINT_ZERO = S(1, ([1], 0), ([-1], 0), whole=[0])  # x = 0

UNSOUND = {
    "negative-multiplier": (S(1, ([1], 1), ([1], 2)), combine(0, 1, m=["1", "-1"])),
    "coefficients-remain": (S(1, ([1], -1)), combine(0)),
    "bound-exactly-zero": (S(1, ([1], 0), ([-1], 0)), combine(0, 1)),
    "empty-row-zero": (S(1, ([0], 0)), combine(0)),
    "empty-row-positive": (S(0, ([], 1)), combine(0)),
    "empty-combination": (S(0), combine()),
    "split-on-real-unknown": (S(1, ([1], "3/4"), ([-1], "-1/4")), QUARTERS_TREE),
    # A fractional split value leaves the gap (1/2, 3/2), which holds the solution.
    "split-value-not-whole": (POINT_ONE, split(0, "1/2", combine(1, 2), combine(0, 2))),
    "split-value-a-third": (POINT_ONE, split(0, "1/3", combine(1, 2), combine(0, 2))),
    # In the high branch, index 3 would be the low branch's row if it were still there.
    "sibling-row-in-high": (POINT_ONE, split(0, "0", combine(1, 2), combine(2, 3))),
    "sibling-row-in-low": (POINT_ZERO, split(0, "0", combine(2, 3), combine(0, 2))),
    "row-beyond-path": (POINT_ONE, split(0, "0", combine(1, 2), combine(1, 3))),
    "negative-row-number": (S(1, ([1], 0), ([-1], -1)), combine(-2, -1)),
    "repeated-row": (SCALED, {"combine": [[0, "1"], [0, "1"], [1, "3"]]}),
    "rows-out-of-order": (SCALED, {"combine": [[1, "3"], [0, "2"]]}),
    "zero-multiplier": (S(1, ([1], 0), ([-1], -1), ([1], 5)), combine(0, 1, 2, m=["1", "1", "0"])),
    "true-as-variable": (
        S(2, ([0, 1], "3/4"), ([0, -1], "-1/4"), whole=[1]),
        split(True, "0", combine(1, 2), combine(0, 2)),
    ),
    "true-as-row": (SCALED, {"combine": [[0, "2"], [True, "3"]]}),
    "float-as-row": (SCALED, {"combine": [[0, "2"], [1.0, "3"]]}),
    "int-multiplier": (SCALED, {"combine": [[0, 2], [1, 3]]}),
    "int-split-value": (QUARTERS, split(0, 0, combine(1, 2), combine(0, 2))),
    "decimal-multiplier": (SCALED, combine(0, 1, m=["2.0", "3"])),
    "unreduced-multiplier": (SCALED, combine(0, 1, m=["4/2", "3"])),
    "minus-zero-split": (QUARTERS, split(0, "-0", combine(1, 2), combine(0, 2))),
    "both-kinds": (QUARTERS, {**QUARTERS_TREE, "combine": []}),
    "extra-key": (SCALED, {**SCALED_TREE, "note": "x"}),
    "extra-key-deep": (QUARTERS, split(0, "0", {**combine(1, 2), "note": 1}, combine(0, 2))),
    "missing-high": (QUARTERS, {"split": [0, "0"], "low": combine(1, 2)}),
    "long-split": (QUARTERS, {**QUARTERS_TREE, "split": [0, "0", "0"]}),
    "long-pair": (SCALED, {"combine": [[0, "2", "2"], [1, "3"]]}),
    "short-pair": (SCALED, {"combine": [[0], [1, "3"]]}),
    # These unpack into two good items, but are the wrong type.
    "dict-as-split": (QUARTERS, {**QUARTERS_TREE, "split": {0: 0, "0": 0}}),
    "dict-as-pair": (SCALED, {"combine": [{0: 0, "2": 0}, [1, "3"]]}),
}


@pytest.mark.parametrize("name", UNSOUND)
def test_wrong_refutations_are_refused(name):
    system, tree = UNSOUND[name]
    assert check_refutation(system, tree) is False


@pytest.mark.parametrize("k", [-3, -1, 0, 2])
def test_no_split_refutes_a_single_whole_point(k):
    """Every small split and combination over x = k: an off-by-one in either added row would let one in."""
    system = S(1, ([1], k), ([-1], -k), whole=[0])
    leaves = [combine(*ix) for ix in ((0, 1), (0, 2), (1, 2), (0, 3), (1, 3), (2, 3))]
    for c, low, high in product(range(k - 3, k + 4), leaves, leaves):
        assert check_refutation(system, split(0, str(c), low, high)) is False


def variants(system):
    """Each row dropped, loosened, or with one coefficient changed."""
    for i, r in enumerate(system.rows):
        changed = [None] + [Row(r.coefficients, r.bound + d) for d in (TINY, F(1, 4), F(1), F(50))]
        for v in range(system.size):
            old = dict(r.coefficients).get(v, F(0))
            changed += [
                row({**dict(r.coefficients), v: new}, r.bound) for new in (-old, F(0), old + 1, old * 2)
            ]
        for new in changed:
            rows = system.rows[:i] + (() if new is None else (new,)) + system.rows[i + 1 :]
            yield System(system.size, rows, system.whole)


@pytest.mark.parametrize("name", ["quarters", "nested", "mixed", "scaled", "negative-split", "tiny"])
def test_altered_systems_are_refuted_only_when_they_have_no_solution(name):
    system, tree = KNOWN[name]
    satisfiable = 0
    for altered in variants(system):
        accepted = check_refutation(altered, tree)
        assert accepted == reference(altered, tree), altered
        if solvable(altered):
            satisfiable += 1
            assert not accepted, altered
    assert satisfiable > 0


def mutants(system, node):
    """Well-typed changes to one place of a refutation."""
    if "combine" in node:
        pairs = node["combine"]
        for k, (i, m) in enumerate(pairs):
            for new in (i - 1, i + 1, -1, len(system.rows), len(system.rows) + 1, 10**30):
                yield {"combine": pairs[:k] + [[new, m]] + pairs[k + 1 :]}
            for new in ("0", "-1", "1", "2", "1/2", "-1/3", "1000000", str(-F(m))):
                yield {"combine": pairs[:k] + [[i, new]] + pairs[k + 1 :]}
            yield {"combine": pairs[:k] + pairs[k + 1 :]}
            yield {"combine": pairs[: k + 1] + pairs[k:]}
        yield {"combine": pairs[::-1]}
        yield {"combine": pairs + [[len(system.rows) + 2, "1"]]}
        yield split(0, "0", node, node)
        return
    v, c = node["split"]
    low, high = node["low"], node["high"]
    for new in (-1, *range(system.size + 1)):
        yield split(new, c, low, high)
    for new in (str(int(c) - 1), str(int(c) + 1), "1/2", str(-int(c) - 1)):
        yield split(v, new, low, high)
    yield from (split(v, c, high, low), split(v, c, low, low), split(v, c, high, high), low, high)
    for child in mutants(system, low):
        yield split(v, c, child, high)
    for child in mutants(system, high):
        yield split(v, c, low, child)


@pytest.mark.parametrize("name", KNOWN)
def test_altered_refutations_follow_the_rules(name):
    system, tree = KNOWN[name]
    loosened = [s for s in variants(system) if solvable(s)][::5] if name != "huge" else []
    for mutant in mutants(system, tree):
        assert check_refutation(system, mutant) == reference(system, mutant), mutant
        for altered in loosened:
            assert not check_refutation(altered, mutant), (altered, mutant)


JUNK = [None, True, False, 0.0, 1.5, math.nan, math.inf, "", "x", "1.0", "2/4", "+1", " 1", "1e3", "1/0"]
JUNK += ["1" * 5000, "1/" + "1" * 5000, -1, 10**100, b"1", [], {}, [0], [[0]], [[0, "1", "1"]], {1: 2}]


def replaced(node, value):
    """Every copy of node with one inner value, or node itself, replaced."""
    yield value
    keys = node.keys() if isinstance(node, dict) else range(len(node)) if isinstance(node, list) else []
    for key in keys:
        for inner in replaced(node[key], value):
            out = copy.copy(node)
            out[key] = inner
            yield out


@pytest.mark.parametrize("junk", JUNK, ids=lambda j: repr(j)[:20])
def test_junk_anywhere_in_a_refutation_gives_false(junk):
    for system, tree in (KNOWN["nested"], KNOWN["scaled"]):
        for broken in replaced(tree, junk):
            assert check_refutation(system, broken) is False, repr(broken)[:200]


def test_nesting_a_thousand_lists_gives_false():
    deep = []
    for _ in range(100_000):
        deep = [deep]
    for tree in (deep, {"combine": deep}, {"combine": [[deep, "1"]]}, split(deep, deep, deep, deep)):
        assert check_refutation(QUARTERS, tree) is False


def chain(depth, side):
    """A refutation of QUARTERS that is `depth` splits deep down one side."""
    if side == "high":  # path rows 2..k+1 are high rows, so the low row of split k is number 2 + k
        node = combine(0, 2)
        for k in reversed(range(depth)):
            node = split(0, "0", combine(1, 2 + k), node)
    else:
        node = combine(1, 2)
        for k in reversed(range(depth)):
            node = split(0, "0", node, combine(0, 2 + k))
    return node


@pytest.mark.parametrize("side", ["low", "high"])
def test_deep_trees_and_the_split_limit(side):
    assert check_refutation(QUARTERS, chain(3, side)) and reference(QUARTERS, chain(3, side))
    assert check_refutation(QUARTERS, chain(1000, side)) is True
    assert check_refutation(QUARTERS, chain(1001, side)) is False
    assert check_refutation(QUARTERS, chain(1001, side), max_splits=1001) is True
    assert check_refutation(QUARTERS, chain(5000, side)) is False


def test_the_split_limit_counts_all_branches():
    assert splits(NESTED_TREE) == 2
    assert check_refutation(NESTED, NESTED_TREE, max_splits=2) is True
    assert check_refutation(NESTED, NESTED_TREE, max_splits=1) is False
    assert check_refutation(QUARTERS, QUARTERS_TREE, max_splits=0) is False
    assert check_refutation(SCALED, SCALED_TREE, max_splits=0) is True


BALANCED = split(0, "0", *(split(0, "0", combine(i, 2), combine(i, 2)) for i in (1, 0)))


def spoiled(node):
    """Every copy of a tree with one leaf made wrong."""
    if "combine" in node:
        yield combine()
        return
    for side in ("low", "high"):
        for child in spoiled(node[side]):
            yield {**node, side: child}


# In the deep ones, many nodes are still waiting when a late leaf is reached.
@pytest.mark.parametrize("tree", [BALANCED, chain(5, "low"), chain(5, "high")], ids=["wide", "low", "high"])
def test_every_leaf_is_checked(tree):
    assert check_refutation(QUARTERS, tree) is True
    for bad in spoiled(tree):
        assert check_refutation(QUARTERS, bad) is False, bad


def test_the_split_limit_is_a_total_not_a_depth():
    assert check_refutation(QUARTERS, BALANCED, max_splits=3) is True
    assert check_refutation(QUARTERS, BALANCED, max_splits=2) is False


@pytest.fixture
def low_digit_limit():
    old = sys.get_int_max_str_digits()
    sys.set_int_max_str_digits(640)
    yield
    sys.set_int_max_str_digits(old)


def test_checkers_under_a_lowered_digit_limit(low_digit_limit):
    long = "1" * 700  # within the length limit of the text, beyond what int() will now read
    assert check_point(S(1), [long]) is False
    assert check_refutation(SCALED, combine(0, 1, m=[long, "3"])) is False
    assert check_refutation(QUARTERS, split(0, long, combine(1, 2), combine(0, 2))) is False


# --- points ------------------------------------------------------------------------------------------

BOX = S(2, ([1, 0], 3), ([-1, 0], 3), ([1, 1], "1/2"), whole=[0])


@pytest.mark.parametrize("point", [["0", "0"], ("3", "-5/2"), ["-3", "7/2"], ["0", "1/2"]])
def test_points_that_hold(point):
    assert check_point(BOX, point) is True


@pytest.mark.parametrize(
    "point",
    [
        ["4", "-9"],
        ["-4", "0"],
        ["0", str(F(1, 2) + TINY)],
        ["1/2", "0"],  # x[0] must be whole
        ["0"],
        ["0", "0", "0"],
        [],
        "00",
        {"0": 1, "1": 2},
        pytest.param({"0", "1"}, id="unordered-set"),
        None,
        0,
        [0, 0],
        [False, "0"],
        ["0", 0.0],
        ["0", None],
        ["0", math.nan],
        ["0", F(0)],
        ["0", "0.0"],
        ["0", "0.5"],
        ["0", "2/4"],
        ["0", "-0"],
        ["0", "00"],
        ["0", "+0"],
        ["0", " 0"],
        ["0", "0\n"],
        ["0", "nan"],
        ["0", "-1e3"],
        ["0", "-1_000"],
        ["0", "0/1"],
        ["0", "-" + "1" * 5000],
        ["0", ["0"]],
    ],
    ids=lambda p: repr(p)[:30],
)
def test_points_that_do_not_hold(point):
    assert check_point(BOX, point) is False


def test_points_of_systems_with_no_unknowns():
    assert check_point(System(0, ()), []) is True and check_point(System(0, ()), ()) is True
    assert check_point(S(0, ([], 0)), []) is True
    assert check_point(S(0, ([], -1)), []) is False
    assert check_point(System(0, ()), ["0"]) is False


# --- hostile values ----------------------------------------------------------------------------------


class Liar(list):
    """Holds one thing and iterates over another."""

    def __init__(self, held, shown):
        super().__init__(held)
        self.shown = shown

    def __iter__(self):
        return iter(self.shown)


class Trap:
    def __hash__(self):
        return hash("combine")

    def __eq__(self, other):
        raise RuntimeError("compared")


PROOF = SCALED_TREE["combine"]


@pytest.mark.parametrize(
    "check, system, value",
    [
        (check_point, BOX, Liar(["9", "9"], ["0", "0"])),
        (check_point, BOX, Liar(["0", "0"], itertools.cycle(["0"]))),  # never ends
        (check_refutation, SCALED, {"combine": Liar([], PROOF)}),
        (check_refutation, SCALED, {"combine": Liar(PROOF, itertools.cycle(PROOF))}),
        (check_refutation, SCALED, {"combine": [Liar([9, "9"], PROOF[0]), PROOF[1]]}),
        (check_refutation, QUARTERS, {**QUARTERS_TREE, "split": Liar([9, "9"], [0, "0"])}),
        (check_refutation, SCALED, {"combine": tuple(PROOF)}),
        (check_refutation, SCALED, {"combine": [tuple(PROOF[0]), PROOF[1]]}),
        (check_refutation, SCALED, OrderedDict(SCALED_TREE)),
        (check_refutation, QUARTERS, {Trap(): []}),
        (check_refutation, QUARTERS, {Trap(): 0, "low": 0, "high": 0}),
        (check_refutation, QUARTERS, split(0, "0", {Trap(): []}, combine(0, 2))),
    ],
    ids=[
        "point",
        "endless-point",
        "combine",
        "endless-combine",
        "pair",
        "split",
        "tuple",
        "tuple-pair",
        "dict-kind",
        "key",
        "keys",
        "deep-key",
    ],
)
def test_hostile_objects_give_false(check, system, value):
    assert check(system, value) is False


# --- building systems --------------------------------------------------------------------------------


def test_row_sorts_and_drops_zeros():
    assert row({2: F(1), 1: F(0), 0: F(-1, 2)}, F(3)) == Row(((0, F(-1, 2)), (2, F(1))), F(3))
    assert row({0: F(0)}, F(-1)) == Row((), F(-1))


ONE = F(1)


@pytest.mark.parametrize(
    "size, coefficients, bound, whole",
    [
        (1, ((1, ONE),), ONE, ()),
        (1, ((-1, ONE),), ONE, ()),
        (0, ((0, ONE),), ONE, ()),
        (2, ((1, ONE), (0, ONE)), ONE, ()),
        (2, ((0, ONE), (0, ONE)), ONE, ()),
        (1, ((0, F(0)),), ONE, ()),
        (1, ((0, 1),), ONE, ()),
        (1, ((0, 1.0),), ONE, ()),
        (1, ((0, True),), ONE, ()),
        (1, ((0, ONE),), 1, ()),
        (1, ((0, ONE),), 1.0, ()),
        (1, ((0, ONE),), True, ()),
        (1, (), ONE, (1,)),
        (1, (), ONE, (-1,)),
    ],
)
def test_invalid_systems_are_refused(size, coefficients, bound, whole):
    with pytest.raises(ValidationError) as caught:
        System(size, (Row(coefficients, bound),), frozenset(whole))
    assert caught.value.code == "system_invalid"


FINE = Row(((0, ONE),), ONE)


@pytest.mark.parametrize(
    "size, rows, whole",
    [
        (True, (FINE,), frozenset()),
        (-1, (), frozenset()),
        (1, [FINE], frozenset()),
        (1, ((((0, ONE),), ONE),), frozenset()),
        (1, (Row([(0, ONE)], ONE),), frozenset()),
        (1, (FINE,), {0}),
        (2, (Row(((True, ONE),), ONE),), frozenset()),
        (2, (FINE,), frozenset({True})),
    ],
    ids=[
        "bool-size",
        "negative-size",
        "list-rows",
        "non-row",
        "list-terms",
        "set-whole",
        "bool-term",
        "bool",
    ],
)
def test_wrongly_typed_systems_are_refused(size, rows, whole):
    with pytest.raises(ValidationError) as caught:
        System(size, rows, whole)
    assert caught.value.code == "system_invalid"


# --- finding -----------------------------------------------------------------------------------------


def checked(system, found):
    """The verdict of a finished search, with its proof confirmed here."""
    assert found.detail == ""
    if found.verdict is Verdict.SAT:
        assert found.refutation is None and len(found.point) == system.size
        assert all(number(text) is not None for text in found.point)
        assert holds(system, [F(text) for text in found.point]), (system, found)
        assert check_point(system, found.point) is True
    else:
        assert found.verdict is Verdict.UNSAT and found.point is None, (system, found)
        assert json.loads(json.dumps(found.refutation)) == found.refutation
        assert reference(system, found.refutation), (system, found)
        assert check_refutation(system, found.refutation) is True
    return found.verdict


def random_system(rng, size, whole, box=None, slab=False):
    values = [F(n, d) for n in (-3, -2, -1, 1, 2, 3) for d in (1, 1, 2, 3)]
    rows = []
    for _ in range(rng.randint(1, 5)):
        coefficients = {v: rng.choice(values) for v in range(size) if rng.random() < 0.8}
        rows.append(row(coefficients, F(rng.randint(-8, 8), rng.choice([1, 2, 3, 4, 7]))))
    if rng.random() < 0.15:
        rows.append(rng.choice(rows))
    if slab and rng.random() < 0.5:  # a thin slice, which often holds real points but no whole ones
        a = {v: F(rng.choice([-3, -2, 2, 3, 5])) for v in range(size)}
        middle = F(2 * rng.randint(-4, 4) + 1, 2)
        rows += [row(a, middle + F(1, 4)), row({v: -c for v, c in a.items()}, F(1, 4) - middle)]
    for v in range(size if box else 0):
        rows += [row({v: ONE}, F(box)), row({v: -ONE}, F(box))]
    rng.shuffle(rows)
    return System(size, tuple(rows), frozenset(whole))


def test_random_real_systems_agree_with_elimination():
    rng = random.Random(101)
    seen = {Verdict.SAT: 0, Verdict.UNSAT: 0}
    for _ in range(250):
        size = rng.randint(1, 3)
        system = random_system(rng, size, (), box=rng.choice([None, 2]))
        verdict = checked(system, solve(system))
        assert (verdict is Verdict.SAT) == real_solvable(dense(system), size), system
        seen[verdict] += 1
    assert min(seen.values()) > 40  # unbounded and bounded systems, both outcomes


def test_random_whole_systems_agree_with_enumeration():
    rng = random.Random(202)
    seen = {"sat": 0, "unsat": 0, "split": 0}
    for _ in range(200):
        size = rng.randint(1, 3)
        system = random_system(rng, size, range(size), box=3, slab=True)
        expected = any(holds(system, [F(n) for n in x]) for x in product(range(-3, 4), repeat=size))
        found = solve(system)
        assert (checked(system, found) is Verdict.SAT) == expected, system
        seen["sat" if expected else "unsat"] += 1
        if not expected and real_solvable(dense(system), size):
            assert "split" in found.refutation
            seen["split"] += 1
    assert min(seen.values()) > 10, seen


def test_random_mixed_systems_agree_with_the_oracle():
    rng = random.Random(303)
    split_cases = 0
    for _ in range(150):
        size = rng.randint(2, 3)
        system = random_system(rng, size, rng.sample(range(size), rng.randint(1, size - 1)), box=2, slab=True)
        found = solve(system)
        assert (checked(system, found) is Verdict.SAT) == solvable(system), system
        if found.verdict is Verdict.UNSAT and splits(found.refutation):
            split_cases += 1
            used = splits(found.refutation)
            assert solve(system, max_splits=used) == found
            assert check_refutation(system, found.refutation, max_splits=used - 1) is False
            for altered in list(variants(system))[::7]:
                if check_refutation(altered, found.refutation):
                    assert not solvable(altered), altered
    assert split_cases > 3


@pytest.mark.parametrize(
    "system, verdict",
    [
        (System(0, ()), Verdict.SAT),
        (S(0, ([], 0)), Verdict.SAT),
        (S(0, ([], -1)), Verdict.UNSAT),
        (S(1, ([0], -TINY)), Verdict.UNSAT),
        (S(1, ([-1], -5)), Verdict.SAT),
        (S(1, ([-2], -5), whole=[0]), Verdict.SAT),
        (S(2, ([2, -2], 1), ([-2, 2], -1)), Verdict.SAT),
        (S(2, ([1, 1], "1/2"), ([0, 1], "1/4"), ([0, -1], 0), whole=[0]), Verdict.SAT),
        (HAIR, Verdict.UNSAT),
        (HUGE, Verdict.UNSAT),
        (S(1, ([1], 10**400), ([-1], -(10**400)), whole=[0]), Verdict.SAT),
        (S(1, ([1], TINY), ([-1], -TINY)), Verdict.SAT),
        (S(1, ([1], TINY), ([-1], -TINY), whole=[0]), Verdict.UNSAT),
        (S(2, ([1, 1], 0), ([-1, -1], 0), whole=[0, 1]), Verdict.SAT),
        (S(2, ([1, 1], 0), ([-1, -1], -TINY)), Verdict.UNSAT),
        *[(system, Verdict.UNSAT) for system, _ in KNOWN.values()],
    ],
)
def test_chosen_systems(system, verdict):
    assert checked(system, solve(system)) is verdict


def test_no_rows_gives_the_origin():
    assert solve(System(3, ())).point == ("0", "0", "0")
    assert solve(System(2, (), frozenset({0, 1}))).point == ("0", "0")
    assert solve(System(0, ())).point == ()


@pytest.mark.parametrize(
    "pins, chosen",
    [
        (["1/2", "1/2"], [0, "0"]),  # a tie: lowest index
        (["1/2", "9/10"], [1, "0"]),  # nearest a whole number first
        (["7/3", "1/4"], [1, "0"]),
        (["1/2", "-1/10"], [1, "-1"]),  # at the floor
        (["2", "-7/2"], [1, "-4"]),  # a whole value is never split on
    ],
)
def test_the_choice_of_split(pins, chosen):
    system = S(2, ([1, 0], pins[0]), ([-1, 0], -F(pins[0])), ([0, 1], pins[1]), ([0, -1], -F(pins[1])))
    system = System(2, system.rows, frozenset({0, 1}))
    found = solve(system)
    assert checked(system, found) is Verdict.UNSAT
    assert found.refutation["split"] == chosen


def no_answer(found, verdict, detail):
    assert (found.verdict, found.detail) == (verdict, detail)
    assert found.point is None and found.refutation is None


# 2x - 2y = 1 over whole numbers: the relaxation is a whole line, so splitting never ends.
ENDLESS = S(2, ([2, -2], 1), ([-2, 2], -1), whole=[0, 1])


@pytest.mark.parametrize("max_splits", [0, 1, 7, 60])
def test_too_many_splits(max_splits):
    no_answer(solve(ENDLESS, max_splits=max_splits), Verdict.UNKNOWN, "too_many_splits")


def test_too_many_splits_with_a_limit_of_a_thousand():
    no_answer(solve(ENDLESS, timeout_seconds=120), Verdict.UNKNOWN, "too_many_splits")


@pytest.mark.parametrize("system, needed", [(QUARTERS, 1), (NESTED, 2), (MIXED, 1)])
def test_the_split_limit_in_finding(system, needed):
    found = solve(system, max_splits=needed)
    assert checked(system, found) is Verdict.UNSAT and splits(found.refutation) == needed
    no_answer(solve(system, max_splits=needed - 1), Verdict.UNKNOWN, "too_many_splits")


def depth(node):
    return 0 if "combine" in node else 1 + max(depth(node["low"]), depth(node["high"]))


def test_the_split_limit_in_finding_is_a_total_not_a_depth():
    units = [[int(i == v) for i in range(3)] for v in range(3)]  # x + y + z = 3/2, each 0 or 1
    system = S(
        3,
        ([2, 2, 2], 3),
        ([-2, -2, -2], -3),
        *[(u, 1) for u in units],
        *[([-c for c in u], 0) for u in units],
        whole=[0, 1, 2],
    )
    found = solve(system)
    used = splits(found.refutation)
    assert checked(system, found) is Verdict.UNSAT and used > depth(found.refutation)
    assert solve(system, max_splits=used) == found
    no_answer(solve(system, max_splits=used - 1), Verdict.UNKNOWN, "too_many_splits")


@pytest.mark.parametrize(
    "system",
    [
        S(3, ([F(-7, 3), 5, F(1, 2)], "37/4"), ([F(7, 3), -5, F(-1, 2)], "-37/4"), whole=[0, 1]),
        S(3, ([2, -2, 1], 1), ([-2, 2, -1], -1), ([0, 0, 1], 1), ([0, 0, -1], 0), whole=[0, 1, 2]),
    ],
    ids=["mixed", "whole"],
)
def test_an_endless_branch_does_not_hide_a_solution(system):
    assert checked(system, solve(system)) is Verdict.SAT


@pytest.mark.parametrize(
    "reason, verdict, detail",
    [
        ("(incomplete (theory arithmetic))", Verdict.UNKNOWN, "solver_gave_up"),
        ("max. memory exceeded", Verdict.UNKNOWN, "solver_gave_up"),
        ("canceled", Verdict.TIMEOUT, "timeout"),
        ("timeout", Verdict.TIMEOUT, "timeout"),
    ],
)
def test_z3_answering_unknown(monkeypatch, reason, verdict, detail):
    import z3

    monkeypatch.setattr(z3.Solver, "check", lambda self, *args: z3.unknown)
    monkeypatch.setattr(z3.Solver, "reason_unknown", lambda self: reason)
    no_answer(solve(BOX), verdict, detail)


def test_z3_raising(monkeypatch):
    import z3

    def check(self, *args):
        raise z3.Z3Exception("invented failure")

    monkeypatch.setattr(z3.Solver, "check", check)
    no_answer(solve(BOX), Verdict.UNKNOWN, "solver_gave_up")


# x = 10**600 * y and y = 10**600: every input is short, the only point is not.
GROWS = S(2, ([1, -(10**600)], 0), ([-1, 10**600], 0), ([0, 1], 10**600), ([0, -1], -(10**600)))


def test_a_long_z3_answer_from_short_inputs():
    no_answer(solve(GROWS), Verdict.UNKNOWN, "number_too_long")


@pytest.mark.parametrize(
    "system",
    [GROWS, S(1, ([1], 10**700), ([-1], -(10**700))), S(2, ([10**700, 1], 0), ([-1, 0], -1), ([0, -1], 0))],
    ids=["answer", "point", "multiplier"],
)
def test_finding_under_a_lowered_digit_limit(low_digit_limit, system):
    no_answer(solve(system), Verdict.UNKNOWN, "number_too_long")


def test_timeout_covers_what_bounds_alone_would_settle():
    no_answer(solve(SCALED, timeout_seconds=1e-9), Verdict.TIMEOUT, "timeout")


@pytest.mark.parametrize("timeout", [1e-9, 0.2])
def test_timeout_covers_the_whole_search(timeout):
    no_answer(solve(ENDLESS, timeout_seconds=timeout, max_splits=10**9), Verdict.TIMEOUT, "timeout")


@pytest.mark.parametrize("timeout", [0, -1, math.nan, math.inf, True])
def test_invalid_timeouts_are_refused(timeout):
    with pytest.raises(ValidationError) as caught:
        solve(SCALED, timeout_seconds=timeout) if timeout is not True else find(SCALED, timeout_seconds=True)
    assert caught.value.code == "invalid_timeout"


@pytest.mark.parametrize(
    "system",
    [
        S(1, ([1], 10**1200), ([-1], -(10**1200))),  # the only point is too long to read back
        S(1, ([1], 10**5000), ([-1], -(10**5000))),  # too long to write at all
        S(1, ([1], F(1, 10**5000)), ([-1], F(-1, 10**5000))),
        S(2, ([10**2500, 1], 0), ([-1, 0], -1), ([0, -1], 0)),  # some multiplier must be too long
        S(2, ([10**5000, 1], 0), ([-1, 0], -1), ([0, -1], 0)),
    ],
    ids=["point", "point-unwritable", "point-tiny", "multiplier", "multiplier-unwritable"],
)
def test_numbers_too_long_to_record(system):
    no_answer(solve(system), Verdict.UNKNOWN, "number_too_long")


@pytest.mark.parametrize("name, system", [("check_point", BOX), ("check_refutation", SCALED)])
def test_a_certificate_that_fails_its_check_is_never_returned(monkeypatch, name, system):
    monkeypatch.setattr(linear, name, lambda *args, **kwargs: False)
    with pytest.raises(BettongError) as caught:
        solve(system)
    assert caught.value.code == "certificate_invalid"


def test_the_same_input_gives_the_same_output():
    def run():
        rng = random.Random(404)
        systems = [random_system(rng, 3, (0, 2), box=2) for _ in range(25)]
        return [solve(system, max_splits=50) for system in [*systems, ENDLESS, NESTED, BOX]]

    first = run()
    solve(S(2, ([1, 1], "5/7"), ([-1, 0], 0), whole=[1]))  # unrelated work in between
    assert repr(run()) == repr(first)


def test_global_z3_parameters_do_not_change_the_result():
    import z3

    expected = solve(NESTED), solve(BOX)
    z3.set_param("model", False)
    try:
        assert (solve(NESTED), solve(BOX)) == expected
    finally:
        z3.reset_params()


# --- without Z3 --------------------------------------------------------------------------------------

SETTLED = {
    "crossed-bounds": S(1, ([2], 0), ([-3], -1)),
    "tightest-bounds": S(1, ([1], 5), ([1], 0), ([-1], -1), ([-1], 10)),
    "crossed-by-a-hair": HAIR,
    # A row on two unknowns: only the tightest of the three bounds on x (the middle one) refutes it.
    "tightest-upper": S(2, ([-1, -1], -3), ([1, 0], 5), ([1, 0], 1), ([1, 0], 3), ([0, 1], 1)),
    "tightest-lower": S(2, ([1, 1], 1), ([-1, 0], 5), ([-1, 0], -1), ([-1, 0], 0), ([0, -1], -1)),
    "row-over-lower-bounds": S(2, ([1, 1], 1), ([-1, 0], -1), ([0, -1], -1)),
    "row-over-mixed-bounds": S(2, ([1, -1], -10), ([-1, 0], 0), ([0, 1], 5), whole=[0, 1]),
    "empty-row": S(2, ([1, 1], 4), ([0, 0], -1)),
}
NEEDS_Z3 = {
    "no-bounds": S(2, ([1, 1], 0), ([-1, -1], -1)),
    "needs-a-split": QUARTERS,
    "satisfiable": S(1, ([1], 1)),
}


@pytest.fixture
def no_z3(monkeypatch):
    monkeypatch.setitem(sys.modules, "z3", None)


@pytest.mark.parametrize("name", SETTLED)
def test_bounds_alone_settle_without_z3(no_z3, name):
    found = solve(SETTLED[name])
    assert checked(SETTLED[name], found) is Verdict.UNSAT and "combine" in found.refutation


@pytest.mark.parametrize("name", NEEDS_Z3)
def test_missing_z3_is_reported(no_z3, name):
    with pytest.raises(PreconditionError) as caught:
        solve(NEEDS_Z3[name])
    assert caught.value.code == "solver_missing"


def test_bounds_settle_the_nodes_below_the_root(monkeypatch):
    import z3

    real, calls = z3.Solver.check, []
    monkeypatch.setattr(z3.Solver, "check", lambda self, *args: calls.append(1) or real(self, *args))
    assert checked(QUARTERS, solve(QUARTERS)) is Verdict.UNSAT
    assert len(calls) == 1


def test_checking_in_a_process_where_z3_cannot_be_imported():
    script = """
import sys
from fractions import Fraction as F
sys.modules["z3"] = None
from bettong.linear import System, check_point, check_refutation, row
s = System(1, (row({0: F(1)}, F(3, 4)), row({0: F(-1)}, F(-1, 4))), frozenset({0}))
low, high = {"combine": [[1, "1"], [2, "1"]]}, {"combine": [[0, "1"], [2, "1"]]}
assert check_refutation(s, {"split": [0, "0"], "low": low, "high": high}) is True
assert check_refutation(s, {"split": [0, "0"], "low": low, "high": low}) is False
assert check_point(System(1, s.rows), ["1/2"]) is True
assert check_point(s, ["1/2"]) is False
assert sys.modules["z3"] is None
"""
    done = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr


# --- the faster ways against the plain ones ----------------------------------------------------------

PLUS, MINUS = linear._ONE, linear._MINUS  # the very objects a shortcut looks for


def plain_from_bounds(rows):
    """Every row against the tightest one-unknown rows, those rows first: no shortcut."""
    upper, lower = {}, {}
    for index, r in enumerate(rows):
        if len(r.coefficients) == 1:
            v, a = r.coefficients[0]
            limit, side = r.bound / a, upper if a > 0 else lower
            if v not in side or (limit < side[v][0] if a > 0 else limit > side[v][0]):
                side[v] = limit, index, a
    for index, r in sorted(enumerate(rows), key=lambda item: len(item[1].coefficients) != 1):
        if all(v in (lower if a > 0 else upper) for v, a in r.coefficients):
            used = [(a, *(lower if a > 0 else upper)[v]) for v, a in r.coefficients]
            if sum(a * limit for a, limit, _, _ in used) > r.bound:
                return sorted([(index, F(1)), *((other, -a / b) for a, _, other, b in used)])
    return None


def test_contradictions_from_bounds_are_those_of_the_plain_search():
    rng = random.Random(201)
    seen = Counter()
    for _ in range(6000):
        size = rng.randint(2, 4)
        rows = list(random_system(rng, size, ()).rows)
        for _ in range(rng.randint(1, 6)):
            v, bound = rng.randrange(size), F(rng.randint(-4, 4), rng.choice([1, 2]))
            rows.append(Row(((v, rng.choice([PLUS, MINUS, F(1), F(-1)])),), bound))
        for _ in range(rng.randint(0, 3)):
            rows.append(linear._at_most(*rng.sample(range(size), 2)))
        rng.shuffle(rows)
        found = linear._from_bounds(tuple(rows))
        assert found == plain_from_bounds(rows), rows
        seen[found is None] += 1
    assert min(seen.values()) > 500, seen


def test_whole_number_sums_accept_what_fraction_sums_accept():
    rng = random.Random(202)
    seen = Counter()
    for _ in range(3000):
        base = random_system(rng, rng.randint(1, 3), ()).rows
        factors = [F(rng.randint(1, 5), rng.choice([1, 2, 3, 7, 10**30 + 7])) for _ in base]
        # The negation of a positive multiple of each row, so that some combinations cancel exactly.
        opposite = [
            row({v: -f * a for v, a in r.coefficients}, -f * r.bound - rng.choice([0, 0, 1, -1, TINY]))
            for r, f in zip(base, factors, strict=True)
        ]
        system = System(3, base + tuple(opposite))
        i = rng.randrange(len(base))
        for m in (factors[i], factors[i] + TINY, factors[i] * 2):
            tree = {"combine": [[i, str(m)], [len(base) + i, "1"]]}
            accepted = check_refutation(system, tree)
            assert accepted == reference(system, tree), (system, tree)
            seen[accepted] += 1
        indices = sorted(rng.sample(range(len(system.rows)), rng.randint(1, len(system.rows))))
        tree = {"combine": [[i, str(F(rng.randint(1, 4), rng.randint(1, 4)))] for i in indices]}
        assert check_refutation(system, tree) == reference(system, tree), (system, tree)
    assert min(seen.values()) > 1000, seen
