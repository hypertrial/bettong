"""Bounded search over authenticated, typed joint linear plans.

Search results are attempts, not independently checked conclusion receipts. The host must
resolve origin authority and durably reserve resources before allowing each search.
"""

import ctypes
import os
import re
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from fractions import Fraction
from itertools import combinations
from pathlib import Path
from typing import Any, NoReturn

from bettong.canonical import canonical_json_bytes, digest_of, loads_strict, verify_seal
from bettong.errors import BettongError, ValidationError
from bettong.exact import format_rational, parse_rational
from bettong.linear import Answer, Equation, Problem, Value, check_answer
from bettong.solver import Verdict, _z3

_ID = re.compile(r"[a-z][a-z0-9_-]{0,63}\Z")
_DIGEST = re.compile(r"[0-9a-f]{64}\Z")
_CEILINGS = {
    "max_variables": 64,
    "max_groups": 64,
    "max_readings": 16,
    "max_constraints": 256,
    "max_terms": 4096,
    "max_queries": 64,
    "max_certificate_bytes": 524288,
    "max_rational_chars": 1000,
    "max_cases": 1024,
    "max_splits": 4096,
    "max_check_work": 1000000,
    "timeout_ms": 60000,
}
Authority = Callable[[str, str, str, str, object, tuple[str, ...]], bool]


def _fail(code: str) -> NoReturn:
    raise ValidationError("joint search refused", code=code)


def _object(value: Any, keys: set[str]) -> None:
    if type(value) is not dict or set(value) != keys:
        _fail("conclusion_invalid")


def _id(value: Any) -> bool:
    return type(value) is str and _ID.fullmatch(value) is not None


def _digest(value: Any) -> bool:
    return type(value) is str and _DIGEST.fullmatch(value) is not None


def _set(value: Any, *, nonempty: bool = False) -> None:
    if type(value) is not list or (nonempty and not value) or not all(_id(x) for x in value):
        _fail("conclusion_invalid")
    if value != sorted(set(value)):
        _fail("conclusion_invalid")


def _number(value: Any, limit: int = 1000) -> Fraction:
    if type(value) is not str:
        _fail("conclusion_invalid")
    if len(value) > limit:
        _fail("conclusion_limit")
    try:
        n = parse_rational(value)
        if format_rational(n) != value:
            _fail("conclusion_invalid")
        return n
    except ValidationError as error:
        if error.code == "conclusion_invalid":
            raise
        _fail("conclusion_invalid")
        raise AssertionError from error


def validate_plan(plan: dict[str, Any], authorize: Authority) -> None:
    """Validate the sealed plan and ask the trusted host to authenticate every origin."""
    _object(plan, {"schema", "variables", "groups", "readings", "constraints", "digest"})
    if plan["schema"] != "bettong.joint-plan/1":
        _fail("conclusion_unsupported")
    if not _digest(plan["digest"]) or not verify_seal(plan):
        _fail("conclusion_binding")
    _set(plan["groups"], nonempty=True)
    variables, readings, constraints = plan["variables"], plan["readings"], plan["constraints"]
    if any(type(x) is not list for x in (variables, readings, constraints)) or not readings:
        _fail("conclusion_invalid")
    if len(variables) > 64 or len(plan["groups"]) > 64 or len(readings) > 16 or len(constraints) > 256:
        _fail("conclusion_limit")
    for items in (variables, readings, constraints):
        if any(type(x) is not dict or not _id(x.get("id")) for x in items):
            _fail("conclusion_invalid")
        ids = [x["id"] for x in items]
        if ids != sorted(set(ids)):
            _fail("conclusion_invalid")
    units: dict[str, str] = {}
    for v in variables:
        _object(v, {"id", "unit", "low", "high", "whole", "low_origin", "high_origin", "whole_origin"})
        if not _id(v["unit"]) or type(v["whole"]) is not bool:
            _fail("conclusion_invalid")
        if _number(v["low"]) > _number(v["high"]):
            _fail("conclusion_invalid")
        units[v["id"]] = v["unit"]
        for attribute in ("low", "high", "whole"):
            origin = v[attribute + "_origin"]
            _object(origin, {"kind", "authority", "requires"})
            if (
                origin["kind"] != "independent_domain"
                or origin["requires"] != []
                or not _digest(origin["authority"])
            ):
                _fail("conclusion_invalid")
            if (
                authorize("independent_domain", origin["authority"], v["id"], attribute, v[attribute], ())
                is not True
            ):
                _fail("conclusion_binding")
    for reading in readings:
        _object(reading, {"id", "admissible"})
        if type(reading["admissible"]) is not bool:
            _fail("conclusion_invalid")
    reading_ids = {r["id"] for r in readings}
    term_count = 0
    for c in constraints:
        _object(c, {"id", "reading", "requires", "relation", "terms", "constant", "origin"})
        _set(c["requires"])
        if (
            not set(c["requires"]) <= set(plan["groups"])
            or not _id(c["reading"])
            or c["reading"] not in reading_ids
        ):
            _fail("conclusion_invalid")
        if c["relation"] not in ("=", "<=", ">=") or type(c["terms"]) is not list or not c["terms"]:
            _fail("conclusion_invalid")
        _number(c["constant"])
        names = []
        for term in c["terms"]:
            _object(term, {"variable", "coefficient"})
            if (
                not _id(term["variable"])
                or term["variable"] not in units
                or _number(term["coefficient"]) == 0
            ):
                _fail("conclusion_invalid")
            names.append(term["variable"])
        term_count += len(names)
        if names != sorted(set(names)) or len({units[n] for n in names}) != 1:
            _fail("conclusion_invalid")
        origin = c["origin"]
        _object(origin, {"authority", "requires"})
        _set(origin["requires"])
        if not _digest(origin["authority"]) or origin["requires"] != c["requires"]:
            _fail("conclusion_binding")
        if (
            authorize("constraint", origin["authority"], c["id"], "constraint", c, tuple(c["requires"]))
            is not True
        ):
            _fail("conclusion_binding")
    if term_count > 4096:
        _fail("conclusion_limit")


