"""Exercise the actual Lean conclusion protocol with a retained A1 proof roster.

The A1 certificates are fixed data. Replaying the checker does not require Z3.
Set BETTONG_LEAN_REQUIRED=1 to require an already-built checker.
"""

from __future__ import annotations

import copy
import hashlib
import os
import subprocess
from pathlib import Path

import pytest

from bettong.canonical import canonical_json_bytes, digest_of, loads_strict, seal_record, verify_seal
from bettong.leanbridge import _conclusion_frames

PROGRAM = Path(__file__).resolve().parents[1] / "lean/.lake/build/bin/bettong-check"
LIMITS = {
    "max_variables": 64,
    "max_groups": 64,
    "max_readings": 16,
    "max_constraints": 256,
    "max_terms": 4096,
    "max_queries": 64,
    "max_certificate_bytes": 524288,
    "max_request_bytes": 2097152,
    "max_response_bytes": 1048576,
    "max_rational_chars": 1000,
    "max_cases": 1024,
    "max_splits": 4096,
    "max_check_work": 1000000,
    "timeout_ms": 60000,
}
POINTS = {
    (): ["0", "0", "0"],
    ("a",): ["4", "4", "0"],
    ("b",): ["5", "0", "5"],
    ("c",): ["10", "0", "10"],
    ("a", "b"): ["9", "4", "5"],
    ("a", "c"): ["10", "4", "6"],
    ("b", "c"): ["10", "5", "5"],
}
FULL = ("a", "b", "c")


def plan():
    authority = "a" * 64
    origin = {"kind": "independent_domain", "authority": authority, "requires": []}
    variables = [
        {
            "id": name,
            "unit": "widget",
            "low": "0",
            "high": "15",
            "whole": True,
            "low_origin": origin,
            "high_origin": origin,
            "whole_origin": origin,
        }
        for name in ("t", "x", "y")
    ]

    def constraint(name, coefficients, constant, groups=()):
        return {
            "id": name,
            "reading": "r",
            "requires": list(groups),
            "relation": "=",
            "terms": [{"variable": k, "coefficient": str(v)} for k, v in sorted(coefficients.items())],
            "constant": str(constant),
            "origin": {"authority": authority, "requires": list(groups)},
        }

    return seal_record(
        {
            "schema": "bettong.joint-plan/1",
            "variables": variables,
            "groups": list(FULL),
            "readings": [{"id": "r", "admissible": True}],
            "constraints": [
                constraint("background", {"t": -1, "x": 1, "y": 1}, 0),
                constraint("report-a", {"x": 1}, -4, ("a",)),
                constraint("report-b", {"y": 1}, -5, ("b",)),
                constraint("report-c", {"t": 1}, -10, ("c",)),
            ],
        }
    )


def premise(groups):
    identity = {"reading": "r", "groups": list(groups)}
    if groups == FULL:
        verdict = "UNSAT"
        certificate = {"cases": [{"combine": [[7, "1"], [8, "1"], [10, "1"], [13, "1"]]}]}
    else:
        verdict = "SAT"
        certificate = {"point": list(POINTS[groups])}
    return {
        **identity,
        "key": digest_of(identity),
        "verdict": verdict,
        "certificate": certificate,
        "max_cases": 1024,
        "max_splits": 4096,
    }


def request(kind="pairwise_conflict"):
    groups = ("a", "b") if kind in {"feasible", "possible_some"} else FULL
    claim = {
        "kind": kind,
        "reading": None if kind == "impossible_all" else "r",
        "groups": list(groups),
        "display": {"witness": list(POINTS[groups])} if kind in {"feasible", "possible_some"} else {},
    }
    if kind in {"feasible", "possible_some"}:
        roster = [groups]
    elif kind in {"infeasible", "impossible_all"}:
        roster = [(), FULL]
    elif kind == "minimal_conflict":
        roster = [(), FULL, ("a", "b"), ("a", "c"), ("b", "c")]
    else:
        roster = [*POINTS, FULL]
    premises = sorted((premise(groups) for groups in roster), key=lambda row: row["key"])
    return seal_record(
        {
            "schema": "bettong.conclusion-request/1",
            "semantics": "joint-linear/1",
            "execution_freeze": "b" * 64,
            "plan": plan(),
            "claim": claim,
            "premises": premises,
            "limits": dict(LIMITS),
        }
    )


