"""Contract policy: allowed hosts, budgets, usage counters and gate results (SPEC 9)."""

import re
from collections.abc import Mapping
from dataclasses import asdict, dataclass, fields
from typing import Any, Self

from bettong.contracts import validate_contract
from bettong.errors import PolicyDeniedError, ValidationError

_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
# A last label that is a decimal or hex number makes the whole host an IPv4 literal to many resolvers.
_HOST = re.compile(rf"(?:{_LABEL}\.)*(?!(?:[0-9]+|0x[0-9a-f]*)\Z){_LABEL}")
_MAX_HOST_CHARS = 253


@dataclass(frozen=True)
class Policy:
    """What an investigation may contact, spend, run and publish. A budget of 0 means none allowed."""

    allowed_hosts: tuple[str, ...]
    max_total_bytes: int
    max_objects: int
    max_runtime_seconds: int
    max_solver_calls: int
    publish_enabled: bool
    requires_verifier_attestation: bool
    allowed_external_binaries: tuple[str, ...]

    @classmethod
    def from_contract(cls, contract: Mapping[str, Any]) -> Self:
        """Return the policy a contract declares; its only external binary is the independent command's.

        Raises whatever validate_contract raises, so an altered frozen contract yields no policy.
        No side effects.
        """
        validate_contract(contract)
        return cls(
            allowed_hosts=tuple(contract["policy"]["allowed_hosts"]),
            **contract["budgets"],
            publish_enabled=contract["policy"]["publish"],
            requires_verifier_attestation=contract["policy"]["requires_verifier_attestation"],
            allowed_external_binaries=tuple(contract["solver"]["independent"]["command"][:1]),
        )

    def allows_host(self, host: str) -> bool:
        """Return whether host equals an allowed host, or is a strict subdomain of a "*.suffix" entry.

        Case is ignored. IP literals, empty labels, trailing dots and non-ASCII names never match,
        whatever the entries say. No side effects.
        """
        if not host.isascii() or len(host) > _MAX_HOST_CHARS:
            return False
        host = host.lower()
        if not _HOST.fullmatch(host):
            return False
        entries = [entry.lower() for entry in self.allowed_hosts]
        return any(host == entry or (entry[:2] == "*." and host.endswith(entry[1:])) for entry in entries)


@dataclass
class Usage:
    """Running totals spent against a policy's budgets. Not thread-safe: use one per thread, or a lock."""

    total_bytes: int = 0
    objects: int = 0
    runtime_seconds: int = 0
    solver_calls: int = 0

    def charge(self, policy: Policy, **amounts: int) -> None:
        """Add amounts, named after the fields of this class, to the totals.

        Raises PolicyDeniedError (budget_exceeded) when any total would pass its cap, and
        ValidationError (invalid_usage) for unknown names or anything but non-negative integers. In both
        cases nothing is recorded. Side effect: updates this object.
        """
        _check_counters(amounts)
        for name, amount in amounts.items():
            total, cap = getattr(self, name) + amount, getattr(policy, f"max_{name}")
            if total > cap:
                raise PolicyDeniedError(
                    f"{name} would reach {total}, above the budget of {cap}",
                    code="budget_exceeded",
                    next_action=f"Stop, or raise budgets.max_{name} in a new contract version.",
                )
        for name, amount in amounts.items():
            setattr(self, name, getattr(self, name) + amount)

    def to_dict(self) -> dict[str, int]:
        """Return the totals as run-state counters."""
        return asdict(self)

    @classmethod
    def from_dict(cls, counters: Mapping[str, int]) -> Self:
        """Return the usage held in run-state counters.

        Raises ValidationError (invalid_usage) unless every counter, and no other key, is present as a
        non-negative integer: a missing one would silently reset a budget. No side effects.
        """
        _check_counters(counters)
        if len(counters) != len(_COUNTERS):
            raise _invalid_usage()
        return cls(**counters)


@dataclass(frozen=True)
class GateResult:
    """Outcome of a gate. Each failure is a dict with "code" and "next_action"."""

    passed: bool
    failures: tuple[dict[str, str], ...]


_COUNTERS = tuple(field.name for field in fields(Usage))


def _check_counters(counters: Mapping[str, int]) -> None:
    if any(name not in _COUNTERS or type(value) is not int or value < 0 for name, value in counters.items()):
        raise _invalid_usage()


def _invalid_usage() -> ValidationError:
    return ValidationError(
        "usage counters are malformed",
        code="invalid_usage",
        next_action=f"Supply non-negative integers for {', '.join(_COUNTERS)}.",
    )