def query_key(reading: str, groups: Sequence[str]) -> str:
    """Return the content identity of a reading and sorted group set."""
    if not _id(reading):
        _fail("conclusion_invalid")
    items = list(groups)
    _set(items)
    return digest_of({"reading": reading, "groups": items})


def compile_problem(plan: dict[str, Any], reading: str, groups: Sequence[str]) -> Problem:
    """Reconstruct Q from a previously validated plan."""
    query_key(reading, groups)
    if reading not in {r["id"] for r in plan["readings"]} or not set(groups) <= set(plan["groups"]):
        _fail("conclusion_invalid")
    index = {v["id"]: i for i, v in enumerate(plan["variables"])}
    values = tuple(Value(_number(v["low"]), _number(v["high"]), v["whole"]) for v in plan["variables"])
    equations = tuple(
        Equation(
            c["relation"],
            tuple((index[t["variable"]], _number(t["coefficient"])) for t in c["terms"]),
            (),
            _number(c["constant"]),
        )
        for c in plan["constraints"]
        if c["reading"] == reading and set(c["requires"]) <= set(groups)
    )
    return Problem(values, (), equations)


def required_queries(plan: dict[str, Any], claim: dict[str, Any]) -> list[tuple[str, tuple[str, ...]]]:
    """Derive the complete identity roster for one supported claim."""
    _object(claim, {"kind", "reading", "groups", "display"})
    kind = claim["kind"]
    if type(kind) is not str or kind not in {
        "feasible",
        "infeasible",
        "pairwise_conflict",
        "minimal_conflict",
        "possible_some",
        "impossible_all",
    }:
        _fail("conclusion_unsupported")
    _set(claim["groups"], nonempty=True)
    groups = tuple(claim["groups"])
    if not set(groups) <= set(plan["groups"]):
        _fail("conclusion_invalid")
    admissible = [r["id"] for r in plan["readings"] if r["admissible"]]
    if kind == "impossible_all":
        if claim["reading"] is not None or not admissible:
            _fail("conclusion_invalid")
        readings = admissible
    else:
        if not _id(claim["reading"]) or claim["reading"] not in admissible:
            _fail("conclusion_invalid")
        readings = [claim["reading"]]
    if kind in ("feasible", "possible_some"):
        _object(claim["display"], {"witness"})
        witness = claim["display"]["witness"]
        if type(witness) is not list or len(witness) != len(plan["variables"]):
            _fail("conclusion_invalid")
        for value in witness:
            _number(value)
    else:
        _object(claim["display"], set())
    if kind == "pairwise_conflict" and len(groups) < 3:
        _fail("conclusion_invalid")
    subsets = {groups}
    if kind not in ("feasible", "possible_some"):
        subsets.add(())
    if kind == "pairwise_conflict":
        subsets.update((x,) for x in groups)
        subsets.update(combinations(groups, 2))
    if kind == "minimal_conflict":
        subsets.update(tuple(x for x in groups if x != drop) for drop in groups)
    return sorted(((r, s) for r in readings for s in subsets), key=lambda q: query_key(*q))


