"""Solver verdicts: the shared verdict type, a strict Z3 runner for SMT-LIB text and a scripted fake."""

import math
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from functools import partial
from typing import Any

from bettong.errors import PreconditionError, ValidationError


class Verdict(StrEnum):
    """Outcome of one check. SAT: the published values are compatible with the records. UNSAT: they
    contradict them. The other four decide nothing and are never merged with each other.
    """

    SAT = "SAT"
    UNSAT = "UNSAT"
    UNKNOWN = "UNKNOWN"
    TIMEOUT = "TIMEOUT"
    ERROR = "ERROR"
    UNAVAILABLE = "UNAVAILABLE"


DECISIVE = frozenset({Verdict.SAT, Verdict.UNSAT})


@dataclass(frozen=True)
class SolverResult:
    """A verdict, why it was reached when that needs saying, and the engine that gave it.

    The pipeline refuses a solver that does not name its engine.
    """

    verdict: Verdict
    detail: str = ""
    engine: str = "unnamed"


Solver = Callable[[str, float], SolverResult]

_MAX_TIMEOUT_SECONDS = 2_000_000  # Z3 holds the timeout in 32 bits of milliseconds
_COMMANDS = frozenset(
    {
        "set-logic",
        "set-info",
        "declare-sort",
        "declare-const",
        "declare-fun",
        "define-sort",
        "define-const",
        "define-fun",
        "assert",
        "check-sat",
    }
)
_LOGIC = re.compile(r"ALL|(?:QF_)?UF|(?:QF_)?(?:A?UF)?(?:LRA|LIA|LIRA|NRA|NIA|NIRA)")
_TEXT = re.compile(r"[\t\n\r -~]*")
# Whitespace, comment, parenthesis; then string, quoted symbol, number, symbol or keyword, each of which must
# end where Z3 ends it: Z3 reads "10-3" as the two terms 10 and -3.
_TOKEN = re.compile(
    r"""\s+|;[^\n]*|[()]|(?:"(?:[^"]|"")*+"|\|[^|\\]*\||-?[0-9]+(?:\.[0-9]+)?"""
    r"""|(?!-?[0-9]):?[A-Za-z0-9~!@$%^&*_+=<>.?/-]+)(?=[\s();]|\Z)"""
)
_FLOAT = re.compile(r"Float(?:16|32|64|128|ingPoint)|RoundingMode|fp(?:\..*)?|to_fp.*|[+-](?:oo|zero)|NaN")
# The fewest arguments of built-ins that Z3 accepts with fewer: (/ 4.0) as 4.0, (<= x) and xor as true.
_FEWEST = {
    **dict.fromkeys("= distinct < <= > >= + * / div mod rem ^ =>".split(), 2),
    **dict.fromkeys("- not and or xor".split(), 1),
}
# Z3's names for the functions of the allowed logics. Others can be unspecified: head of nil, asin of 2.
_FUNCTIONS = (
    "TRUE FALSE EQ DISTINCT ITE AND OR XOR NOT IMPLIES UNINTERPRETED SELECT STORE CONST_ARRAY "
    "ANUM LE GE LT GT ADD SUB UMINUS MUL DIV IDIV MOD REM POWER TO_REAL IS_INT"
).split()


def check_timeout(timeout_seconds: float) -> None:
    """Raise ValidationError (invalid_timeout) unless timeout_seconds is a positive, finite number."""
    if (
        isinstance(timeout_seconds, bool)
        or not isinstance(timeout_seconds, int | float)
        or not 0 < timeout_seconds < math.inf
    ):
        raise ValidationError(
            "timeout is not a positive, finite number of seconds",
            code="invalid_timeout",
            next_action="Supply a timeout above zero.",
        )


def _z3() -> tuple[Any, Any]:
    """Return the z3 module and a new context, having reset Z3's global parameters to their defaults.

    Raises PreconditionError (solver_missing) when z3-solver is absent or cannot be loaded.
    """
    try:
        import z3

        z3.reset_params()  # a global setting can change a verdict: unsat_core drops named assertions
        return z3, z3.Context()
    except Exception as error:  # a broken install fails in many ways, and none may pass as a skip
        raise PreconditionError(
            f"z3-solver is not usable ({type(error).__name__})",
            code="solver_missing",
            next_action="Install bettong with the solver extra: bettong[solver].",
        ) from error