def frame(value):
    return canonical_json_bytes(value) + b"\n"


@pytest.fixture(scope="module")
def checker():
    path = Path(os.environ.get("BETTONG_CONCLUSION_TEST_CHECKER", str(PROGRAM)))
    if not path.is_file():
        if os.environ.get("BETTONG_LEAN_REQUIRED") == "1":
            pytest.fail(f"Lean checker missing at {path}; run make lean")
        pytest.skip("the Lean checker is not built")
    return path


def invoke(checker, raw):
    return subprocess.run(
        [str(checker), "--conclusions-v1"], input=raw, capture_output=True, timeout=60, check=False
    )


def responses(checker, requests):
    run = invoke(checker, b"".join(frame(item) for item in requests))
    assert run.returncode == 0, (run.returncode, run.stderr)
    assert run.stderr == b""
    lines = run.stdout.splitlines(keepends=True)
    assert len(lines) == len(requests)
    result = []
    for line, item in zip(lines, requests, strict=True):
        assert line.endswith(b"\n")
        response = loads_strict(line)
        assert frame(response) == line
        assert set(response) == {
            "schema",
            "semantics",
            "request_digest",
            "claim_digest",
            "accepted",
            "reason",
            "work",
            "digest",
        }
        assert response["schema"] == "bettong.conclusion-response/1"
        assert response["semantics"] == "joint-linear/1"
        assert response["request_digest"] == item["digest"]
        assert response["claim_digest"] == digest_of(item["claim"])
        assert type(response["accepted"]) is bool
        assert type(response["work"]) is int and 0 <= response["work"] <= item["limits"]["max_check_work"]
        assert verify_seal(response)
        result.append(response)
    return result


@pytest.mark.parametrize(
    "kind",
    ["feasible", "infeasible", "pairwise_conflict", "minimal_conflict", "possible_some", "impossible_all"],
)
def test_six_a1_conclusions_from_retained_certificates(checker, kind):
    (response,) = responses(checker, [request(kind)])
    assert response["accepted"] is True and response["reason"] is None
    assert response["work"] > 0


def test_batch_keeps_each_claim_and_response_bound_and_ordered(checker):
    items = [request("infeasible"), request("possible_some"), request("pairwise_conflict")]
    result = responses(checker, items)
    assert all(row["accepted"] and row["reason"] is None for row in result)
    assert len({row["request_digest"] for row in result}) == len(result)


def test_python_transport_replays_real_checker_without_solver(checker):
    accepted = request("feasible")
    refused = request("infeasible")
    refused["premises"].pop()
    refused = seal_record(refused)
    pin = hashlib.sha256(checker.read_bytes()).hexdigest()
    result = _conclusion_frames(str(checker.resolve()), pin, [frame(accepted), frame(refused)], 60000)
    assert [(row["accepted"], row["reason"]) for row in result] == [
        (True, None),
        (False, "conclusion_roster"),
    ]