# Limits apply inside the isolated interpreter before Bettong or Z3 is imported.
_WORKER_BOOT = """
import resource, sys
if sys.platform != "darwin":
    resource.setrlimit(resource.RLIMIT_AS, (2147483648, 2147483648))
size = int(sys.argv[2])
resource.setrlimit(resource.RLIMIT_FSIZE, (size, size))
sys.path.insert(0, sys.argv[1])
from bettong.reconcile_joint_worker import main
main()
"""


def _sample_rss(pid: int) -> int:
    """Read resident bytes from the operating system; this is an instantaneous sample."""
    if sys.platform == "darwin":
        library = ctypes.CDLL("/usr/lib/libproc.dylib", use_errno=True)
        buffer = ctypes.create_string_buffer(96)
        if library.proc_pidinfo(pid, 4, 0, buffer, len(buffer)) != len(buffer):
            raise OSError(ctypes.get_errno(), "process memory sample failed")
        return int.from_bytes(buffer.raw[8:16], sys.byteorder)
    with open(f"/proc/{pid}/statm", encoding="ascii") as source:
        fields = source.read().split()
    return int(fields[1]) * os.sysconf("SC_PAGE_SIZE")


@dataclass(frozen=True)
class _MeasuredAnswer(Answer):
    sampled_peak_rss_bytes: int = 0


