"""Solver verdicts: the scripted fake, real Z3 answers, and refusal of payloads that Z3 could misread.

Z3 is a development requirement. These tests import it without a guard, so they fail, never skip, when it is
missing or broken. A refused payload holds a false assertion wherever dropping text could turn it into SAT.
"""

import ctypes
import subprocess
import sys
import types
from collections.abc import Callable
from fractions import Fraction
from pathlib import Path
from typing import Any

import pytest
import z3

from bettong.errors import PreconditionError, ValidationError
from bettong.exact import smt_real
from bettong.solver import DECISIVE, FakeSolver, SolverResult, Verdict, run_solver

SAT, UNSAT, UNKNOWN = Verdict.SAT, Verdict.UNSAT, Verdict.UNKNOWN
TIMEOUT, ERROR, UNAVAILABLE = Verdict.TIMEOUT, Verdict.ERROR, Verdict.UNAVAILABLE
LIMIT = 20  # seconds; every decidable payload here needs far less
TRUE = "(assert true)"
FALSE = "(assert false)"
SYMBOLS = """
(declare-const x Real) (declare-const y Real) (declare-const n Int) (declare-const m Int)
(declare-const p Bool)
"""
# 114 as a sum of three cubes is an open problem, so no search ends within a test.
HARD = """
(declare-const a Int) (declare-const b Int) (declare-const c Int)
(assert (= (+ (* a a a) (* b b b) (* c c c)) 114)) (assert (> a 100000))
"""


def pigeonhole(holes: int) -> str:
    """One pigeon too many: UNSAT, but only after a search of some milliseconds."""
    pigeons = range(holes + 1)
    declared = [f"(declare-const p{i}-{j} Bool)" for i in pigeons for j in range(holes)]
    placed = [f"(assert (or {' '.join(f'p{i}-{j}' for j in range(holes))}))" for i in pigeons]
    apart = [
        f"(assert (not (and p{i}-{j} p{k}-{j})))" for j in range(holes) for i in pigeons for k in range(i)
    ]
    return "\n".join(declared + placed + apart)


def verdict_of(smtlib: str, timeout: float = LIMIT) -> Verdict:
    return run_solver(smtlib, timeout).verdict