def _names(items: list[Any]) -> list[str]:
    """Return the names a list declares or binds. items are its tokens and, as lists, its sublists.

    Raises ValueError when Z3 would accept the list but drop part of it.
    """
    atoms = [item.strip("|") if isinstance(item, str) else "" for item in items] or [""]
    head = atoms[0]
    if len(atoms) - 1 < _FEWEST.get(head, 0) or not _FEWEST.keys().isdisjoint(atoms[1:]):
        raise ValueError("a built-in function has too few arguments, or is named outside a call")
    if head == "let" and len(items) != 3:  # Z3 keeps only the last body
        raise ValueError("let needs bindings and one body")
    binders = items[1:2] if head in ("let", "forall", "exists", "lambda") else []
    if head == "define-fun":
        binders = items[2:3]
    pairs = [pair for binder in binders if isinstance(binder, list) for pair in binder]
    names = [pair[0].strip("|") for pair in pairs if pair and isinstance(pair[0], str)]
    if len(set(names)) < len(names):  # Z3 lets the last one win
        raise ValueError("a name is bound twice in one list")
    return names + (atoms[1:2] if head.startswith(("declare-", "define-")) else [])


def _commands(smtlib: str) -> tuple[list[str], set[str]]:
    """Return the top-level command names, and every name the payload declares or binds.

    Raises ValueError when Z3 could read the text differently.
    """
    if not _TEXT.fullmatch(smtlib):
        raise ValueError("a character outside printable ASCII")
    end = 0
    stack: list[list[Any]] = []
    commands: list[list[Any]] = []
    declared: set[str] = set()
    while end < len(smtlib):
        match = _TOKEN.match(smtlib, end)
        if not match:
            raise ValueError(f"not a number, symbol or closed quote at character {end + 1}")
        token, end = match.group(), match.end()
        if token.isspace() or token.startswith(";"):
            continue
        if token == "(":
            stack.append([])
        elif not stack:
            raise ValueError("text outside a command")
        elif token == ")":
            items = stack.pop()
            declared.update(_names(items))
            (stack[-1] if stack else commands).append(items)
        elif token.strip("|") in ("!", "_"):  # Z3 can drop a named assertion, and ignores needless indices
            raise ValueError("annotations (!) and indexed names (_) are not allowed")
        elif _FLOAT.fullmatch(token.strip("|")):
            raise ValueError(f"floating point is not exact: {token[:80]}")
        else:
            stack[-1].append(token)
    if stack:
        raise ValueError("unbalanced parentheses")
    names = [str(command[0]) if command else "()" for command in commands]
    for name, command in zip(names, commands, strict=True):
        if name not in _COMMANDS:
            raise ValueError(f"command not allowed: {name[:80]}")
        if name == "set-logic" and not _LOGIC.fullmatch(
            " ".join(map(str, command[1:]))
        ):  # Z3 prints unknown ones
            raise ValueError("logic not allowed")
        if name == "check-sat" and len(command) > 1:  # Z3 ignores assumptions here
            raise ValueError("check-sat takes no arguments")
    # Z3 takes one name with two signatures as two functions. Sorts have names of their own.
    owned = [
        (name.endswith("-sort"), str(command[1]).strip("|"))
        for name, command in zip(names, commands, strict=True)
        if name.startswith(("declare-", "define-")) and len(command) > 1
    ]
    if len(set(owned)) < len(owned):
        raise ValueError("a name is declared twice")
    if "check-sat" in names[:-1]:
        raise ValueError("check-sat must be the last command")
    if "assert" not in names:
        raise ValueError("no assertions")
    return names, declared


def _predefined(z3: Any, name: str) -> bool:
    """Return True when Z3 gives name a meaning of its own, which a declaration would silently replace."""
    for term in (f"|{name}|", f"(|{name}| true true true)"):  # ite, iff and = show only with arguments
        try:
            z3.parse_smt2_string(f"(assert {term})", ctx=z3.Context())  # older Z3 keeps errors in a context
        except z3.Z3Exception as error:
            if ": unknown constant " in str(error):
                continue
        return True
    return False


def _inexact(z3: Any, assertions: Any) -> str:
    """Return why a parsed term is rounded or left unspecified by Z3, or "" when none is."""
    allowed = {getattr(z3, f"Z3_OP_{name}", None) for name in _FUNCTIONS}
    divisions = {z3.Z3_OP_DIV, z3.Z3_OP_IDIV, z3.Z3_OP_MOD, z3.Z3_OP_REM}
    seen: set[int] = set()
    pending = list(assertions)
    while pending:
        term = pending.pop()
        if term.get_id() in seen:
            continue
        seen.add(term.get_id())
        if z3.is_quantifier(term):
            pending.append(term.body())
        if not z3.is_app(term):
            continue
        kind, arguments = term.decl().kind(), term.children()
        if kind == z3.Z3_OP_TO_INT:  # Z3 adds this itself where a Real is given for an Int
            return "it rounds a Real to an Int (to_int)"
        if kind not in allowed and term.decl().name() != "abs":  # older Z3 has no kind of its own for abs
            return f"function not allowed: {term.decl().name()[:80]}"
        if kind in divisions or kind == z3.Z3_OP_POWER:
            for argument in arguments[1:]:
                value = z3.simplify(argument)
                numeral = value.as_string() if z3.is_int_value(value) or z3.is_rational_value(value) else "0"
                if kind in divisions and numeral == "0":
                    return "a denominator is not a non-zero constant; multiply it out instead"
                if kind == z3.Z3_OP_POWER and (numeral == "0" or not numeral.isdigit()):
                    return "an exponent is not a positive integer constant; multiply it out instead"
        pending.extend(arguments)
    return ""


