"""The proven Lean checker and linear.check_answer give the same answer, on good and altered certificates.

Skipped when the Lean program is not built (`make lean`); BETTONG_LEAN_REQUIRED=1 makes that a failure.
The problems are random but seeded, and every certificate comes from solve_problem before it is altered.
"""

from __future__ import annotations

import copy
import json
import math
import os
import random
import subprocess
import sys
import time
from collections import Counter
from collections.abc import Callable
from fractions import Fraction as F
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from test_rules import EXACT, eq, f, num, over, reading, record, reported, rules_for, word

from bettong.errors import ValidationError
from bettong.evidence import ask_second
from bettong.linear import Equation, Extreme, Problem, Value, check_answer, solve_problem
from bettong.rules import check_decision, checker_questions, decide

PROGRAM = Path(__file__).resolve().parents[1] / "lean" / ".lake" / "build" / "bin" / "bettong-check"

Question = dict[str, Any]
Lean = Callable[[list[bytes]], list[bool]]


@pytest.fixture
def lean() -> Lean:
    if not PROGRAM.is_file():
        reason = f"the Lean checker is not built at {PROGRAM}; run `make lean`"
        if os.environ.get("BETTONG_LEAN_REQUIRED") == "1":
            pytest.fail(reason)
        pytest.skip(reason)

    def run(lines: list[bytes]) -> list[bool]:
        """One process for all lines: one answer for each, in order."""
        data = b"".join(line + b"\n" for line in lines)
        done = subprocess.run([PROGRAM], input=data, capture_output=True, timeout=120, check=True)
        answers = done.stdout.split()
        assert len(answers) == len(lines) and set(answers) <= {b"true", b"false"}
        return [answer == b"true" for answer in answers]

    return run


def question(
    values: list[Any], extremes: list[Any], equations: list[Any], verdict: str, certificate: Any
) -> Question:
    problem = {"values": values, "extremes": extremes, "equations": equations}
    head = {"problem": problem, "verdict": verdict, "certificate": certificate}
    return {**head, "max_cases": 1000, "max_splits": 1000}


def problem_of(data: Question) -> Problem:
    """The Problem a line states. Every number in it is canonical text here; indices are passed on as they are."""

    def limit(text: str | None) -> F | None:
        return None if text is None else F(text)

    def terms(pairs: list[Any]) -> tuple[tuple[int, F], ...]:
        return tuple((number, F(factor)) for number, factor in pairs)

    return Problem(
        tuple(Value(limit(low), limit(high), whole) for low, high, whole in data["values"]),
        tuple(Extreme(kind, tuple(members)) for kind, members in data["extremes"]),
        tuple(Equation(r, terms(v), terms(e), F(c)) for r, v, e, c in data["equations"]),
    )


def filled(asked: Question) -> Question:
    """The problem of a line with "sums" added to its constants, for well-formed lines only."""
    if "sums" not in asked:
        return asked["problem"]

    def total(part: list[Any]) -> F:
        factor, table, field, filters, ranges = part
        found = F()
        for numbers, codes in asked["tables"][table]:
            if any(f[0] == "code" and codes[f[1]] in f[3] for f in filters):
                continue
            if any(f[0] == "present" and numbers[f[1]] is None for f in filters):
                continue
            read = [f[1] for f in filters if f[0] == "present"] + [i for r in ranges for i in r[:2]] + [field]
            if any(numbers[i] is False for i in read if i is not None):
                raise ValueError("a text that is no number is read")  # F(False) would be 0
            values = [F(numbers[a]) - (0 if b is None else F(numbers[b])) for a, b, _, _ in ranges]
            bounds = [r[2:] for r in ranges]
            if all(
                (lo is None or F(lo) <= v) and (hi is None or v <= F(hi))
                for v, (lo, hi) in zip(values, bounds, strict=True)
            ):
                found += 1 if field is None else F(numbers[field])
        return F(factor) * found

    equations = [
        [*equation[:3], str(F(equation[3]) + sum(map(total, parts), F()))]
        for equation, parts in zip(asked["problem"]["equations"], asked["sums"], strict=True)
    ]
    return {**asked["problem"], "equations": equations}


def python_answer(asked: Question) -> bool:
    try:
        problem = problem_of(filled(asked))
    except (ValidationError, ValueError):
        return False
    limits = {key: asked[key] for key in ("max_cases", "max_splits")}
    return check_answer(problem, asked["verdict"], asked["certificate"], **limits)


def both(lean: Lean, questions: list[Question]) -> list[bool]:
    """Return the answers of the questions, after requiring that the two checkers agree on every one."""
    lines = [json.dumps(asked) for asked in questions]
    theirs = lean([line.encode() for line in lines])
    ours = [python_answer(asked) for asked in questions]
    differ = [(line, py, ln) for line, py, ln in zip(lines, ours, theirs, strict=True) if py != ln]
    assert not differ, f"{len(differ)} differ; shortest (line, python, lean): {min(differ, key=str)}"
    return ours


