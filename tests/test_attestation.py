"""Verifier attestations and separation of duties (SPEC 7.6, 12). Assertions use error codes only."""

from collections.abc import Callable
from typing import Any

import pytest
from instances import ALL_STATEMENTS, DIGEST_A, DIGEST_B, TIMESTAMP, attestation, with_value, without

from bettong.errors import BettongError, PolicyDeniedError, ValidationError
from bettong.ledger import STATEMENTS, Actor, build_attestation, required_statements, verify_attestation
from bettong.testing import frozen_contract

OPERATOR_SESSION = "session-operator-1"
VERIFIER = Actor("verifier", "agent-verifier", "session-verifier-1")
NOT_VERIFIERS = ("operator", "falsifier", "scaffolder")


def build(**changes: Any) -> dict[str, Any]:
    arguments: dict[str, Any] = {
        "subject_digest": DIGEST_A,
        "actor": VERIFIER,
        "statements": ALL_STATEMENTS,
        "ledger_ref": "seq:1",
        **changes,
    }
    return build_attestation(**arguments)


def verify(record: Any, **changes: Any) -> None:
    arguments: dict[str, Any] = {
        "subject_digest": DIGEST_A,
        "operator_session_ids": {OPERATOR_SESSION},
        **changes,
    }
    verify_attestation(record, **arguments)


def assert_code(
    code: str, kind: type[BettongError], call: Callable[..., Any], *args: Any, **kwargs: Any
) -> None:
    with pytest.raises(kind) as info:
        call(*args, **kwargs)
    assert info.value.code == code
    assert info.value.next_action


def test_built_attestation_has_the_specified_form_and_verifies(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("bettong.ledger.utc_now", lambda: TIMESTAMP)
    assert list(STATEMENTS) == ALL_STATEMENTS
    record = build()
    assert record == attestation()
    verify(record)
    verify(record, operator_session_ids=[OPERATOR_SESSION, "session-operator-2"])


@pytest.mark.parametrize("role", NOT_VERIFIERS)
def test_only_a_verifier_can_attest(role: str) -> None:
    assert_code("not_verifier", PolicyDeniedError, build, actor=Actor(role, "a", "s"))
    assert_code("not_verifier", PolicyDeniedError, verify, with_value(attestation(), ("actor", "role"), role))


@pytest.mark.parametrize(
    "sessions", [[VERIFIER.session_id], [OPERATOR_SESSION, VERIFIER.session_id]], ids=len
)
def test_operator_session_cannot_attest_its_own_work(sessions: list[str]) -> None:
    # A different agent_id does not help: separation is by session.
    assert_code("same_session", PolicyDeniedError, verify, attestation(), operator_session_ids=sessions)


def test_generator_of_operator_sessions_is_checked_in_full() -> None:
    # Regression: a generator used up by an earlier check hid the attester's own session.
    own = (name for name in [OPERATOR_SESSION, VERIFIER.session_id])
    assert_code("same_session", PolicyDeniedError, verify, attestation(), operator_session_ids=own)
    verify(attestation(), operator_session_ids=(name for name in [OPERATOR_SESSION]))


@pytest.mark.parametrize(
    "sessions",
    [[], set(), (name for name in ""), [""], [OPERATOR_SESSION, ""], [OPERATOR_SESSION, 7], OPERATOR_SESSION],
    ids=["empty list", "empty set", "empty generator", "blank", "one blank", "one not a str", "bare str"],
)
def test_unknown_operator_sessions_are_denied(sessions: Any) -> None:
    assert_code("operator_unknown", PolicyDeniedError, verify, attestation(), operator_session_ids=sessions)


def test_attestation_of_another_subject_is_refused() -> None:
    assert_code(
        "attestation_subject_mismatch", ValidationError, verify, attestation(), subject_digest=DIGEST_B
    )


@pytest.mark.parametrize("missing", ALL_STATEMENTS)
def test_every_statement_is_required(missing: str) -> None:
    record = build(statements=[name for name in ALL_STATEMENTS if name != missing])
    assert_code("attestation_incomplete", ValidationError, verify, record)


@pytest.mark.parametrize("replicate", [True, False])
def test_replication_statement_is_required_only_when_the_contract_needs_it(replicate: bool) -> None:
    promotion = {"min_coverage": "1", "max_inconclusive": 0, "require_independent_replication": replicate}
    needed = required_statements(frozen_contract(promotion=promotion))
    assert list(needed) == [name for name in ALL_STATEMENTS if replicate or name != "independent_replicated"]
    verify(build(statements=needed), statements=needed)
    verify(build(), statements=needed)  # more than needed is accepted
    for missing in needed:
        lacking = build(statements=[name for name in ALL_STATEMENTS if name != missing])
        assert_code("attestation_incomplete", ValidationError, verify, lacking, statements=needed)


@pytest.mark.parametrize(
    "changes",
    [{"statements": ["looks_good"]}, {"subject_digest": "not-a-digest"}, {"ledger_ref": ""}],
    ids=str,
)
def test_invalid_attestation_is_not_built(changes: dict[str, Any]) -> None:
    assert_code("schema_invalid", ValidationError, build, **changes)


@pytest.mark.parametrize(
    "record",
    [
        None,
        {},
        with_value(attestation(), ("schema",), "bettong.attestation/2"),
        with_value(attestation(), ("note",), "x"),
        with_value(attestation(), ("at",), "yesterday"),
        with_value(attestation(), ("statements",), [*ALL_STATEMENTS, "looks_good"]),
        with_value(attestation(), ("actor",), None),
        without(attestation(), ("actor", "role")),
        without(attestation(), ("actor", "session_id")),
        without(attestation(), ("ledger_ref",)),
    ],
    ids=[
        "not an object",
        "empty",
        "other schema",
        "unknown field",
        "bad time",
        "unknown statement",
        "no actor",
        "no role",
        "no session",
        "no ledger_ref",
    ],
)
def test_malformed_attestation_is_refused(record: Any) -> None:
    assert_code("schema_invalid", ValidationError, verify, record)