def run_solver(smtlib: str, timeout_seconds: float, engine: str = "z3") -> SolverResult:
    """Decide the assertions of an SMT-LIB payload with Z3, in a context of its own.

    Params: smtlib is the payload, in the language below; timeout_seconds limits the search, not the parsing
    and checking of the text; engine must be "z3".

    The accepted language is part of SMT-LIB, in printable ASCII:
    - commands: set-logic, set-info, declare-sort, declare-const, declare-fun, define-sort, define-const,
      define-fun, assert (at least one), and one optional check-sat, last and without arguments;
    - tokens: numbers such as 3, -3 and 0.25, symbols, |quoted symbols|, strings, keywords, ";" comments;
    - functions: Boolean, exact arithmetic, arrays, and those the payload declares;
      = distinct < <= > >= + * / div mod rem ^ => need two arguments, and let has one body;
    - declared and bound names that Z3 does not predefine, each declared once and bound once per list;
    - denominators that simplify to a non-zero constant, and exponents to a positive integer.
    Annotations (!), indexed names (_), floating point and to_int, written or added by Z3, are not in it.

    Returns SAT, UNSAT, TIMEOUT, or UNKNOWN with Z3's reason. Any payload outside the language is ERROR.

    Raises ValidationError (unknown_engine, invalid_timeout) and PreconditionError (solver_missing) when
    z3-solver is absent or cannot be loaded.

    Side effect: resets Z3's global parameters to their defaults, in the whole process.
    """
    if engine != "z3":
        raise ValidationError(
            f"unknown solver engine {str(engine)[:80]!r}",
            code="unknown_engine",
            next_action='Use engine "z3".',
        )
    check_timeout(timeout_seconds)
    result = partial(SolverResult, engine=engine)
    z3, context = _z3()
    try:
        names, declared = _commands(smtlib)
    except (ValueError, RecursionError) as error:  # str() of a deeply nested name recurses
        return result(Verdict.ERROR, f"payload refused: {error}")
    try:
        for name in sorted(declared):
            if _predefined(z3, name):
                return result(Verdict.ERROR, f"payload refused: it redefines the built-in {name[:80]}")
        assertions = z3.parse_smt2_string(smtlib, ctx=context)
        if len(assertions) != names.count("assert"):
            return result(Verdict.ERROR, "Z3 did not keep every assertion")
        if problem := _inexact(z3, assertions):
            return result(Verdict.ERROR, f"payload refused: {problem}")
        solver = z3.Solver(ctx=context)
        solver.set("timeout", math.ceil(min(timeout_seconds, _MAX_TIMEOUT_SECONDS) * 1000))
        solver.add(assertions)
        answer = solver.check()
        reason = "" if answer != z3.unknown else solver.reason_unknown()
    except z3.Z3Exception as error:
        return result(Verdict.ERROR, f"Z3 failed: {error}"[:500])
    if answer == z3.sat:
        return result(Verdict.SAT)
    if answer == z3.unsat:
        return result(Verdict.UNSAT)
    # A keyboard interrupt is reported in other words, so "canceled" is the timeout too.
    timed_out = "timeout" in reason or "canceled" in reason
    # One detail for every timeout, because it reaches the evidence and so the claim digest.
    return result(Verdict.TIMEOUT, "timeout") if timed_out else result(Verdict.UNKNOWN, reason)


class FakeSolver:
    """Scripted Solver for tests: verdicts in call order, or looked up by the exact payload.

    Every call is recorded in calls as (smtlib, timeout_seconds). A call the script does not cover
    returns ERROR.
    """

    def __init__(self, script: Sequence[Verdict] | Mapping[str, Verdict]) -> None:
        """Take a sequence of verdicts, or a mapping from payload to verdict."""
        self.script = script
        self.calls: list[tuple[str, float]] = []

    def __call__(self, smtlib: str, timeout_seconds: float) -> SolverResult:
        """Record the call and return the scripted verdict, with engine "fake"."""
        self.calls.append((smtlib, timeout_seconds))
        if isinstance(self.script, Mapping):
            verdict = self.script.get(smtlib)
        else:
            index = len(self.calls) - 1
            verdict = self.script[index] if index < len(self.script) else None
        if verdict is None:
            return SolverResult(Verdict.ERROR, "the script has no verdict for this call", "fake")
        return SolverResult(verdict, engine="fake")