# --- random problems ---------------------------------------------------------------------------------


def number(rng: random.Random) -> F:
    return F(rng.randint(-6, 6), rng.choice([1, 1, 2, 3]))


def random_problem(rng: random.Random) -> Question:
    """Small: up to 4 values (real or whole, limits on both sides, one or none), 3 extremes, 2 equations."""
    size = rng.randint(1, 4)
    values = []
    for _ in range(size):
        low, high = number(rng), number(rng)
        if rng.random() < 0.95:
            low, high = min(low, high), max(low, high)
        limits = [None if rng.random() < 0.12 else str(x) for x in (low, high)]
        values.append([*limits, rng.random() < 0.4])
    count = rng.choice([0, 0, 1, 1, 2, 3])
    extremes = [
        [rng.choice(["max", "min"]), rng.sample(range(size), rng.randint(1, size))] for _ in range(count)
    ]
    equations = [
        [
            rng.choice(["=", "=", "<=", ">="]),
            [[i, str(number(rng))] for i in rng.choices(range(size), k=rng.randint(0, size))],
            [[j, str(rng.choice([F(1), F(-1), number(rng)]))] for j in range(count)],
            str(number(rng)),
        ]
        for _ in range(rng.randint(1, 2))
    ]
    return {"values": values, "extremes": extremes, "equations": equations}


def parity_problem(rng: random.Random) -> Question:
    """Whole values and one equation with whole factors: often only splits can decide it."""
    size = rng.randint(2, 3)
    values = [["0", str(rng.randint(2, 6)), True] for _ in range(size)]
    extremes = [["max", list(range(size))]] if rng.random() < 0.4 else []
    factors = [[i, str(rng.choice([2, 3, 4, 6, -2]))] for i in range(size)]
    of_extreme = [[0, rng.choice(["2", "-2"])]] if extremes else []
    equation = ["=", factors, of_extreme, str(F(-rng.randint(1, 15), rng.choice([1, 1, 2])))]
    return {"values": values, "extremes": extremes, "equations": [equation]}


def certified(rng: random.Random, count: int) -> list[Question]:
    """Return count questions whose certificate the solver found, so that the answer is true."""
    found: list[Question] = []
    while len(found) < count:
        data = (parity_problem if rng.random() < 0.15 else random_problem)(rng)
        answer = solve_problem(problem_of(data), timeout_seconds=30, max_splits=30)
        if answer.certificate is None:
            assert answer.detail == "too_many_splits", answer  # a timeout would change the sample
            continue
        verdict = str(answer.verdict.value)
        found.append(question(**data, verdict=verdict, certificate=answer.certificate))
    return found


# --- alterations -------------------------------------------------------------------------------------

# Not canonical rational text, or not text at all.
BAD = ["1.0", "2/8", "+1", "-0", "5/1", "01", "1_0", " 1", "", "1/0", "1/-2", "--1", "\u0661", 1, None, True]


def nudge(rng: random.Random, text: str) -> str:
    return str(F(text) + rng.choice([1, -1, F(1, 2), F(-1, 7), F(1, 1000)]))


def nodes(tree: Any) -> list[dict[str, Any]]:
    """Every node of a tree as solve_problem returns it, the root first."""
    return [tree] + (nodes(tree["low"]) + nodes(tree["high"]) if "split" in tree else [])


def alter_problem(rng: random.Random, asked: Question) -> None:
    problem = asked["problem"]
    values, extremes = problem["values"], problem["extremes"]
    equation = rng.choice(problem["equations"])
    value = rng.choice(values)
    kinds = ["constant", "relation", "limit", "whole", "factor", "index", "repeat term"]
    kind = rng.choice(kinds + (["kind", "members"] if extremes else []))
    terms = equation[1] + equation[2]
    if kind == "constant":
        equation[3] = nudge(rng, equation[3])
    elif kind == "relation":
        equation[0] = rng.choice(["=", "<=", ">=", "<"])
    elif kind == "limit":
        side = rng.randint(0, 1)
        if value[side] is None:
            value[side] = str(number(rng))
        else:
            value[side] = None if rng.random() < 0.3 else nudge(rng, value[side])
    elif kind == "whole":
        value[2] = not value[2]
    elif kind == "factor" and terms:
        term = rng.choice(terms)
        term[1] = nudge(rng, term[1])
    elif kind == "index" and terms:
        rng.choice(terms)[0] = rng.choice([-1, 0, 1, len(values), 10**30, True])
    elif kind == "repeat term" and equation[1]:  # the same sum, written as two like terms
        term = rng.choice(equation[1])
        equation[1].append([term[0], str(F(term[1]) - 1)])
        term[1] = "1"
    elif kind == "kind":
        extreme = rng.choice(extremes)
        extreme[0] = "min" if extreme[0] == "max" else "max"
    elif kind == "members":
        members = rng.choice(extremes)[1]
        change = rng.choice(["order", "add", "drop"])
        if change == "order":
            rng.shuffle(members)
        elif change == "add":
            members.append(rng.randint(-1, len(values)))  # often a repeated or unknown member
        else:
            members.pop()