@pytest.mark.parametrize(
    "mutation,code",
    [
        ("plan_seal", "conclusion_binding"),
        ("request_seal", "conclusion_binding"),
        ("missing", "conclusion_roster"),
        ("duplicate", "conclusion_roster"),
        ("changed_point", "conclusion_evidence_invalid"),
        ("changed_refutation", "conclusion_evidence_invalid"),
        ("wrong_display", "conclusion_evidence_invalid"),
        ("unknown_constructor", "conclusion_unsupported"),
        ("invalid_scope", "conclusion_invalid"),
    ],
)
def test_mutations_refuse_with_stable_code(checker, mutation, code):
    item = request("feasible" if mutation == "wrong_display" else "pairwise_conflict")
    if mutation == "plan_seal":
        item["plan"]["variables"][0]["high"] = "14"
    elif mutation == "request_seal":
        item["execution_freeze"] = "c" * 64
    elif mutation == "missing":
        item["premises"].pop()
    elif mutation == "duplicate":
        item["premises"].insert(1, copy.deepcopy(item["premises"][0]))
    elif mutation == "changed_point":
        next(p for p in item["premises"] if p["verdict"] == "SAT")["certificate"]["point"][0] = "15"
    elif mutation == "changed_refutation":
        next(p for p in item["premises"] if p["verdict"] == "UNSAT")["certificate"]["cases"][0]["combine"][0][
            1
        ] = "0"
    elif mutation == "wrong_display":
        item["claim"]["display"]["witness"] = ["8", "4", "5"]
    elif mutation == "unknown_constructor":
        item["claim"]["kind"] = "unknown"
    elif mutation == "invalid_scope":
        item["claim"]["groups"] = ["a", "missing"]
    if mutation != "request_seal":
        item = seal_record(item)
    (response,) = responses(checker, [item])
    assert response["accepted"] is False and response["reason"] == code


def test_work_limit_is_inclusive_and_exhaustion_refuses(checker):
    item = request()
    (first,) = responses(checker, [item])
    assert first["accepted"] and first["work"] > 1
    item["limits"]["max_check_work"] = first["work"]
    (exact,) = responses(checker, [seal_record(item)])
    assert exact["accepted"] and exact["work"] == first["work"]
    item["limits"]["max_check_work"] -= 1
    (short,) = responses(checker, [seal_record(item)])
    assert short["accepted"] is False and short["reason"] == "conclusion_limit"


@pytest.mark.parametrize(
    "dimension,exact",
    [
        ("max_variables", 3),
        ("max_groups", 3),
        ("max_readings", 1),
        ("max_constraints", 4),
        ("max_terms", 6),
        ("max_queries", 8),
    ],
)
def test_inclusive_structure_limits(checker, dimension, exact):
    item = request()
    item["limits"][dimension] = exact
    (accepted,) = responses(checker, [seal_record(item)])
    assert accepted["accepted"] is True
    if exact > 1:
        item["limits"][dimension] = exact - 1
        (refused,) = responses(checker, [seal_record(item)])
        assert refused["accepted"] is False and refused["reason"] == "conclusion_limit"


def test_certificate_bytes_are_inclusive(checker):
    item = request()
    size = sum(len(canonical_json_bytes(p["certificate"])) for p in item["premises"])
    item["limits"]["max_certificate_bytes"] = size
    (accepted,) = responses(checker, [seal_record(item)])
    assert accepted["accepted"]
    item["limits"]["max_certificate_bytes"] = size - 1
    (refused,) = responses(checker, [seal_record(item)])
    assert refused["accepted"] is False and refused["reason"] == "conclusion_limit"


def test_limit_refusal_precedes_unsupported_constructor(checker):
    item = request()
    item["claim"]["kind"] = "unknown"
    item["limits"]["max_terms"] = 5
    (refused,) = responses(checker, [seal_record(item)])
    assert refused["accepted"] is False and refused["reason"] == "conclusion_limit"


@pytest.mark.parametrize("raw", [b"{invalid}\n", b"{}\n", b'{"x":1,"x":1}\n', b"[]\n", b"\xff\n"])
def test_unbindable_frames_fail_closed(checker, raw):
    result = invoke(checker, raw)
    assert result.returncode != 0 and result.stdout == b""


def test_unterminated_frame_and_bad_later_frame_fail_without_partial_output(checker):
    item = frame(request())
    for raw in (item[:-1], item + b"{invalid}\n"):
        result = invoke(checker, raw)
        assert result.returncode != 0 and result.stdout == b""


def test_overlong_batch_fails_without_partial_output(checker):
    item = frame(request())
    for raw in (item * 65, b"x" * 2097153 + b"\n"):
        result = invoke(checker, raw)
        assert result.returncode != 0 and result.stdout == b""


