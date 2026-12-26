"""call_adapter: what lab code raises is recorded without its text, and cannot pass for a harmless refusal."""

import traceback

import pytest
from lab import raising

from bettong.errors import (
    NOT_JUDGED,
    BettongError,
    BlockedError,
    PolicyDeniedError,
    PreconditionError,
    ValidationError,
    call_adapter,
)

SECRET = "hunter2 is the token"


class Odd(BaseException):
    pass


class LabError(ValidationError):
    pass


def raised(error: BaseException) -> BettongError:
    """What call_adapter makes of error, checked for its text and for the exception itself."""
    with pytest.raises(BettongError) as caught:
        call_adapter("reader", raising(error))
    assert SECRET not in "".join(traceback.format_exception(caught.value))
    assert caught.value.__context__ is None
    assert "reader" in caught.value.message and type(error).__name__ in caught.value.message
    return caught.value


def test_a_result_passes_through() -> None:
    result = object()
    assert call_adapter("reader", lambda: result) is result


def test_not_judged_codes() -> None:
    expected = {"role_not_allowed", "same_session", "phase_out_of_order", "budget_exceeded", "interrupted"}
    assert expected == NOT_JUDGED


@pytest.mark.parametrize(
    "error",
    [
        *(kind(SECRET) for kind in (RuntimeError, SystemExit, GeneratorExit, Odd)),
        *(BlockedError(SECRET, code=code, next_action=SECRET) for code in sorted(NOT_JUDGED)),
        BlockedError(SECRET, code="Not a code", next_action=SECRET),
    ],
    ids=lambda error: error.code if isinstance(error, BettongError) else type(error).__name__,
)
def test_anything_else_is_adapter_failed(error: BaseException) -> None:
    found = raised(error)
    assert (type(found), found.code, found.retryable) == (BettongError, "adapter_failed", False)


@pytest.mark.parametrize(
    ("error", "kind"),
    [
        *((kind, kind) for kind in (BlockedError, PolicyDeniedError, PreconditionError, BettongError)),
        (LabError, ValidationError),
    ],
)
def test_a_bettong_error_keeps_its_fields(error: type[BettongError], kind: type[BettongError]) -> None:
    found = raised(error(SECRET, code="feed_changed", next_action="Update the reader.", retryable=True))
    assert (type(found), found.code) == (kind, "feed_changed")
    assert (found.next_action, found.retryable) == ("Update the reader.", True)


def test_lab_advice_is_private_even_without_a_python_source_location() -> None:
    found = raised(BlockedError(SECRET, code="feed_changed", next_action=SECRET, retryable=True))
    assert found.next_action == SECRET
    for line in (found.adapter_line, None):
        found.adapter_line = line
        assert SECRET not in str(found.to_dict())
        assert found.to_dict()["code"] == "feed_changed"
        assert found.to_dict()["retryable"] is True


def test_a_keyboard_interrupt_passes_through() -> None:
    interrupt = KeyboardInterrupt()
    with pytest.raises(KeyboardInterrupt) as caught:
        call_adapter("reader", raising(interrupt))
    assert caught.value is interrupt