def alter_point(rng: random.Random, asked: Question) -> None:
    point = asked["certificate"]["point"]
    change = rng.choice(["nudge", "nudge", "nudge", "bad", "longer", "shorter"])
    if change == "longer" or not point:
        point.append("0")
    elif change == "shorter":
        point.pop()
    else:
        i = rng.randrange(len(point))
        point[i] = nudge(rng, point[i]) if change == "nudge" else rng.choice(BAD)


def alter_multiplier(rng: random.Random, asked: Question) -> None:
    leaves = [n for tree in asked["certificate"]["cases"] for n in nodes(tree) if "combine" in n]
    terms = rng.choice(leaves)["combine"]
    term = rng.choice(terms)
    change = rng.choice(
        ["scale all", "value", "bad", "row", "bad row", "reverse", "repeat", "drop", "long", "idle row"]
    )
    if change == "scale all":  # still a proof
        factor = F(rng.randint(1, 9), rng.randint(1, 9))
        for each in terms:
            each[1] = str(F(each[1]) * factor)
    elif change == "value":
        term[1] = rng.choice(["0", "-1", nudge(rng, term[1]), str(-F(term[1]))])
    elif change == "bad":
        term[1] = rng.choice(BAD)
    elif change == "row":
        term[0] += rng.choice([-1, 1])
    elif change == "bad row":
        term[0] = rng.choice([True, float(term[0]), None, "0", -1, 10**30])
    elif change == "reverse":
        terms.reverse()
    elif change == "repeat":
        terms.append(list(term))
    elif change == "drop":
        terms.remove(term)
    elif change == "idle row":  # a row added with multiplier 0: the sum is the same, but 0 is not positive
        unused = sorted(set(range(terms[-1][0] + 2)) - {each[0] for each in terms})
        terms.append([rng.choice(unused), "0"])
        terms.sort(key=lambda each: each[0])
    else:
        term.append("1")


def alter_tree(rng: random.Random, asked: Question) -> None:
    cases = asked["certificate"]["cases"]
    every = [n for tree in cases for n in nodes(tree)]
    splits = [n for n in every if "split" in n]
    if not splits or rng.random() < 0.15:
        node = rng.choice(every)
        if rng.random() < 0.5:
            node["x"] = 1
        else:
            child = copy.deepcopy(node)  # a split at a value that may not be whole, both sides as before
            node.clear()
            node.update(
                split=[rng.randrange(4), str(rng.randint(-2, 2))], low=child, high=copy.deepcopy(child)
            )
        return
    node = rng.choice(splits)
    change = rng.choice(["cut", "part", "bad cut", "variable", "swap", "copy", "drop", "child"])
    if change == "cut":
        node["split"][1] = str(int(node["split"][1]) + rng.choice([1, -1]))
    elif change == "part":  # often still refutes both sides, but the cut is not a whole number
        node["split"][1] = str(F(node["split"][1]) + rng.choice([F(1, 1000), F(-1, 1000)]))
    elif change == "bad cut":
        node["split"][1] = rng.choice(["1/2", *BAD])
    elif change == "variable":
        node["split"][0] = rng.choice([0, 1, 2, 3, -1, 9, True, 0.0])
    elif change == "swap":
        node["low"], node["high"] = node["high"], node["low"]
    elif change == "copy":
        node["low"] = copy.deepcopy(node["high"])
    elif change == "drop":
        del node[rng.choice(["low", "high", "split"])]
    else:
        child = node[rng.choice(["low", "high"])]
        node.clear()
        node.update(child)


def alter_cases(rng: random.Random, asked: Question) -> None:
    cases = asked["certificate"]["cases"]
    change = rng.choice(["shuffle", "reverse", "drop", "repeat", "replace"])
    if change == "shuffle":
        rng.shuffle(cases)
    elif change == "reverse":
        cases.reverse()
    elif change == "drop":
        cases.pop()
    elif change == "repeat":
        cases.append(copy.deepcopy(rng.choice(cases)))
    else:
        cases[rng.randrange(len(cases))] = copy.deepcopy(rng.choice(cases))


def alter_limits(rng: random.Random, asked: Question) -> None:
    """Set a limit at what the certificate needs, or just below, or below 0."""
    cases = asked["certificate"]["cases"]
    used = sum("split" in n for tree in cases for n in nodes(tree))
    key, need = rng.choice([("max_cases", len(cases)), ("max_splits", used)])
    asked[key] = rng.choice([need, need - 1, need - 1, -5, 0])


