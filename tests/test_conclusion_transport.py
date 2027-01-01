"""Adversarial framed-transport checks using an isolated synthetic checker."""

import hashlib
import json
import sys
from pathlib import Path

import pytest

from bettong import leanbridge
from bettong.canonical import canonical_json_bytes, digest_of, seal_record
from bettong.errors import BettongError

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


def request(name="a", **limit_changes):
    plan = seal_record(
        {
            "schema": "bettong.joint-plan/1",
            "variables": [],
            "groups": [name],
            "readings": [{"id": "r", "admissible": True}],
            "constraints": [],
        }
    )
    claim = {"kind": "feasible", "reading": "r", "groups": [name], "display": {"witness": []}}
    body = seal_record(
        {
            "schema": "bettong.conclusion-request/1",
            "semantics": "joint-linear/1",
            "execution_freeze": "a" * 64,
            "plan": plan,
            "claim": claim,
            "premises": [],
            "limits": LIMITS | limit_changes,
        }
    )
    return canonical_json_bytes(body) + b"\n"


# The child creates responses from the input so the expected digests are independent of
# fixtures and each request in a batch has a distinct binding.
CHECKER = r"""
import hashlib, json, sys, time

def encode(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
def seal(body):
    body["digest"] = hashlib.sha256(encode(body)).hexdigest()
    return body

assert sys.argv[1:] == ["--conclusions-v1"]
requests = [json.loads(line) for line in sys.stdin.buffer]
mode = MODE
if mode == "marker":
    open(sys.argv[0] + ".started", "w").close()
if mode == "timeout":
    time.sleep(5)
if mode == "exit":
    sys.exit(3)
if mode == "stderr":
    print("unexpected", file=sys.stderr)
responses = []
for request in requests:
    body = {"schema": "bettong.conclusion-response/1", "semantics": "joint-linear/1",
            "request_digest": request["digest"],
            "claim_digest": hashlib.sha256(encode(request["claim"])).hexdigest(),
            "accepted": mode != "refusal", "reason": "conclusion_limit" if mode == "refusal" else None,
            "work": 3}
    if mode == "request_binding": body["request_digest"] = "f" * 64
    if mode == "claim_binding": body["claim_digest"] = "f" * 64
    if mode == "bool": body["accepted"] = 1
    if mode == "bool_work": body["work"] = True
    if mode == "negative_work": body["work"] = -1
    if mode == "over_work": body["work"] = request["limits"]["max_check_work"] + 1
    if mode == "reason": body["reason"] = "conclusion_invalid"
    if mode == "extra_field": body["extra"] = True
    body = seal(body)
    if mode == "bad_seal": body["digest"] = "0" * 64
    responses.append(encode(body) + b"\n")
if mode == "reverse": responses.reverse()
if mode == "extra": responses.append(responses[-1])
if mode == "missing": responses.pop()
if mode == "truncated": responses[-1] = responses[-1][:-1]
if mode == "malformed": responses[-1] = b"{invalid}\n"
if mode == "noncanonical": responses[-1] = json.dumps(json.loads(responses[-1]), indent=1).encode() + b"\n"
if mode == "oversize": responses[-1] = b"x" * (1048576 + 1) + b"\n"
sys.stdout.buffer.write(b"".join(responses))
"""


@pytest.fixture
def checker(tmp_path):
    def make(mode):
        script = tmp_path / ("checker_" + mode)
        script.write_text(f"#!{sys.executable}\nMODE = {mode!r}\n" + CHECKER)
        script.chmod(0o700)
        return str(script), hashlib.sha256(script.read_bytes()).hexdigest()

    return make


def run(checker, mode="ok", frames=None, timeout_ms=2000):
    path, pin = checker(mode)
    return leanbridge._conclusion_frames(path, pin, frames or [request()], timeout_ms)


def test_accepted_batch_retains_order_and_exact_bindings(checker):
    frames = [request("a"), request("b")]
    responses = run(checker, frames=frames)
    assert len(responses) == 2
    for frame, response in zip(frames, responses, strict=True):
        original = json.loads(frame)
        assert response["accepted"] is True
        assert response["reason"] is None
        assert response["request_digest"] == original["digest"]
        assert response["claim_digest"] == digest_of(original["claim"])
        assert response["digest"] == digest_of({k: v for k, v in response.items() if k != "digest"})


def test_sealed_refusal_is_preserved(checker):
    (response,) = run(checker, "refusal")
    assert response["accepted"] is False
    assert response["reason"] == "conclusion_limit"


