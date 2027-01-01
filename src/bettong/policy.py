"""Contract policy: allowed hosts, budgets, usage counters and gate results."""

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass, fields
from typing import Any, Self

from bettong.audit import audit_failures, failure_from
from bettong.contracts import validate_contract
from bettong.errors import BettongError, PolicyDeniedError, ValidationError
from bettong.ledger import STATEMENTS
from bettong.schemas import validate_instance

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
        """Return the policy a contract declares; its external binaries are those of the independent command and of
        the second reader's.

        Raises whatever validate_contract raises, so an altered frozen contract yields no policy.
        No side effects.
        """
        validate_contract(contract)
        return cls(
            allowed_hosts=tuple(contract["policy"]["allowed_hosts"]),
            **contract["budgets"],
            publish_enabled=contract["policy"]["publish"],
            requires_verifier_attestation=contract["policy"]["requires_verifier_attestation"],
            allowed_external_binaries=(
                *contract["solver"]["independent"]["command"][:1],
                *contract["second_reader"].get("command", [])[:1],
            ),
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


def _publication_policy(
    contract: Mapping[str, Any], policy: Policy
) -> tuple[Policy | None, list[dict[str, str]]]:
    """Apply the same contract and publication policy gates across evidence formats."""
    failures: list[dict[str, str]] = []
    declared = None
    try:
        declared = Policy.from_contract(contract)
    except BettongError as error:
        failures.append(failure_from(error))
    if declared is not None and policy != declared:
        failures.append(
            _failure("contract_mismatch", "Use Policy.from_contract on the contract being promoted.")
        )
    if getattr(policy, "publish_enabled", False) is not True or (declared and not declared.publish_enabled):
        failures.append(
            _failure("publish_disabled", "Set policy.publish to true in a new contract version, or stop.")
        )
    if declared is not None and contract["mode"] == "exploratory":
        failures.append(
            _failure("exploratory_not_promotable", "Freeze the contract and run the investigation under it.")
        )
    return declared, failures


def can_promote(
    contract: Mapping[str, Any],
    audit: Mapping[str, Any],
    regression_results: Mapping[str, Any],
    attestation: Mapping[str, Any] | None,
    policy: Policy,
    *,
    evidence: Iterable[Sequence[Mapping[str, Any]]],
) -> GateResult:
    """Return the last gate before publishing: everything not proven by the arguments is a failure.

    Params: regression_results is {"golden": [{claim_id, unit_ref, expected, actual}], "controls": [{name,
    claim_id, expected, actual, passed}]}; evidence gives the packs that audit.packs lists, from which every count
    is taken. Failures are collected, not raised, malformed arguments included. Codes:
    - those of Policy.from_contract, when the contract is invalid; the audit gates are then skipped
    - contract_mismatch: policy is not the contract's
    - publish_disabled, exploratory_not_promotable
    - schema_invalid (audit or attestation) and those of audit_failures
    - golden_regression, negative_control_failed: from qualify, malformed results, or golden cases that are
      not exactly regression.expected
    - attestation_missing, not_verifier, attestation_incomplete (lacks one of STATEMENTS, second_reader_agrees
      among them). An attestation is needed even when
      requires_verifier_attestation is false, because nothing may be promoted without one.
    Contradictory units never fail a gate, with one exception: a SAT total is blocked (join_contradicted) when a
    unit it sums is contradictory. No side effects.

    One thing is raised instead: what stops the reading of the packs without judging them, such as a pack that is
    missing or damaged, or a budget that runs out, as iterating evidence raises it.

    Not checked here, because the arguments cannot show it: that the attestation is recorded in the ledger,
    comes from a separate session and matches the claim digest (promote_publication checks this), that the
    audit's frame is the real unit list, and that budgets were kept.
    """
    declared, failures = _publication_policy(contract, policy)
    valid_contract = None if declared is None else contract
    try:
        validate_instance("audit-report", audit)
    except ValidationError as error:
        failures.append(failure_from(error))
    else:  # it returns what it judged; what it raises says nothing about the evidence
        failures += [] if declared is None else audit_failures(audit, contract, evidence)
    failures += _regression_failures(regression_results, valid_contract)
    failures += _attestation_failures(attestation)
    return GateResult(passed=not failures, failures=tuple(failures))


def _regression_failures(results: object, contract: Mapping[str, Any] | None) -> list[dict[str, str]]:
    from bettong.regression import RegressionCase, qualify  # regression imports GateResult from here

    golden, golden_ok = _entries(results, "golden", ("claim_id", "unit_ref", "expected", "actual"))
    controls, controls_ok = _entries(
        results, "controls", ("name", "claim_id", "expected", "actual", "passed")
    )
    cases = [
        RegressionCase(case["claim_id"], case["unit_ref"], case["expected"], case["actual"])
        for case in golden
    ]
    failures = []
    given = sorted((case.claim_id, case.unit_ref, case.expected) for case in cases)
    if not golden_ok or (
        contract is not None
        and given
        != sorted(
            (claim_id, unit_ref, verdict)
            for claim_id, units in contract["regression"]["expected"].items()
            for unit_ref, verdict in units.items()
        )
    ):
        failures.append(
            _failure(
                "golden_regression",
                "Re-run check_golden: give one well-formed case for each unit in regression.expected.",
            )
        )
    if not controls_ok:
        failures.append(
            _failure(
                "negative_control_failed", "Re-run run_negative_controls and pass on its results as they are."
            )
        )
    return [*failures, *qualify(golden=cases, controls=controls).failures]


def _entries(results: object, name: str, required: tuple[str, ...]) -> tuple[list[dict[str, Any]], bool]:
    """Return the well-formed entries of one list of regression results, and whether all of them were."""
    found = results.get(name) if isinstance(results, dict) else None
    if not isinstance(found, list):
        return [], False
    kept = [
        entry
        for entry in found
        if isinstance(entry, dict)
        and all(isinstance(entry.get(key), bool if key == "passed" else str) for key in required)
    ]
    return kept, len(kept) == len(found)


def _attestation_failures(attestation: object) -> list[dict[str, str]]:
    if attestation is None:
        return [_failure("attestation_missing", "Have a verifier run attest_publication in its own session.")]
    failures = []
    record = attestation if isinstance(attestation, dict) else {}
    actor, stated = record.get("actor"), record.get("statements")
    if not isinstance(actor, dict) or actor.get("role") != "verifier":
        failures.append(
            _failure("not_verifier", "Have an agent in the verifier role, in its own session, attest.")
        )
    lacking = [name for name in STATEMENTS if not isinstance(stated, list) or name not in stated]
    if lacking:
        failures.append(
            _failure("attestation_incomplete", f"Have a verifier check and attest: {', '.join(lacking)}.")
        )
    if not failures:  # the schema would only repeat the two failures above under a vaguer code
        try:
            validate_instance("attestation", attestation)
        except BettongError as error:
            failures.append(failure_from(error))
    return failures


def _failure(code: str, next_action: str) -> dict[str, str]:
    return {"code": code, "next_action": next_action}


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