def alter_verdict(rng: random.Random, asked: Question) -> None:
    other = "UNSAT" if asked["verdict"] == "SAT" else "SAT"
    change = rng.choice(["other", "word", "empty", "extra key"])
    if change == "other":
        asked["verdict"] = other
    elif change == "word":
        asked["verdict"] = rng.choice(["UNKNOWN", asked["verdict"].lower(), ""])
    elif change == "empty":
        asked["verdict"] = other
        asked["certificate"] = {"point": []} if other == "SAT" else {"cases": []}
    else:
        asked["certificate"]["x"] = []


def altered(rng: random.Random, asked: Question) -> Question:
    changed = copy.deepcopy(asked)
    if asked["verdict"] == "SAT":
        ways = [alter_point] * 4 + [alter_problem] * 5 + [alter_verdict]
    else:
        ways = [alter_multiplier] * 4 + [alter_tree] * 2 + [alter_cases] * 2 + [alter_problem] * 5
        ways += [alter_limits, alter_verdict]
    rng.choice(ways)(rng, changed)
    return changed


# --- the comparison ----------------------------------------------------------------------------------


def test_good_and_altered_certificates_agree(lean: Lean) -> None:
    rng = random.Random(20261225)
    originals = certified(rng, 1500)
    questions = [q for asked in originals for q in (asked, *(altered(rng, asked) for _ in range(8)))]
    answers = both(lean, questions)

    assert all(answers[::9]), "an unaltered certificate is refused"
    # The sample means nothing if one side of a comparison hardly occurs.
    seen = Counter((asked["verdict"], answer) for asked, answer in zip(questions, answers, strict=True))
    assert all(seen[verdict, answer] >= 500 for verdict in ("SAT", "UNSAT") for answer in (True, False)), seen
    proofs = [asked["certificate"]["cases"] for asked in originals if asked["verdict"] == "UNSAT"]
    assert sum(any("split" in tree for tree in cases) for cases in proofs) >= 40
    assert sum(len(cases) > 1 for cases in proofs) >= 150
    assert sum(math.prod(len(e[1]) for e in q["problem"]["extremes"]) > 4 for q in originals) >= 30
    whole = Counter(any(v[2] for v in asked["problem"]["values"]) for asked in originals)
    assert min(whole[True], whole[False]) >= 300