@pytest.mark.parametrize(
    "mode",
    [
        "request_binding",
        "claim_binding",
        "bool",
        "bool_work",
        "negative_work",
        "over_work",
        "reason",
        "extra_field",
        "bad_seal",
        "reverse",
        "extra",
        "missing",
        "truncated",
        "malformed",
        "noncanonical",
        "oversize",
        "exit",
        "stderr",
    ],
)
def test_invalid_responses_never_support_acceptance(checker, mode):
    frames = [request("a"), request("b")] if mode in {"reverse", "missing"} else [request()]
    with pytest.raises(BettongError):
        run(checker, mode, frames)


def test_timeout_is_explicit_and_never_accepted(checker):
    with pytest.raises(BettongError) as failure:
        run(checker, "timeout", timeout_ms=50)
    assert failure.value.code == "conclusion_checker_timeout"


def test_wrong_checker_digest_is_refused_before_execution(checker):
    path, _ = checker("marker")
    with pytest.raises(BettongError) as failure:
        leanbridge._conclusion_frames(path, "0" * 64, [request()], 2000)
    assert failure.value.code == "conclusion_installation"
    assert not Path(path + ".started").exists()


def test_response_frame_limit_is_inclusive(checker):
    frame = request(max_response_bytes=1)
    with pytest.raises(BettongError):
        run(checker, frames=[frame])


@pytest.mark.parametrize(
    ("mode", "code"),
    [
        ("request_binding", "conclusion_binding"),
        ("claim_binding", "conclusion_binding"),
        ("bad_seal", "conclusion_binding"),
        ("over_work", "conclusion_limit"),
        ("oversize", "conclusion_limit"),
        ("malformed", "conclusion_protocol"),
        ("reverse", "conclusion_binding"),
        ("extra", "conclusion_protocol"),
        ("missing", "conclusion_protocol"),
        ("exit", "conclusion_protocol"),
        ("stderr", "conclusion_protocol"),
    ],
)
def test_failure_codes_preserve_the_kind_of_failure(checker, mode, code):
    frames = [request("a"), request("b")] if mode in {"reverse", "missing"} else [request()]
    with pytest.raises(BettongError) as failure:
        run(checker, mode, frames)
    assert failure.value.code == code


def test_duplicate_requests_are_rejected_before_dispatch(checker):
    frame = request()
    with pytest.raises(BettongError) as failure:
        run(checker, frames=[frame, frame])
    assert failure.value.code == "conclusion_binding"


def test_request_size_and_timeout_obey_its_sealed_limits(checker):
    with pytest.raises(BettongError) as failure:
        run(checker, frames=[request(max_request_bytes=1)])
    assert failure.value.code == "conclusion_limit"
    with pytest.raises(BettongError) as failure:
        run(checker, frames=[request(timeout_ms=10)], timeout_ms=11)
    assert failure.value.code == "conclusion_limit"


@pytest.mark.parametrize("bad_timeout", [True, 0, -1, 60001, 0.5])
def test_invalid_host_timeout_is_rejected(checker, bad_timeout):
    with pytest.raises(BettongError) as failure:
        run(checker, timeout_ms=bad_timeout)
    assert failure.value.code == "conclusion_limit"


def test_exact_response_frame_byte_limit(checker):
    (initial,) = run(checker)
    frame_bytes = len(canonical_json_bytes(initial)) + 1
    exact = request(max_response_bytes=frame_bytes)
    (response,) = run(checker, frames=[exact])
    assert len(canonical_json_bytes(response)) + 1 == frame_bytes
    with pytest.raises(BettongError) as failure:
        run(checker, frames=[request(max_response_bytes=frame_bytes - 1)])
    assert failure.value.code == "conclusion_limit"


def test_exact_request_frame_byte_limit(checker):
    length = 1000
    for _ in range(8):
        frame = request(max_request_bytes=length)
        next_length = len(frame)
        if next_length == length:
            break
        length = next_length
    assert len(frame) == length
    assert run(checker, frames=[frame])[0]["accepted"] is True
    oversized = request(max_request_bytes=length - 1)
    assert len(oversized) > length - 1
    with pytest.raises(BettongError) as failure:
        run(checker, frames=[oversized])
    assert failure.value.code == "conclusion_limit"


def test_expired_launch_reservation_never_starts_checker(checker):
    path, pin = checker("marker")
    with leanbridge._starting, pytest.raises(BettongError) as failure:
        leanbridge._conclusion_frames(path, pin, [request()], 25)
    assert failure.value.code == "conclusion_checker_timeout"
    assert not Path(path + ".started").exists()
