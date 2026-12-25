"""Exceptions raised by Bettong, each with a stable code, a next action and a CLI exit code."""

import re
from collections.abc import Callable

# Refusals before a phase judged anything: they cast no doubt on an attestation.
NOT_JUDGED = frozenset(
    {"role_not_allowed", "same_session", "phase_out_of_order", "budget_exceeded", "interrupted"}
)
_CODE = re.compile(r"[a-z][a-z0-9_]*")


class BettongError(Exception):
    """Base of every error Bettong raises. ``exit_code`` is the CLI exit status for the class."""

    default_code = "internal"
    exit_code = 1

    def __init__(
        self, message: str, *, code: str | None = None, next_action: str = "", retryable: bool = False
    ) -> None:
        """Store the error details.

        Params: message explains the failure; code is a stable lower_snake_case string (the class
        default when None); next_action tells the calling agent what to do; retryable is True when
        the same call may succeed later.
        """
        super().__init__(message)
        self.code = code or self.default_code
        self.message = message
        self.next_action = next_action
        self.retryable = retryable

    def to_dict(self) -> dict[str, str | bool]:
        """Return the error as a CLI envelope entry: code, message, next_action and retryable."""
        return {
            "code": self.code,
            "message": self.message,
            "next_action": self.next_action,
            "retryable": self.retryable,
        }


class ValidationError(BettongError):
    """Data is malformed, inconsistent or fails an integrity check."""

    default_code = "validation_failed"
    exit_code = 2


class BlockedError(BettongError):
    """Work cannot proceed because of an external or concurrent condition."""

    default_code = "blocked"
    exit_code = 3


class PolicyDeniedError(BettongError):
    """The contract policy forbids the action."""

    default_code = "policy_denied"
    exit_code = 4


class PreconditionError(BettongError):
    """Something the action needs (a binary, file or data root) is missing or has drifted."""

    default_code = "precondition_failed"
    exit_code = 5


def call_adapter[T](name: str, call: Callable[[], T]) -> T:
    """Return call(), which runs lab code, or raise an error without the text of the lab's exception.

    That text can hold data. A Bettong error keeps its kind, code, next_action and retryable, unless its code
    is in NOT_JUDGED, which would make a failure of the lab look harmless. That one and anything else, SystemExit
    included, becomes BettongError (adapter_failed). The message gives name and the exception's type.
    KeyboardInterrupt passes through. No side effects.
    """
    try:
        return call()
    except KeyboardInterrupt:
        raise
    except BaseException as error:
        caught = error
    # Raised outside the handler, so the lab's exception is not chained to this one.
    message = f"the {name} raised {type(caught).__name__}"
    known = isinstance(caught, BettongError) and _CODE.fullmatch(str(caught.code))
    if isinstance(caught, BettongError) and known and caught.code not in NOT_JUDGED:
        kinds = (ValidationError, BlockedError, PolicyDeniedError, PreconditionError, BettongError)
        raise next(kind for kind in kinds if isinstance(caught, kind))(
            f"{message} ({caught.code})",
            code=caught.code,
            next_action=str(caught.next_action),
            retryable=bool(caught.retryable),
        )
    raise BettongError(message, code="adapter_failed", next_action=f"Correct the {name}, then run again.")