def long_numbers(length: int) -> list[Question]:
    """Questions that are true but for the limit on text: each holds a number of exactly length characters."""
    big, fraction = "1" * length, "1" * (length - 2) + "/2"
    four = int("1" * (length - 4) + "01")  # the numerator of N + 1/4 and, plus 2, of N + 3/4
    one_combine = {"cases": [{"combine": [[0, "1"]]}]}
    crossed = {"cases": [{"combine": [[0, "1"], [1, "1"]]}]}

    def halves(cut: str, first: int) -> dict[str, Any]:
        """Split at cut, the added row numbered first, of a value between cut + 1/4 and cut + 3/4."""
        low, high = ({"combine": [[side, "1"], [first, "1"]]} for side in (0, 1))
        return {"split": [0, cut], "low": low, "high": high}

    free, above_one = [[None, None, False]], [["1", None, False]]
    questions = []
    for text in (big, fraction, "-" + big[1:]):
        questions.append(question(free, [], [], "SAT", {"point": [text]}))
    for text in (big, fraction):
        factor = {"cases": [{"combine": [[0, text], [1, "1"]]}]}
        multiplier = {"cases": [{"combine": [[0, text], [1, text]]}]}
        questions += [
            question([[text, "0", False]], [], [], "UNSAT", crossed),
            question([], [], [["<=", [], [], text]], "UNSAT", one_combine),
            question(above_one, [], [["<=", [[0, text]], [], "0"]], "UNSAT", factor),
            question([["1", "0", False]], [], [], "UNSAT", multiplier),
        ]
    numerators = [f"{four}/4", f"{four + 2}/4"]
    questions.append(question([[*numerators, True]], [], [], "UNSAT", {"cases": [halves(str(four // 4), 2)]}))
    # Only the cut is long: the low side splits again at 0, the high side is past the upper limit.
    tree = {"split": [0, big], "low": halves("0", 3), "high": {"combine": [[1, "1"], [2, "1"]]}}
    questions.append(question([["1/4", "3/4", True]], [], [], "UNSAT", {"cases": [tree]}))
    return questions


def test_numbers_of_1000_characters_are_taken_and_longer_ones_refused(lean: Lean) -> None:
    lengths = (999, 1000, 1001)
    questions = [asked for length in lengths for asked in long_numbers(length)]
    expected = [length <= 1000 for length in lengths for _ in long_numbers(length)]
    assert both(lean, questions) == expected


def test_max_splits_is_over_all_cases_together(lean: Lean) -> None:
    half = ["1/4", "3/4", True]
    low, high = ({"combine": [[side, "1"], [5, "1"]]} for side in (0, 1))
    tree = {"split": [0, "0"], "low": low, "high": high}  # one split, and one tree for each of the two cases
    asked = question([half, half], [["max", [0, 1]]], [], "UNSAT", {"cases": [tree, tree]})
    assert both(lean, [{**asked, "max_splits": limit} for limit in (1, 2)]) == [False, True]


# --- hostile lines -----------------------------------------------------------------------------------

GOOD = json.dumps(question([["1", "2", False], ["3", "4", False]], [], [], "SAT", {"point": ["1", "3"]}))
MAXED = GOOD.replace('"extremes": []', '"extremes": [["max", [0, 1]]]')


def swap(old: str, new: str, line: str = GOOD) -> str:
    assert old in line
    return line.replace(old, new, 1)


# name: (line, what Lean answers)
HOSTILE: dict[str, tuple[str | bytes, bool]] = {
    "the good line": (GOOD, True),
    "with an extreme": (MAXED, True),
    "carriage return": (GOOD + "\r", True),
    "escaped text": (swap('"SAT"', '"\\u0053AT"'), True),
    "repeated key, last counts": (swap('"verdict": "SAT"', '"verdict": "no", "verdict": "SAT"'), True),
    "empty line": ("", False),
    "half an object": (GOOD[:-1], False),
    "not JSON": ("true false", False),
    "null": ("null", False),
    "list": ("[]", False),
    "empty object": ("{}", False),
    "single quotes": (GOOD.replace('"', "'"), False),
    "trailing comma": (GOOD[:-1] + ",}", False),
    "trailing text": (GOOD + " x", False),
    "two objects": (GOOD + GOOD, False),
    "extra key": (GOOD[:-1] + ', "x": 1}', False),
    "extra problem key": (swap('"values"', '"x": 1, "values"'), False),
    "extra certificate key": (swap('"point"', '"x": 1, "point"'), False),
    "missing max_cases": (swap('"max_cases": 1000, ', ""), False),
    "missing extremes": (swap('"extremes": [], ', ""), False),
    "exponent limit": (swap('"max_cases": 1000', '"max_cases": 1e3'), False),
    "exponent index": (swap("[0, 1]", "[0e0, 1]", MAXED), False),
    "enormous exponent": (swap('"max_splits": 1000', '"max_splits": 1e999999999999'), False),
    "1.0 as a limit on work": (swap('"max_cases": 1000', '"max_cases": 1000.0'), False),
    "1.0 as an index": (swap("[0, 1]", "[0, 1.0]", MAXED), False),
    "1.0 as text": (swap('["1", "3"]', '["1.0", "3"]'), False),
    "2/8": (swap('["1", "3"]', '["2/8", "3"]'), False),
    "2/8 as a limit": (swap('["1", "2", false]', '["2/8", "2", false]'), False),
    "number, not text": (swap('["1", "3"]', '[1, "3"]'), False),
    "boolean in the point": (swap('["1", "3"]', '[true, "3"]'), False),
    "boolean index": (swap("[0, 1]", "[false, true]", MAXED), False),
    "boolean max_cases": (swap('"max_cases": 1000', '"max_cases": true'), False),
    "number for whole": (swap("false]", "0]"), False),
    "huge index": (swap("[0, 1]", f"[0, {10**100}]", MAXED), False),
    "negative index": (swap("[0, 1]", "[-1, 1]", MAXED), False),
    "bad UTF-8": (swap('"SAT"', '"SAT?"').encode().replace(b"?", b"\xff"), False),
    "NUL": (b"\x00" + GOOD.encode(), False),
    "a million brackets": ("[" * 10**6, False),
}


def test_hostile_lines_are_refused_and_the_next_line_is_still_answered(lean: Lean) -> None:
    lines = [line.encode() if isinstance(line, str) else line for line, _ in HOSTILE.values()]
    answers = lean([each for line in lines for each in (line, GOOD.encode())])
    expected = {name: (answer, True) for name, (_, answer) in HOSTILE.items()}
    assert dict(zip(HOSTILE, zip(answers[::2], answers[1::2], strict=True), strict=True)) == expected


def test_reconciliation_sends_witness_and_refutation_to_lean(lean: Lean) -> None:
    from bettong.canonical import file_sha256
    from bettong.reconcile_rules import declaration, evaluate

    rules = declaration(["01", "02"], "Whole widget counts")
    for amount, verdict in [("6", "SAT"), ("5", "UNSAT")]:
        result = evaluate(rules, [("01", "4"), ("02", amount)], ["10"], PROGRAM, file_sha256(PROGRAM))
        assert result["verdict"] == verdict and result["proof"] == "accepted"
        assert result["questions"]
        assert all(lean([q.encode() for q in result["questions"]]))


def test_exact_aggregate_proof_questions(lean: Lean) -> None:
    from bettong.canonical import file_sha256
    from bettong.reconcile_rules import declaration, evaluate

    for method, report in [("min", "4"), ("max", "5"), ("mean", "4.5"), ("count", "2")]:
        rules = declaration(["01", "02"], "Whole widget counts", method)
        for total, verdict in [(report, "SAT"), ("0", "UNSAT")]:
            result = evaluate(rules, [("01", "4"), ("02", "5")], [total], PROGRAM, file_sha256(PROGRAM))
            assert result["verdict"] == verdict and result["proof"] == "accepted"
            assert result["questions"] and all(lean([q.encode() for q in result["questions"]]))


# --- lines with rows, from declared rules ------------------------------------------------------------

_TABLES = [
    reported(num("total"), num("bags", "rows"), num("share", "1")),
    record(num("x"), num("y"), word("state")),
    record(num("x"), num("y"), word("state"), id="bins"),
]
_KEPT = {"field": "logs.state", "keep": ["ok"], "drop": ["no"]}
_DIFFERENCE = {"field": "logs.x", "minus": "logs.y", "at_least": "0"}


def _declared(right: list[Any], total: str = "tank.total") -> Any:
    """Return rules that say: the published total is the sum of the terms right."""
    named = json.dumps(right)
    needed = {"tank.share"} if '"tank.share"' in named else set()
    for term in right:
        needed |= {term[kind] for kind in ("sum", "mean", "max") if kind in term}
        ranges = [rule for rule in term.get("where", ()) if rule.keys() & {"at_least", "at_most"}]
        needed |= {rule[key] for rule in ranges for key in ("field", "minus") if key in rule}
    uses = {ref: EXACT for ref in (total, *sorted(needed))}
    tables = [t for t in _TABLES if t["id"] == "tank" or f'"{t["id"]}' in named]
    return rules_for(tables, reading(uses, eq(f(total), right)))


def _rows(cells: Any) -> list[dict[str, str]]:
    return [{"n": str(i), "x": x, "y": y, "state": state} for i, (x, y, state) in enumerate(cells)]


def _unit(total: str, *cells: tuple[str, str, str], share: str = "1", **more: Any) -> dict[str, Any]:
    tank = [{"total": total, "bags": total, "share": share}]
    return {"tank": tank, "logs": _rows(cells), **{table: _rows(found) for table, found in more.items()}}


def _asked(rules: Any, rows: dict[str, Any], **options: Any) -> tuple[str, list[Question]]:
    decision = decide(rules, "total", rows, timeout_seconds=30)
    assert check_decision(rules, "total", rows, decision)
    lines = checker_questions(rules, "total", rows, decision, **options)
    return decision["verdict"], [json.loads(line) for line in lines]


# The last row is dropped by its code, and its missing x does no harm.
_ROWS = (("2", "1", "ok"), ("3", "5", "ok"), ("", "7", "no"))
_COUNT = [over("count", "logs", where=[_KEPT])]
_RANGED = [over("count", "logs", where=[_KEPT, _DIFFERENCE])]
_SUM = [over("sum", where=[_KEPT, _DIFFERENCE])]
_MIXED = [over("sum", where=[_KEPT]), over("mean", "logs.y", where=[_KEPT])]
# name: the rules, a unit that fits and one that fails, and the cell of the first row that decides
SHAPES = {
    "count": (_declared(_COUNT, "tank.bags"), _unit("2", *_ROWS), _unit("3", *_ROWS), 3),
    "count in a range": (_declared(_RANGED, "tank.bags"), _unit("1", *_ROWS), _unit("2", *_ROWS), 0),
    "sum in a range": (_declared(_SUM), _unit("2", *_ROWS), _unit("100", *_ROWS), 0),
    "sum and mean": (_declared(_MIXED), _unit("8", *_ROWS), _unit("100", *_ROWS), 0),
}


@pytest.mark.parametrize("shape", SHAPES)
def test_rows_are_worked_out_by_lean_and_agree_with_python(lean: Lean, shape: str) -> None:
    rules, fits, fails, _ = SHAPES[shape]
    for rows, expected in ((fits, "SAT"), (fails, "UNSAT")):
        verdict, asked = _asked(rules, rows)
        assert verdict == expected and asked
        assert all(any(line["sums"]) for line in asked)
        assert both(lean, asked) == [True] * len(asked)

    _, (line, *_) = _asked(rules, fits)
    removed = copy.deepcopy(line)
    del removed["tables"][0][0]
    changed = copy.deepcopy(line)
    numbers, codes = changed["tables"][0][0]
    if shape == "count":
        codes[0] = "no"
    elif shape == "count in a range":
        numbers[0] = "0"  # below y, so out of the range
    else:
        numbers[0] = "7"
    assert both(lean, [removed, changed]) == [False, False]
    # With the constants folded the rows are not there to be altered, and the line has its five old keys.
    _, (old, *_) = _asked(rules, fits, folded=True)
    assert set(old) == {"problem", "verdict", "certificate", "max_cases", "max_splits"}
    assert both(lean, [old]) == [True]


def test_a_dropped_text_that_is_no_number_is_sent_as_false(lean: Lean) -> None:
    rules = _declared([over("sum", where=[_KEPT])])
    verdict, (line, *_) = _asked(rules, _unit("5", *_ROWS[:2], ("lots", "7", "no")))
    assert verdict == "SAT" and line["sums"] != [[]] and line["tables"][0][2][0] == [False]
    missing = copy.deepcopy(line)
    missing["tables"][0][0][0][0] = False  # in a row that is summed, it is no number
    assert lean([json.dumps(each).encode() for each in (line, missing)]) == [True, False]


@pytest.mark.parametrize(
    ("rule", "column"), [("present", 0), ("at most", 0), ("minus", 1)], ids=["present", "range", "minus"]
)
def test_a_false_cell_that_a_filter_reads(lean: Lean, rule: str, column: int) -> None:
    where = {"present": _PRESENT, "at most": _AT_MOST, "minus": _DIFFERENCE}[rule]
    declared = _declared([over("count", "logs", where=[_KEPT, where])], "tank.bags")
    _, (line, *_) = _asked(declared, _unit("1", ("2", "1", "ok"), ("3", "5", "no")))
    bad = copy.deepcopy(line)
    bad["tables"][0][0][0][column] = False  # in a row that the code keeps; a count reads no sum column
    assert both(lean, [line, bad]) == [True, False]


def test_a_claim_without_counts_or_sums_keeps_the_old_line() -> None:
    rules = _declared([over("max", where=[_KEPT])])
    rows = _unit("3", *_ROWS)
    _, asked = _asked(rules, rows)
    assert asked == _asked(rules, rows, folded=True)[1] and "sums" not in asked[0]


def test_a_sum_over_no_rows_sends_no_line() -> None:
    rules = _declared([over("sum", where=[_KEPT])])
    assert _asked(rules, _unit("0", ("2", "1", "no"))) == ("UNKNOWN", [])


_PRESENT = {"field": "logs.x", "present": True}
_AT_MOST = {"field": "logs.x", "at_most": "2"}
_BINS = {"field": "bins.state", "keep": ["ok"], "drop": ["no"]}
_TWICE = [{"constant": "3/2", "unit": "1"}]
_MORE_ROWS = (("2", "1", "ok"), ("3", "5", "ok"), ("4", "1", "no"))
# name: the right side, the total that fits, and more of the unit
MORE = {
    "present": ([over("count", "logs", where=[_KEPT, _PRESENT])], "2", {}),
    "at most only": ([over("sum", where=[_KEPT, _AT_MOST])], "2", {}),
    "two tables": (
        [over("sum", where=[_KEPT]), over("sum", "bins.x", where=[_BINS])],
        "12",
        {"bins": [("7", "0", "ok"), ("8", "0", "no")]},
    ),
    "two filters on one table": (
        [over("sum", where=[_KEPT, _DIFFERENCE]), over("sum", "logs.y", where=[_KEPT])],
        "8",
        {},
    ),
    "a constant factor": ([over("sum", where=[_KEPT], times=_TWICE)], "15/2", {}),
    "a negative factor": (
        [over("sum", where=[_KEPT], times=[{"constant": "-2", "unit": "1"}])],
        "-10",
        {},
    ),
    "a field factor": ([over("sum", where=[_KEPT], times=[f("tank.share")])], "5/3", {"share": "1/3"}),
}


@pytest.mark.parametrize("name", MORE)
def test_more_shapes_of_rows(lean: Lean, name: str) -> None:
    right, total, more = MORE[name]
    total_ref = "tank.bags" if "count" in right[0] else "tank.total"
    rules = _declared(right, total_ref)
    fits = _unit(total, *_MORE_ROWS, **more)
    for rows, expected in ((fits, "SAT"), (_unit("100", *_MORE_ROWS, **more), "UNSAT")):
        verdict, asked = _asked(rules, rows)
        assert verdict == expected and asked and all(sum(map(len, line["sums"])) for line in asked)
        assert both(lean, asked) == [True] * len(asked)
    _, (line, *_) = _asked(rules, fits)
    assert len(line["tables"]) == 1 + (name == "two tables")
    line["tables"][-1] = line["tables"][-1][1:]  # every first row is one that counts
    assert both(lean, [line]) == [False]


@pytest.mark.parametrize("code", ["", "zz"])
def test_a_missing_or_unlisted_code(lean: Lean, code: str) -> None:
    """In a row that has to be decided there is no line; in one that another filter drops there is no harm."""
    other = {"field": "logs.y", "keep": ["1"], "drop": ["9"]}
    tables = [_TABLES[0], record(num("x"), word("y"), word("state"))]
    rules = rules_for(
        tables,
        reading(
            {"tank.total": EXACT, "logs.x": EXACT}, eq(f("tank.total"), [over("sum", where=[_KEPT, other])])
        ),
    )
    assert _asked(rules, _unit("2", ("2", "1", "ok"), ("3", "1", code))) == ("UNKNOWN", [])
    verdict, asked = _asked(rules, _unit("2", ("2", "1", "ok"), ("3", "9", code)))
    assert verdict == "SAT" and asked and both(lean, asked) == [True] * len(asked)


def test_a_missing_number_inside_a_range(lean: Lean) -> None:
    rules = _declared([over("sum", where=[_KEPT, _DIFFERENCE])])
    assert _asked(rules, _unit("2", ("2", "1", "ok"), ("3", "", "ok"))) == ("UNKNOWN", [])
    _, (line, *_) = _asked(rules, _unit("2", ("2", "1", "ok"), ("3", "5", "ok")))
    line["tables"][0][1][0][1] = None  # its y
    assert lean([json.dumps(line).encode()]) == [False]


def test_random_units_get_the_same_answer_from_lean(lean: Lean) -> None:
    rng = random.Random(20270101)
    filters = [_KEPT, _DIFFERENCE, _PRESENT, _AT_MOST, {"field": "logs.y", "at_least": "1/3"}]
    numbers = ["0", "1", "2", "-3", "1/3", "5/2", "1.25", "", "junk"]
    lines, seen = [], Counter()
    for _ in range(300):
        terms = [
            over(kind, "logs" if kind == "count" else "logs.x", where=rng.sample(filters, rng.randint(0, 3)))
            for kind in rng.choices(["sum", "sum", "count"], k=rng.choice([1, 1, 2]))
        ]
        if len({next(iter(term)) for term in terms}) > 1:
            terms = terms[:1]  # a count and a sum have different units
        rules = _declared(terms, "tank.bags" if "count" in terms[0] else "tank.total")
        weights = [30, 30, 30, 8, 8, 8, 8, 3, 8]
        cells = [
            (*rng.choices(numbers, weights, k=2), rng.choices(["ok", "no", "", "zz"], [12, 4, 1, 1])[0])
            for _ in range(rng.randint(1, 4))
        ]
        rows = _unit("0", *cells)
        # Publish what the first decision shows to be the total, when one of these is it, or keep 0.
        for total in ("0", "1", "2", "3", "7/2", "1/3"):
            rows = _unit(total, *cells)
            verdict, asked = _asked(rules, rows)
            if verdict != "UNSAT" or rng.random() < 0.3:
                break
        seen[verdict] += 1
        assert bool(asked) == (verdict != "UNKNOWN")
        lines += [json.dumps(line).encode() for line in asked]
    assert min(seen["SAT"], seen["UNSAT"], seen["UNKNOWN"]) >= 20, seen
    assert sum(b"false" in line for line in lines) >= 5
    assert lean(lines) == [True] * len(lines)


def test_hostile_lines_with_rows_answer_false(lean: Lean) -> None:
    _, (line, *_) = _asked(_declared([over("sum", where=[_KEPT])]), _unit("5", *_ROWS))

    def hostile(change: Callable[[Question], Any]) -> bytes:
        changed = copy.deepcopy(line)
        change(changed)
        return json.dumps(changed).encode()

    changes: list[Callable[[Question], Any]] = [
        lambda q: q["sums"].append([]),
        lambda q: q["sums"].clear(),
        lambda q: q["sums"][0][0].__setitem__(1, 1),  # no such table
        lambda q: q["sums"][0][0].__setitem__(2, 9),  # no such number column
        lambda q: q["sums"][0][0][3][0].__setitem__(1, 9),  # no such code column
        lambda q: q["tables"][0][2][0].append("1"),  # ragged
        lambda q: q["tables"][0][2][1].clear(),
        lambda q: q["tables"][0][2][0].__setitem__(0, True),
        lambda q: q.__setitem__("extra", 1),
        lambda q: q.pop("sums"),
    ]
    assert lean([hostile(lambda q: None), *map(hostile, changes)]) == [True] + [False] * len(changes)


def _ask_second(command: list[str]) -> dict[int, Any]:
    rules = _declared([over("sum", where=[_KEPT])])
    rows = _unit("5", *_ROWS)
    decision = decide(rules, "total", rows, timeout_seconds=30)
    assert b'"tables":' in next(checker_questions(rules, "total", rows, decision))
    record = {
        "subject": {"grain": {"claim_id": "total"}},
        "derivation": {"payload": json.dumps(decision)},
        "rows": {table: [{"values": row} for row in found] for table, found in rows.items()},
    }
    under: Any = SimpleNamespace(second=(command, 30, time.monotonic() + 60), rules=rules)
    return ask_second({0: record}, under)


def test_a_rows_line_goes_through_ask_second(lean: Lean) -> None:
    assert _ask_second([str(PROGRAM)]) == {}


def test_a_checker_that_reads_five_keys_only_is_named(tmp_path: Path) -> None:
    script = tmp_path / "five.py"
    script.write_text(
        "import json, sys\n"
        "for line in sys.stdin:\n"
        "    print('true' if len(json.loads(line)) == 5 else 'false')\n",
        encoding="utf-8",
    )
    command = [sys.executable, str(script)]
    assert _ask_second(command)[0].code == "checker_rows_unsupported"