@pytest.mark.parametrize("depth", [64, 512, 4096, 4104, 4105, 8192])
def test_deep_unbindable_json_fails_without_signal_or_output(checker, depth):
    # The proof profile specifies split and work limits but no JSON nesting
    # threshold. All of these are invalid request records regardless of depth.
    raw = b"[" * depth + b"0" + b"]" * depth + b"\n"
    result = invoke(checker, raw)
    assert result.returncode > 0 and result.stdout == b""


@pytest.mark.parametrize(
    "raw",
    [
        b'{"a":{"x":1,"x":2}}\n',
        b'{"a":1,"a":2}\n',
        b'{"a":[1,]}\n',
        b'{"a":"\\uD800"}\n',
        b'{"a":1e999999999}\n',
        b'{"a":123456789012345678901234567890}\n',
        b'{"a":true} trailing\n',
        b'{"a":"unterminated}\n',
    ],
)
def test_malformed_nested_values_fail_without_signal_or_output(checker, raw):
    result = invoke(checker, raw)
    assert result.returncode > 0 and result.stdout == b""


@pytest.mark.parametrize("where", ["bound", "coefficient", "point"])
def test_oversized_rational_refuses(checker, where):
    item = request("feasible")
    huge = "1" * 1001
    if where == "bound":
        item["plan"]["variables"][0]["high"] = huge
    elif where == "coefficient":
        item["plan"]["constraints"][0]["terms"][0]["coefficient"] = huge
    else:
        item["premises"][0]["certificate"]["point"][0] = huge
    if where != "point":
        item["plan"] = seal_record(item["plan"])
    (result,) = responses(checker, [seal_record(item)])
    assert result["accepted"] is False and result["reason"] == "conclusion_limit"


@pytest.mark.parametrize("where", ["reading", "group", "variable"])
def test_unknown_identity_refuses(checker, where):
    item = request("feasible")
    if where == "reading":
        item["claim"]["reading"] = "missing"
    elif where == "group":
        item["claim"]["groups"] = ["a", "missing"]
    else:
        item["plan"]["constraints"][0]["terms"][0]["variable"] = "missing"
        item["plan"] = seal_record(item["plan"])
    (result,) = responses(checker, [seal_record(item)])
    assert result["accepted"] is False and result["reason"] == "conclusion_invalid"


def test_wrong_verdict_is_bad_evidence_for_the_correct_query(checker):
    item = request()
    premise = next(row for row in item["premises"] if row["verdict"] == "UNSAT")
    premise["verdict"] = "SAT"
    premise["certificate"] = {"point": ["7", "4", "5"]}
    (reply,) = responses(checker, [seal_record(item)])
    assert not reply["accepted"] and reply["reason"] == "conclusion_evidence_invalid"


def test_too_small_response_limit_discards_batch_and_reaches_host(checker):
    from bettong.errors import BettongError

    accepted = request("feasible")
    item = request("infeasible")
    (reply,) = responses(checker, [item])
    size = len(frame(reply))
    item["limits"]["max_response_bytes"] = size
    (exact,) = responses(checker, [seal_record(item)])
    assert exact["accepted"] and len(frame(exact)) == size
    item["limits"]["max_response_bytes"] -= 1
    batch = [frame(accepted), frame(seal_record(item))]
    result = invoke(checker, b"".join(batch))
    assert (result.returncode, result.stdout, result.stderr) == (65, b"", b"")
    pin = hashlib.sha256(checker.read_bytes()).hexdigest()
    with pytest.raises(BettongError) as error:
        _conclusion_frames(str(checker.resolve()), pin, batch, 60000)
    assert error.value.code == "conclusion_limit"


def test_required_queries_exceed_limit_even_if_one_premise_is_missing(checker):
    item = request()
    item["premises"].pop()
    item["limits"]["max_queries"] = 7
    (reply,) = responses(checker, [seal_record(item)])
    assert not reply["accepted"] and reply["reason"] == "conclusion_limit"


