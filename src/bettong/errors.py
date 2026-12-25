"""Exceptions raised by Bettong, each with a stable code, a next action and a CLI exit code."""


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