@pytest.fixture
def quiet(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> Callable[[], None]:
    """Run in an empty folder. Calling the result asserts that nothing was printed and no file was made."""
    monkeypatch.chdir(tmp_path)

    def check() -> None:
        ctypes.CDLL(None).fflush(None)  # Z3 prints through C buffers, which Python does not flush
        assert capfd.readouterr() == ("", "")
        assert list(tmp_path.iterdir()) == []

    return check


def test_verdict_vocabulary() -> None:
    assert [str(verdict) for verdict in Verdict] == [
        "SAT",
        "UNSAT",
        "UNKNOWN",
        "TIMEOUT",
        "ERROR",
        "UNAVAILABLE",
    ]
    assert DECISIVE == {SAT, UNSAT}


def test_a_result_names_its_engine() -> None:
    assert SolverResult(SAT).engine == "unnamed"
    assert run_solver(TRUE, LIMIT).engine == run_solver("(", LIMIT).engine == "z3"


# FakeSolver


def test_fake_solver_plays_a_sequence_then_fails() -> None:
    script = [SAT, UNSAT, UNKNOWN, TIMEOUT, ERROR]
    fake = FakeSolver(script)
    calls = [(f"payload {index}", index + 0.5) for index in range(6)]
    results = [fake(*call) for call in calls]
    assert [result.verdict for result in results] == [*script, ERROR]
    assert {result.engine for result in results} == {"fake"}
    assert fake.calls == calls
    assert FakeSolver([])("payload", 1).verdict == ERROR


def test_fake_solver_looks_payloads_up() -> None:
    script = {str(verdict): verdict for verdict in (SAT, UNSAT, UNKNOWN, TIMEOUT, ERROR)}
    fake = FakeSolver(script)
    order = ["ERROR", "TIMEOUT", "SAT", "SAT", "UNSAT", "UNKNOWN", "unscripted", "SAT "]
    assert [fake(payload, 1).verdict for payload in order] == [
        ERROR,
        TIMEOUT,
        SAT,
        SAT,
        UNSAT,
        UNKNOWN,
        ERROR,
        ERROR,
    ]
    assert [payload for payload, _ in fake.calls] == order


# Real Z3


@pytest.mark.parametrize(
    ("smtlib", "expected"),
    [
        (TRUE, SAT),
        (FALSE + "(check-sat)", UNSAT),
        ("(assert (= (+ 0.1 0.2) 0.3))", SAT),
        ("(assert (not (= (+ 0.1 0.2) 0.3)))", UNSAT),
        ("(assert (= (* 3.0 (/ 1.0 3.0)) 1.0))", SAT),
        ("(assert (= 0.33333333333333333333 (/ 1.0 3.0)))", UNSAT),
        ("(assert (= 9007199254740993 (+ 9007199254740992 1)))", SAT),
        ("(assert (= 9007199254740993 9007199254740992))", UNSAT),
        ("(declare-const x Real)(assert (= (* 2 x) 3))", SAT),
        ("(declare-const n Int)(assert (= (* 2 n) 3))", UNSAT),
        ("(declare-const n Int)(assert (= n 2.5))", UNSAT),  # compared as reals, not rounded
        ("(declare-const x Real)(assert (> x 0.0))(assert (< x 0.0))", UNSAT),
        ("(declare-sort W 0)(declare-fun f (W) Int)(declare-const w W)(assert (= (f w) 1))", SAT),
        ("(define-sort R () Real)(define-const half R 0.5)(assert (= (+ half half) 1.0))", SAT),
        ("(define-fun mean ((a Real) (b Real)) Real (/ (+ a b) 2.0))(assert (= (mean 1.0 3.0) 2.5))", UNSAT),
        (
            "; (reset)\n(set-logic QF_LRA)(set-info :source |a (reset) b|)"
            '(set-info :note "say ""(exit)""")(assert (= 1.0 2.0))(check-sat)\n',
            UNSAT,
        ),
    ],
)
def test_z3_decides_exactly(quiet: Callable[[], None], smtlib: str, expected: Verdict) -> None:
    result = run_solver(smtlib, LIMIT)
    assert (result.verdict, result.engine) == (expected, "z3")
    quiet()


@pytest.mark.parametrize(
    "value",
    [
        Fraction(0),
        Fraction(5),
        Fraction(-5),
        Fraction(1, 2),
        Fraction(-3, 4),
        Fraction(1, 10),
        Fraction(10**60 + 1, 3 * 10**59),
        Fraction(-1, 10**300),
    ],
    ids=str,
)
def test_z3_reads_every_smt_real_form_exactly(value: Fraction) -> None:
    sign = "-" if value < 0 else "+"
    scaled = f"(* {value.denominator} {smt_real(value)})"
    equal = f"(= {scaled} ({sign} 0 {abs(value.numerator)}))"
    assert verdict_of(f"(assert {equal})") == SAT
    assert verdict_of(f"(assert (not {equal}))") == UNSAT


def test_timeout_is_its_own_verdict(quiet: Callable[[], None]) -> None:
    result = run_solver(HARD, 0.1)
    assert (result.verdict, result.engine) == (TIMEOUT, "z3")
    quiet()


@pytest.mark.parametrize("reason", ["timeout", "canceled"])
def test_every_timeout_has_the_same_detail(monkeypatch: pytest.MonkeyPatch, reason: str) -> None:
    monkeypatch.setattr(z3.Solver, "check", lambda self: z3.unknown)
    monkeypatch.setattr(z3.Solver, "reason_unknown", lambda self: reason)
    assert run_solver(TRUE, LIMIT) == SolverResult(TIMEOUT, "timeout", "z3")


def test_giving_up_is_unknown_with_a_reason() -> None:
    everywhere_met = "(assert (forall ((b (Array Int Int))) (exists ((k Int)) (= (select b k) (f k)))))"
    result = run_solver(f"(declare-fun f (Int) Int){everywhere_met}", LIMIT)
    assert result.verdict == UNKNOWN
    assert result.detail


@pytest.mark.parametrize("timeout", [1e308, 10**400])
def test_huge_timeouts_do_not_wrap_around(timeout: float) -> None:
    assert verdict_of(pigeonhole(8), timeout) == UNSAT


@pytest.mark.parametrize("timeout", [0, -1, float("nan"), float("inf"), True, "10", None])
def test_invalid_timeout(timeout: Any) -> None:
    with pytest.raises(ValidationError) as caught:
        run_solver(TRUE, timeout)
    assert caught.value.code == "invalid_timeout"


@pytest.mark.parametrize("engine", ["", "Z3", "lean", None])
def test_unknown_engine(engine: Any) -> None:
    with pytest.raises(ValidationError) as caught:
        run_solver(TRUE, LIMIT, engine)
    assert caught.value.code == "unknown_engine"


# Payloads that must never pass as SAT


@pytest.mark.parametrize(
    "smtlib",
    [
        "",
        " \n\t",
        "; (assert true)",
        "(check-sat)",
        "(declare-const x Real)(check-sat)",
        # Assertions that Z3 would drop
        f"(push){FALSE}(pop){TRUE}",
        f"(push 1){FALSE}(pop 1){TRUE}(check-sat)",
        f"{FALSE}(reset){TRUE}",
        f"{FALSE}(reset-assertions){TRUE}",
        f"{TRUE}(exit){FALSE}",
        f"{TRUE}\0{FALSE}",
        f"{TRUE}#| {FALSE} |#",
        f"#|{FALSE}|#{TRUE}",
        "(assert #| false |# true)",
        f"(set-info :a |b\\|){FALSE}(set-info :c |){TRUE}",
        f"{TRUE}(assert-soft false)",
        "(assert true false)",
        # Text after, or instead of, one final check-sat
        f"{TRUE}(check-sat){FALSE}",
        f"{TRUE}(check-sat)(check-sat)",
        f"{TRUE}(check-sat)(get-model)",
        f"{SYMBOLS}(assert p)(check-sat-assuming ((not p)))",
        "(declare-const a Bool)(assert a)(check-sat a)",
        "(assert (! false :named a))",
        # Settings, files and output
        f"(set-option :timeout 1){TRUE}",
        f'(set-option :regular-output-channel "made"){TRUE}',
        f'(set-option :diagnostic-output-channel "made"){TRUE}',
        f'(include "made"){TRUE}',
        f'{TRUE}(echo "printed")',
        f"(set-logic NO_SUCH_LOGIC){TRUE}",
        f"(set-logic QF_FP){TRUE}",
        # Not SMT-LIB, or not known
        f"(frobnicate){TRUE}",
        f"(|assert| false){TRUE}",
        f"({FALSE}){TRUE}",
        f"(){TRUE}",
        f"{TRUE} junk",
        f"{TRUE})",
        f"{TRUE}(assert false",
        f'(set-info :note "open){TRUE}',
        f"; \u00b5\n{TRUE}",
        "(assert)",
        "(assert (= undeclared 1.0))",
        "(assert 1.0)",
        "(declare-const x Real)(assert (= x 1e5))",
        # Z3 splits these into two or three terms and compares them all
        "(declare-const x Real)(assert (= x 10-3))",
        "(declare-const x Real)(assert (= x 2024-01-05))",
        "(declare-const x Real)(declare-const e3 Real)(assert (= x 1e3))",
        "(declare-const p Int)(assert (= 5|p|))",
        "(assert (= 1. 1.0))",
        # Built-in names given another meaning
        "(declare-fun + (Real Real) Real)(assert (= (+ 1.0 1.0) 3.0))",
        "(define-fun + ((a Real) (b Real)) Real 3.0)(assert (= (+ 1.0 1.0) 3.0))",
        "(declare-const false Bool)(assert false)",
        "(declare-const |false| Bool)(assert false)",
        "(define-sort Int () Real)(declare-const n Int)(assert (= n 2.5))",
        "(declare-fun ite (Bool Int Int) Int)(assert (= (ite true 1 2) 5))",
        "(declare-fun abs (Int) Int)(assert (= (abs 1) 5))",
        "(declare-fun |abs| (Int) Int)(assert (= (abs 1) 5))",
        "(define-fun abs ((a Int)) Int 5)(assert (= (abs 1) 5))",
        "(define-fun |abs| ((a Int)) Int 5)(assert (= (abs 1) 5))",
        "(assert (let ((abs 5)) (= abs 5)))",
        "(assert (let ((|abs| 5)) (= |abs| 5)))",
        "(assert (exists ((abs Int)) (= abs 5)))",
        "(define-fun five ((abs Int)) Bool (= abs 5))(assert (five 5))",
        # Text that Z3 reads but then ignores
        "(assert (= ((_ / 1) 4.0) 4.0))",
        "(assert (= ((|_| abs 1) 4) 4))",
        "(assert (= ((_ + 1 2) 4.0 1.0) 5.0))",
        "(assert (= ((as + Real) 4.0) 4.0))",
        "(assert (let ((a 1)) false true))",
        "(assert (let ((a 1) (a 2)) (= a 2)))",
        "(assert (let ((a 1) (|a| 2)) (= a 2)))",
        "(define-fun last ((a Int) (a Int)) Int a)(assert (= (last 1 2) 2))",
        "(assert (exists ((a Int) (a Int)) (= a 2)))",
        "(assert (forall ((a Int)) false true))",
        "(assert (exists ((a Int)) false true))",
        "(assert (let ((a 1 2) (b 3)) (= b 3)))",
        "(assert xor)",
        "(assert distinct)",
        "(assert (= true xor))",
        "(assert (|<=| 1))",
        "(assert (|distinct| 1))",
        "(assert (= (|/| 4.0) 4.0))",
        # One name with two signatures, which Z3 takes as two functions
        "(declare-fun f (Int) Real)(declare-fun f (Real) Real)(assert (not (= (f 1) (f 1.0))))",
        "(define-fun f ((a Int)) Int 1)(define-fun |f| ((a Real)) Int 2)(assert (= (f 1) 1))",
        "(declare-fun f (Int) Int)(define-fun f ((a Real)) Int 2)(assert (= (f 1) 1))",
        # Rounding
        "(declare-const f (_ FloatingPoint 8 24))(assert (= f f))",
        "(declare-const f Float32)(assert (= f f))",
        "(declare-const f |Float64|)(assert (= f f))",
        "(assert (= ((_ to_fp 8 24) RNE 0.1) ((_ to_fp 8 24) RNE 0.1)))",
        "(assert (= (to_int 2.5) 2))",
        "(define-fun two ((k Int)) Bool (= k 2))(assert (two 2.5))",
        "(declare-fun f (Int) Int)(assert (not (= (f 2.5) (f 2.9))))",
    ],
    ids=repr,
)
def test_unsafe_payload_is_an_error(quiet: Callable[[], None], smtlib: str) -> None:
    assert verdict_of(smtlib) == ERROR
    quiet()


DEEP = 20_000  # deeper than str() can print a list, so the name cannot be turned into text


@pytest.mark.parametrize(
    "smtlib",
    [
        pytest.param("(" * DEEP + "x" + ")" * DEEP + "(assert true)", id="command-name"),
        pytest.param(
            "(set-logic " + "(" * DEEP + "x" + ")" * DEEP + ")(assert true)", id="set-logic-argument"
        ),
        pytest.param(
            "(declare-const " + "(" * DEEP + "x" + ")" * DEEP + " Int)(assert true)", id="declared-name"
        ),
    ],
)
def test_a_name_nested_too_deep_to_print_is_an_error_not_an_exception(
    quiet: Callable[[], None], smtlib: str
) -> None:
    assert verdict_of(smtlib) == ERROR
    quiet()


@pytest.mark.parametrize(
    "term",
    [
        "(/ 1.0 0.0)",
        "(/ 1 0)",
        "(/ x (- 0.0))",
        "(/ x (- 1.0 1.0))",
        "(/ 1.0 2.0 0.0)",
        "(/ x y)",
        "(/ x x)",
        "(* y (/ x y))",
        "(div 1 0)",
        "(mod 1 0)",
        "(rem 1 0)",
        "(div n m)",
        "(mod n m)",
        "(rem n m)",
        "(ratio 1.0 0.0)",
        "(ratio x y)",
        "(/ 1.0 zero)",
        "(let ((d 0.0)) (/ 1.0 d))",
        "(let ((d y)) (let ((e d)) (/ 1.0 e)))",
        "(/ 1.0 (ite p 1.0 0.0))",
        "(ite p (/ 1.0 0.0) 1.0)",
        "(^ 2.0 x)",
        "(^ 2 n)",
        "(^ x 0)",
        "(^ 0.0 0.0)",
        "(^ x (- 1))",
        "(^ x 0.5)",
        # One argument where two are needed
        "(/ 4.0)",
        "(div 4)",
        "(+ 4.0)",
        # Z3's own names for division by zero
        "(/0 1.0 0.0)",
        "(div0 1 0)",
        "(mod0 1 0)",
        # Partial functions of other theories
        "(head (as nil (List Real)))",
        "(seq.nth (as seq.empty (Seq Int)) 0)",
        "(asin 2.0)",
        "(bv2int (bvudiv #x01 #x00))",
    ],
)
def test_unspecified_arithmetic_is_an_error(quiet: Callable[[], None], term: str) -> None:
    """Z3 may give these terms any value, so a false published value would be SAT."""
    helpers = "(define-fun ratio ((a Real) (b Real)) Real (/ a b))(define-const zero Real 0.0)"
    assert verdict_of(f"{SYMBOLS}{helpers}(assert (= {term} 7))") == ERROR
    quiet()


@pytest.mark.parametrize(
    "claim",
    [
        "(forall ((a Real)) (= (/ a a) 1.0))",
        "(exists ((a Real)) (and (= a 0.0) (= (/ 1.0 a) 7.0)))",
        "(=> (not (= y 0.0)) (= (/ x y) 7.0))",  # a guard does not make the denominator constant
        "(or (= (/ 1.0 0.0) 7.0) p)",
        "(<= x)",
        "(distinct x)",
        "(= #x01 #x02)",
        "(= #x01 #x01)",
    ],
)
def test_refused_terms_are_found_anywhere(claim: str) -> None:
    assert verdict_of(f"{SYMBOLS}(assert {claim})") == ERROR


@pytest.mark.parametrize(
    ("claim", "expected"),
    [
        ("(= (/ 7.0 2.0) 3.5)", SAT),
        ("(= (/ 7.0 2.0) 3.0)", UNSAT),
        ("(= (/ 7.0 (- 2.0)) (- 3.5))", SAT),
        ("(= (/ 1.0 (/ 1.0 3.0)) 3.0)", SAT),
        ("(= (/ 1.0 (- 2.0)) (- 0.5))", SAT),
        ("(= (- 3.0) (- 1.0 4.0))", SAT),
        ("(= (- 3.0) 3.0)", UNSAT),
        ("(= (/ 8.0 2.0 2.0) 2.0)", SAT),
        ("(= (ratio 7.0 2.0) 3.5)", SAT),
        ("(= (ratio 7.0 2.0) 3.0)", UNSAT),
        ("(= (div 7 2) 3)", SAT),
        ("(= (mod (- 7) 2) 1)", SAT),
        ("(= (mod 7 2) 0)", UNSAT),
        ("(= (rem 7 2) 1)", SAT),
        ("(= (^ 1.5 2) 2.25)", SAT),
        ("(= (^ 1.5 2) 2.0)", UNSAT),
        ("(= (^ 2.0 3) 8.0)", SAT),
        ("(= (^ 2.0 3) 9.0)", UNSAT),
    ],
)
def test_constant_denominators_and_exponents_are_decided(claim: str, expected: Verdict) -> None:
    ratio = "(define-fun ratio ((a Real) (b Real)) Real (/ a b))"
    assert verdict_of(f"{ratio}(assert {claim})") == expected


@pytest.mark.parametrize(
    ("declarations", "claim"),
    [
        ("", "(let ((a 1.5) (b 2.0)) (let ((a (* a b))) (= a 3.0)))"),
        ("", "(forall ((a Real) (b Real)) (=> (< a b) (exists ((c Real)) (and (< a c) (< c b)))))"),
        ("", "(= (ite (> 2 1) 0.25 0.75) (/ 1.0 4.0))"),
        ("", "(= (+ (- (/ 3.0 4.0)) (/ 1.0 4.0)) (- 0.5))"),
        ("", "(= (- 7) -7)"),
        ("", "(= (abs (- 7)) 7)"),
        ("", "(and (distinct 1 2 3) (xor true false) (not (or false false)))"),
        ("(declare-const a (Array Int Real))", "(= (select (store a 1 0.5) 1) 0.5)"),
        ("(define-fun min ((a Real) (b Real)) Real (ite (< a b) a b))", "(= (min 2.5 1.5) 1.5)"),
        ("(define-fun max ((a Real) (b Real)) Real (ite (< a b) b a))", "(= (max 2.5 1.5) 2.5)"),
        (
            "; the mean (of two)\n(declare-const |the mean| Real)(assert (= (* 2 |the mean|) 5))",
            "(= |the mean| 2.5)",
        ),
        ("(declare-const a Int)(assert (> a 1))(assert (< a 3))", "(= a 2)"),
        ("(declare-sort W 0)(declare-const W W)(declare-const a Int)(assert (= a 2))", "(= a 2)"),
        (
            '(set-logic ALL)(set-info :note "a ""b"" (c)")(declare-const f.x_1 Int)(assert (= f.x_1 1))',
            "(> f.x_1 0)",
        ),
    ],
    ids=[
        "let",
        "quantifiers",
        "ite",
        "negative-rational",
        "negative-integer",
        "abs",
        "boolean",
        "array",
        "min",
        "max",
        "comment",
        "several-assertions",
        "sort-and-constant-share-a-name",
        "header",
    ],
)
def test_ordinary_payloads_stay_accepted(declarations: str, claim: str) -> None:
    """Each claim follows from its declarations, so it holds and its negation does not."""
    assert verdict_of(f"{declarations}\n(assert {claim})\n(check-sat)\n") == SAT
    assert verdict_of(f"{declarations}\n(assert (not {claim}))\n(check-sat)\n") == UNSAT


@pytest.mark.parametrize(
    ("setting", "value", "smtlib", "expected"),
    [
        ("unsat_core", True, "(assert (! false :named a))", ERROR),  # Z3 alone: SAT
        ("sat.local_search_threads", 6, pigeonhole(1), UNSAT),  # Z3 alone: SAT
        ("trace", True, FALSE, UNSAT),  # Z3 alone: writes z3.log in the current folder
    ],
)
def test_global_z3_settings_change_nothing(
    quiet: Callable[[], None], setting: str, value: Any, smtlib: str, expected: Verdict
) -> None:
    z3.set_param(setting, value)
    try:
        assert verdict_of(smtlib) == expected
    finally:
        z3.reset_params()
    quiet()


# Independence of calls


def test_a_timeout_does_not_carry_over() -> None:
    payload = pigeonhole(8)
    before = z3.get_param("timeout")
    assert verdict_of(payload, 0.001) == TIMEOUT  # so the search needs more than the smallest limit
    assert z3.get_param("timeout") == before  # nor is it written to Z3's global settings
    assert verdict_of(payload) == UNSAT


def test_a_refused_option_does_not_carry_over() -> None:
    assert verdict_of(f"(set-option :timeout 1){TRUE}") == ERROR
    assert verdict_of(pigeonhole(8)) == UNSAT


def test_symbols_and_assertions_do_not_carry_over() -> None:
    assert verdict_of("(set-logic QF_LIA)(declare-const k Int)(assert (= k 1))") == SAT
    assert verdict_of("(assert (= k 1))") == ERROR
    assert verdict_of("(declare-const k Real)(assert (= k 2.5))") == SAT
    assert verdict_of(FALSE) == UNSAT
    assert verdict_of(TRUE) == SAT


# Missing or broken Z3


class BrokenContext(types.ModuleType):
    def Context(self) -> None:  # noqa: N802
        raise OSError("library not loaded")


@pytest.mark.parametrize("module", [None, types.ModuleType("z3"), BrokenContext("z3")])
def test_unusable_z3_module(monkeypatch: pytest.MonkeyPatch, module: types.ModuleType | None) -> None:
    monkeypatch.setitem(sys.modules, "z3", module)  # type: ignore[arg-type]
    for payload in (TRUE, "(not a payload"):  # reported even when the payload is bad
        with pytest.raises(PreconditionError) as caught:
            run_solver(payload, LIMIT)
        assert caught.value.code == "solver_missing"


@pytest.mark.parametrize("error", ["ModuleNotFoundError", "ImportError", "OSError", "RuntimeError"])
def test_solver_module_imports_when_z3_cannot(error: str) -> None:
    script = f"""
import sys
class Block:
    def find_spec(self, name, path=None, target=None):
        if name.split(".")[0] == "z3":
            raise {error}("blocked")
sys.meta_path.insert(0, Block())
from bettong.errors import PreconditionError
from bettong.solver import FakeSolver, Verdict, run_solver
assert FakeSolver([Verdict.SAT])("", 1).verdict is Verdict.SAT
try:
    run_solver("(assert true)", 1)
except PreconditionError as error:
    print(error.code)
"""
    done = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, timeout=60)
    assert (done.returncode, done.stdout, done.stderr) == (0, "solver_missing\n", "")