def test_constraint_origin_requires_mismatch_is_binding_refusal(checker):
    item = request()
    item["plan"]["constraints"][1]["origin"]["requires"] = ["b"]
    item["plan"] = seal_record(item["plan"])
    (reply,) = responses(checker, [seal_record(item)])
    assert not reply["accepted"] and reply["reason"] == "conclusion_binding"


def test_structure_limit_precedes_malformed_freeze(checker):
    item = request()
    item["limits"]["max_terms"] = 5
    item["execution_freeze"] = "bad"
    (reply,) = responses(checker, [seal_record(item)])
    assert not reply["accepted"] and reply["reason"] == "conclusion_limit"


def test_displayed_witness_wrong_length_is_invalid(checker):
    item = request("feasible")
    item["claim"]["display"]["witness"] = ["9", "4"]
    (reply,) = responses(checker, [seal_record(item)])
    assert not reply["accepted"] and reply["reason"] == "conclusion_invalid"


def test_inadmissible_reading_precedes_stale_request_binding(checker):
    item = request("feasible")
    item["plan"]["readings"][0]["admissible"] = False
    item["plan"] = seal_record(item["plan"])
    (reply,) = responses(checker, [item])
    assert not reply["accepted"] and reply["reason"] == "conclusion_invalid"


def test_structure_limit_precedes_unsupported_semantics(checker):
    item = request()
    item["semantics"] = "joint-linear/unknown"
    item["limits"]["max_terms"] = 5
    (reply,) = responses(checker, [seal_record(item)])
    assert not reply["accepted"] and reply["reason"] == "conclusion_limit"


def test_universal_cap_precedes_malformed_freeze(checker):
    item = request("impossible_all")
    item["limits"]["max_queries"] = 1
    item["premises"].pop()
    item["execution_freeze"] = "bad"
    (reply,) = responses(checker, [seal_record(item)])
    assert not reply["accepted"] and reply["reason"] == "conclusion_limit"


@pytest.mark.parametrize("field,expected_work", [("max_request_bytes", 0), ("max_check_work", 1)])
def test_resource_envelope_refuses_before_json_parse(checker, field, expected_work):
    item = request()
    item["limits"][field] = 1
    item = seal_record(item)
    # A balanced but unparseable plan demonstrates refusal before JSON parsing.
    raw = frame(item).replace(b'"variables":', b'"variables"!:', 1)
    assert raw != frame(item)
    result = invoke(checker, raw)
    assert (result.returncode, result.stderr) == (0, b"")
    reply = loads_strict(result.stdout)
    assert frame(reply) == result.stdout and verify_seal(reply)
    assert not reply["accepted"] and reply["reason"] == "conclusion_limit"
    assert reply["work"] == expected_work
    assert reply["claim_digest"] == digest_of(item["claim"])
    assert reply["request_digest"] == item["digest"]


def test_nested_counter_and_quoted_delimiters_cannot_override_limit(checker):
    item = request()
    item["limits"]["max_check_work"] = 1
    item["claim"]["display"] = {"max_check_work": 1000000, "note": '"},12,{"'}
    (reply,) = responses(checker, [seal_record(item)])
    assert not reply["accepted"] and reply["reason"] == "conclusion_limit"
    assert reply["work"] == 1


def test_global_parsed_value_exhaustion_is_a_bound_refusal(checker):
    item = request("feasible")
    item["claim"]["display"]["witness"] = [0] * 1_000_001
    item = seal_record(item)
    assert len(frame(item)) < LIMITS["max_request_bytes"]
    (reply,) = responses(checker, [item])
    assert not reply["accepted"] and reply["reason"] == "conclusion_limit"
    assert reply["work"] == LIMITS["max_check_work"]


@pytest.mark.parametrize("owners", [None, ["a", "a"], ["A"]])
def test_malformed_ownership_is_invalid_before_binding(checker, owners):
    item = request()
    item["plan"]["constraints"][1]["origin"]["requires"] = owners
    item["plan"] = seal_record(item["plan"])
    (reply,) = responses(checker, [seal_record(item)])
    assert not reply["accepted"] and reply["reason"] == "conclusion_invalid"
