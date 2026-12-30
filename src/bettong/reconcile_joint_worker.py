"""Private subprocess entry point for bounded joint search."""

import os
import sys
from typing import Any

import bettong.linear as linear
from bettong.canonical import canonical_json_bytes, loads_strict
from bettong.errors import BettongError
from bettong.linear import _solve_problem
from bettong.reconcile_joint import compile_problem
from bettong.solver import _z3


def main() -> None:
    """Solve one parent-validated question and write one bounded JSON reply."""
    try:
        reply: dict[str, Any]
        with os.fdopen(os.dup(0), "rb") as source:
            request = loads_strict(source.read(2097153))
        z3, _ = _z3()
        original_z3 = linear._z3

        def limited_z3() -> Any:
            module, context = original_z3()
            module.set_param("memory_max_size", request["solver_memory_mb"])
            return module, context

        linear._z3 = limited_z3
        if [z3.__file__, z3.get_version_string()] != request["solver_identity"]:
            reply = {"error": "solver_binding"}
        else:
            answer = _solve_problem(
                compile_problem(request["plan"], request["reading"], request["groups"]),
                timeout_seconds=request["timeout_ms"] / 1000,
                max_cases=request["max_cases"],
                max_splits=request["max_splits"],
                max_check_work=request["max_check_work"],
            )
            reply = {
                "verdict": str(answer.verdict),
                "certificate": answer.certificate,
                "detail": answer.detail,
                "work": answer.work,
            }
        sys.stdout.buffer.write(canonical_json_bytes(reply))
    except BettongError as error:
        sys.stdout.buffer.write(canonical_json_bytes({"error": error.code}))
    except Exception:
        sys.stdout.buffer.write(canonical_json_bytes({"error": "search_error"}))