def _run_solver(
    plan: dict[str, Any], reading: str, groups: tuple[str, ...], limits: Mapping[str, int], z3: Any
) -> Answer:
    """Run one query in a process with a hard wall deadline, memory and output caps."""
    request = {
        "plan": plan,
        "reading": reading,
        "groups": groups,
        "timeout_ms": limits["timeout_ms"],
        "max_cases": limits["max_cases"],
        "max_splits": limits["max_splits"],
        "max_check_work": limits["max_query_check_work"],
        "solver_identity": [z3.__file__, z3.get_version_string()],
        "solver_memory_mb": max(1, limits["max_worker_rss_bytes"] // (1024 * 1024)),
    }
    output_cap = limits["max_query_certificate_bytes"] + 4096
    root = str(Path(__file__).resolve().parent.parent)
    peak = 0
    deadline = time.monotonic() + limits["timeout_ms"] / 1000
    try:
        with tempfile.TemporaryFile() as source, tempfile.TemporaryFile() as output:
            source.write(canonical_json_bytes(request))
            source.seek(0)
            process = subprocess.Popen(
                [sys.executable, "-I", "-c", _WORKER_BOOT, root, str(output_cap)],
                stdin=source,
                stdout=output,
                stderr=subprocess.DEVNULL,
            )
            try:
                while process.poll() is None:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        return _MeasuredAnswer(Verdict.TIMEOUT, None, "timeout", 0, peak)
                    try:
                        rss = _sample_rss(process.pid)
                        if rss <= 0:
                            if process.poll() is not None and peak:
                                break
                            return _MeasuredAnswer(Verdict.ERROR, None, "rss_measurement_failed", 0, peak)
                        peak = max(peak, rss)
                        if peak > limits["max_worker_rss_bytes"]:
                            return _MeasuredAnswer(Verdict.UNKNOWN, None, "rss_limit", 0, peak)
                    except OSError:
                        if process.poll() is not None and peak:
                            break
                        return _MeasuredAnswer(Verdict.ERROR, None, "rss_measurement_failed", 0, peak)
                    time.sleep(min(0.01, max(0, deadline - time.monotonic())))
                if not peak:
                    return _MeasuredAnswer(Verdict.ERROR, None, "rss_measurement_failed")
                if time.monotonic() >= deadline:
                    return _MeasuredAnswer(Verdict.TIMEOUT, None, "timeout", 0, peak)
                output.seek(0)
                raw = output.read(output_cap + 1)
                if process.returncode != 0 or len(raw) > output_cap:
                    return _MeasuredAnswer(Verdict.ERROR, None, "worker_failed", 0, peak)
            finally:
                if process.poll() is None:
                    process.kill()
                process.wait()
    except (OSError, ValueError):
        return _MeasuredAnswer(Verdict.ERROR, None, "worker_failed", 0, peak)
    try:
        reply = loads_strict(raw)
        if type(reply) is not dict:
            raise ValueError
        if set(reply) == {"error"} and type(reply["error"]) is str:
            detail = reply["error"]
            return _MeasuredAnswer(
                Verdict.UNAVAILABLE if detail == "solver_missing" else Verdict.ERROR, None, detail, 0, peak
            )
        if set(reply) != {"verdict", "certificate", "detail", "work"}:
            raise ValueError
        verdict = Verdict(reply["verdict"])
        if type(reply["detail"]) is not str or type(reply["work"]) is not int or reply["work"] < 0:
            raise ValueError
        return _MeasuredAnswer(verdict, reply["certificate"], reply["detail"], reply["work"], peak)
    except (BettongError, ValueError, TypeError, KeyError):
        return _MeasuredAnswer(Verdict.ERROR, None, "worker_protocol", 0, peak)


def _certificate_numbers_fit(certificate: object, limit: int) -> bool:
    pending = [certificate]
    while pending:
        item = pending.pop()
        if type(item) is str and len(item) > limit:
            return False
        if type(item) is dict:
            pending.extend(item.values())
        elif type(item) is list:
            pending.extend(item)
    return True


def search(
    plan: dict[str, Any],
    claim: dict[str, Any],
    limits: Mapping[str, int],
    authorize: Callable[..., bool],
    charge: Callable[[dict[str, Any], float], bool],
    *,
    solver_check: Callable[[object, float], bool],
    persist: Callable[[dict[str, Any], float], bool],
    deadline: float,
    prior: Sequence[dict[str, Any]] = (),
) -> list[dict[str, Any]]:
    """Search the frozen roster, reserving worst-case resources durably before every attempt.

    ``deadline`` is the host's absolute monotonic deadline. The host must supervise this entire
    call and terminate it at that deadline, including while callbacks or parent checks run.
    The trusted callbacks receive the same deadline and must obey it. ``charge`` atomically
    reserves cumulative resources across restarts, including replay checking; reservations
    survive interruption. ``persist`` durably records each result before search continues.
    ``prior`` must be the complete trusted durable attempt history. The result is not a receipt.
    """
    if type(deadline) not in (float, int) or not deadline > time.monotonic():
        _fail("conclusion_limit")
    if type(limits.get("max_total_ms")) is not int or limits["max_total_ms"] <= 0:
        _fail("conclusion_invalid")
    deadline = min(deadline, time.monotonic() + limits["max_total_ms"] / 1000)

    def live() -> None:
        if time.monotonic() >= deadline:
            _fail("conclusion_limit")

    def host_authorize(
        kind: str, authority: str, identifier: str, attribute: str, value: object, requires: tuple[str, ...]
    ) -> bool:
        live()
        result = authorize(kind, authority, identifier, attribute, value, requires, deadline)
        live()
        return result is True

    validate_plan(plan, host_authorize)
    live()
    required = required_queries(plan, claim)
    extra = {"max_query_certificate_bytes", "max_query_check_work", "max_total_ms", "max_worker_rss_bytes"}
    if set(limits) != set(_CEILINGS) | extra:
        _fail("conclusion_invalid")
    for key, value in limits.items():
        if type(value) is not int or value <= 0:
            _fail("conclusion_invalid")
        if key in _CEILINGS and value > _CEILINGS[key]:
            _fail("conclusion_limit")
    if limits["max_worker_rss_bytes"] > 2147483648:
        _fail("conclusion_limit")
    if (
        limits["max_query_certificate_bytes"] > limits["max_certificate_bytes"]
        or limits["max_query_check_work"] > limits["max_check_work"]
    ):
        _fail("conclusion_limit")
    dimensions = {
        "max_variables": len(plan["variables"]),
        "max_groups": len(plan["groups"]),
        "max_readings": len(plan["readings"]),
        "max_constraints": len(plan["constraints"]),
        "max_terms": sum(len(c["terms"]) for c in plan["constraints"]),
        "max_queries": len(required),
    }
    if any(n > limits[k] for k, n in dimensions.items()):
        _fail("conclusion_limit")
    for v in plan["variables"]:
        _number(v["low"], limits["max_rational_chars"])
        _number(v["high"], limits["max_rational_chars"])
    for c in plan["constraints"]:
        _number(c["constant"], limits["max_rational_chars"])
        for term in c["terms"]:
            _number(term["coefficient"], limits["max_rational_chars"])
    if claim["kind"] in ("feasible", "possible_some"):
        for value in claim["display"]["witness"]:
            _number(value, limits["max_rational_chars"])
    roster = {query_key(*q): q for q in required}
    if len(roster) != len(required):
        _fail("conclusion_binding")
    attempts: list[dict[str, Any]] = []
    solved: dict[str, dict[str, Any]] = {}
    prior_bytes = prior_work = 0
    for attempt in prior:
        _object(
            attempt,
            {
                "plan_digest",
                "key",
                "reading",
                "groups",
                "verdict",
                "certificate",
                "detail",
                "work",
                "sampled_peak_rss_bytes",
            },
        )
        key = attempt["key"]
        if (
            attempt["plan_digest"] != plan["digest"]
            or type(key) is not str
            or key not in roster
            or type(attempt["groups"]) is not list
            or type(attempt["verdict"]) is not str
            or (attempt["reading"], tuple(attempt["groups"])) != roster[key]
            or attempt["verdict"] not in set(Verdict)
            or type(attempt["detail"]) is not str
            or type(attempt["work"]) is not int
            or attempt["work"] < 0
            or type(attempt["sampled_peak_rss_bytes"]) is not int
            or attempt["sampled_peak_rss_bytes"] < 0
        ):
            _fail("conclusion_binding")
        verdict = Verdict(attempt["verdict"])
        cert = attempt["certificate"]
        if verdict in (Verdict.SAT, Verdict.UNSAT):
            if len(canonical_json_bytes(cert)) > limits[
                "max_query_certificate_bytes"
            ] or not _certificate_numbers_fit(cert, limits["max_rational_chars"]):
                _fail("conclusion_limit")
            live()
            reservation = {
                "plan_digest": plan["digest"],
                "key": key,
                "reading": attempt["reading"],
                "groups": attempt["groups"],
                "queries": 0,
                "certificate_bytes": 0,
                "check_work": limits["max_query_check_work"],
                "timeout_ms": 0,
                "max_worker_rss_bytes": 0,
            }
            if charge(reservation, deadline) is not True:
                _fail("conclusion_limit")
            live()
            replay_work = [limits["max_query_check_work"]]
            if key in solved or not check_answer(
                compile_problem(plan, *roster[key]),
                verdict,
                cert,
                max_cases=limits["max_cases"],
                max_splits=limits["max_splits"],
                work=replay_work,
            ):
                if replay_work[0] < 0:
                    _fail("conclusion_limit")
                _fail("conclusion_evidence_invalid")
            live()
            prior_work += limits["max_query_check_work"] - replay_work[0]
            solved[key] = attempt
            prior_bytes += len(canonical_json_bytes(cert))
        elif cert is not None:
            _fail("conclusion_invalid")
        prior_work += attempt["work"]
        attempts.append(attempt)
    remaining = sorted(
        (q for q in required if query_key(*q) not in solved), key=lambda q: (bool(q[1]), query_key(*q))
    )
    if (
        prior_bytes + len(remaining) * limits["max_query_certificate_bytes"] > limits["max_certificate_bytes"]
        or prior_work + len(remaining) * limits["max_query_check_work"] > limits["max_check_work"]
        or len(remaining) * limits["timeout_ms"] > limits["max_total_ms"]
    ):
        _fail("conclusion_limit")
    try:
        z3, _ = _z3()
    except BettongError as error:
        if error.code != "solver_missing":
            raise
        z3 = None
    live()
    if z3 is not None and solver_check(z3, deadline) is not True:
        _fail("conclusion_binding")
    live()
    for reading, groups in remaining:
        key = query_key(reading, groups)
        reservation = {
            "plan_digest": plan["digest"],
            "key": key,
            "reading": reading,
            "groups": list(groups),
            "queries": 1,
            "certificate_bytes": limits["max_query_certificate_bytes"],
            "check_work": limits["max_query_check_work"],
            "timeout_ms": limits["timeout_ms"],
            "max_worker_rss_bytes": limits["max_worker_rss_bytes"],
        }
        live()
        if charge(reservation, deadline) is not True:
            _fail("conclusion_limit")
        live()
        peak = 0
        if z3 is None:
            verdict, cert, detail, work = Verdict.UNAVAILABLE, None, "solver_missing", 0
        else:
            remaining_ms = int((deadline - time.monotonic()) * 1000)
            if remaining_ms <= 0:
                _fail("conclusion_limit")
            worker_limits = {**limits, "timeout_ms": min(limits["timeout_ms"], remaining_ms)}
            answer = _run_solver(plan, reading, groups, worker_limits, z3)
            live()
            verdict, cert, detail, work = answer.verdict, answer.certificate, answer.detail, answer.work
            peak = getattr(answer, "sampled_peak_rss_bytes", 0)
            if (
                (cert is not None and len(canonical_json_bytes(cert)) > limits["max_query_certificate_bytes"])
                or work > limits["max_query_check_work"]
                or not _certificate_numbers_fit(cert, limits["max_rational_chars"])
            ):
                verdict, cert, detail = Verdict.UNKNOWN, None, "resource_limit"
            if verdict in (Verdict.SAT, Verdict.UNSAT):
                remaining_work = [limits["max_query_check_work"] - work]
                if not check_answer(
                    compile_problem(plan, reading, groups),
                    verdict,
                    cert,
                    max_cases=limits["max_cases"],
                    max_splits=limits["max_splits"],
                    work=remaining_work,
                ):
                    if remaining_work[0] < 0:
                        verdict, cert, detail = Verdict.UNKNOWN, None, "resource_limit"
                    else:
                        verdict, cert, detail = Verdict.ERROR, None, "certificate_invalid"
                work = limits["max_query_check_work"] - max(0, remaining_work[0])
            elif cert is not None:
                verdict, cert, detail = Verdict.ERROR, None, "worker_protocol"
        attempt = {
            "plan_digest": plan["digest"],
            "key": key,
            "reading": reading,
            "groups": list(groups),
            "verdict": str(verdict),
            "certificate": cert,
            "detail": detail,
            "work": work,
            "sampled_peak_rss_bytes": peak,
        }
        live()
        if persist(attempt, deadline) is not True:
            _fail("conclusion_limit")
        live()
        attempts.append(attempt)
    return attempts


def check_premises(
    plan: dict[str, Any],
    claim: dict[str, Any],
    attempts: Sequence[dict[str, Any]],
    *,
    max_cases: int,
    max_splits: int,
    max_work: int,
) -> None:
    """Check the exact required roster and displayed witness, without claiming external acceptance.

    Call only after plan and host bindings have been validated. A separate pinned checker and
    receipt remain necessary to establish a verified conclusion.
    """
    roster = required_queries(plan, claim)
    expected = {query_key(*q): q for q in roster}
    selected: dict[str, dict[str, Any]] = {}
    for attempt in attempts:
        key = attempt.get("key")
        if type(key) is not str or key not in expected or key in selected:
            _fail("conclusion_roster")
        reading, groups = expected[key]
        if (
            attempt.get("plan_digest") != plan["digest"]
            or attempt.get("reading") != reading
            or attempt.get("groups") != list(groups)
        ):
            _fail("conclusion_binding")
        selected[key] = attempt
    if set(selected) != set(expected):
        _fail("conclusion_roster")
    if type(max_work) is not int or max_work <= 0 or max_work > _CEILINGS["max_check_work"]:
        _fail("conclusion_limit")
    work = [max_work]
    full = tuple(claim["groups"])
    kind = claim["kind"]
    for key, (reading, groups) in expected.items():
        attempt = selected[key]
        wanted = Verdict.SAT if kind in ("feasible", "possible_some") or groups != full else Verdict.UNSAT
        if attempt.get("verdict") != wanted:
            _fail("conclusion_evidence_invalid")
        certificate = attempt.get("certificate")
        if not check_answer(
            compile_problem(plan, reading, groups),
            wanted,
            certificate,
            max_cases=max_cases,
            max_splits=max_splits,
            work=work,
        ):
            _fail("conclusion_evidence_invalid")
        if kind in ("feasible", "possible_some") and (
            not isinstance(certificate, dict) or certificate.get("point") != claim["display"]["witness"]
        ):
            _fail("conclusion_binding")


def minimize_conflict(
    plan: dict[str, Any],
    reading: str,
    groups: list[str],
    limits: Mapping[str, int],
    authorize: Callable[..., bool],
    charge: Callable[[dict[str, Any], float], bool],
    *,
    solver_check: Callable[[object, float], bool],
    persist: Callable[[dict[str, Any], float], bool],
    deadline: float,
    prior: Sequence[dict[str, Any]] = (),
) -> dict[str, Any]:
    """Probe deletions in group order and retain the last independently refuted set.

    A complete inclusion-minimality claim still requires its exact deletion premises and the
    separate conclusion checker. Prior attempts and all reservations must be durably retained
    by the host; each probe records the conflict that triggered it.
    """
    if type(deadline) not in (int, float) or deadline <= time.monotonic():
        _fail("conclusion_limit")
    deadline = min(deadline, time.monotonic() + limits["max_total_ms"] / 1000)

    def check_authority(*args: Any) -> bool:
        if time.monotonic() >= deadline:
            _fail("conclusion_limit")
        result = authorize(*args, deadline)
        if time.monotonic() >= deadline:
            _fail("conclusion_limit")
        return result is True

    validate_plan(plan, check_authority)
    initial = {"kind": "infeasible", "reading": reading, "groups": groups, "display": {}}
    required_queries(plan, initial)
    worst = len(groups) + 2
    # Every deletion can recheck the retained background as well as its candidate.
    checks = 2 + 2 * len(groups)
    try:
        if (
            worst > limits["max_queries"]
            or worst * limits["max_query_certificate_bytes"] > limits["max_certificate_bytes"]
            or checks * limits["max_query_check_work"] > limits["max_check_work"]
            or checks * limits["timeout_ms"] > limits["max_total_ms"]
        ):
            _fail("conclusion_limit")
    except (KeyError, TypeError):
        _fail("conclusion_invalid")
    attempts = list(prior)
    probes: list[dict[str, Any]] = []
    conflict: list[str] | None = None

    def query(selected: list[str]) -> dict[str, Any]:
        question = {"kind": "infeasible", "reading": reading, "groups": selected, "display": {}}
        keys = {query_key(*identity) for identity in required_queries(plan, question)}
        old = [item for item in attempts if item.get("key") in keys]
        rows = search(
            plan,
            question,
            limits,
            authorize,
            charge,
            solver_check=solver_check,
            persist=persist,
            deadline=deadline,
            prior=old,
        )
        attempts.extend(rows[len(old) :])
        matching = [item for item in rows if item["key"] == query_key(reading, selected)]
        return matching[-1]

    background_question = {"kind": "infeasible", "reading": reading, "groups": groups, "display": {}}
    initial_rows = search(
        plan,
        background_question,
        limits,
        authorize,
        charge,
        solver_check=solver_check,
        persist=persist,
        deadline=deadline,
        prior=[
            a
            for a in attempts
            if a.get("key") in {query_key(*q) for q in required_queries(plan, background_question)}
        ],
    )
    initial_keys = {query_key(*q) for q in required_queries(plan, background_question)}
    old_count = sum(1 for a in attempts if a.get("key") in initial_keys)
    attempts.extend(initial_rows[old_count:])
    latest = {a["key"]: a for a in initial_rows}
    background = latest[query_key(reading, ())]
    full = latest[query_key(reading, groups)]
    if background["verdict"] != "SAT" or full["verdict"] != "UNSAT":
        return {"conflict": None, "attempts": attempts, "probes": probes, "complete": False}
    conflict = list(groups)
    for removed in groups:
        candidate = [group for group in conflict if group != removed]
        if not candidate:
            outcome = background
        else:
            try:
                outcome = query(candidate)
            except ValidationError as error:
                if error.code != "conclusion_limit":
                    raise
                probes.append(
                    {
                        "from": list(conflict),
                        "removed": removed,
                        "groups": candidate,
                        "verdict": "UNKNOWN",
                        "reason": "budget_exhausted",
                    }
                )
                return {"conflict": conflict, "attempts": attempts, "probes": probes, "complete": False}
        verdict = outcome["verdict"]
        probes.append(
            {
                "from": list(conflict),
                "removed": removed,
                "groups": candidate,
                "verdict": verdict,
                "reason": outcome["detail"],
            }
        )
        if verdict == "UNSAT":
            conflict = candidate
        elif verdict != "SAT":
            return {"conflict": conflict, "attempts": attempts, "probes": probes, "complete": False}
    return {"conflict": conflict, "attempts": attempts, "probes": probes, "complete": True}
