"""Policy: contract mapping, host allowlist, usage budgets. Assertions use error codes only."""

from dataclasses import FrozenInstanceError, replace
from typing import Any

import pytest
from instances import contract, with_value

from bettong.contracts import contract_content_sha256
from bettong.errors import BettongError, PolicyDeniedError, ValidationError
from bettong.policy import Policy, Usage

BUDGETS = {"max_total_bytes": 10, "max_objects": 2, "max_runtime_seconds": 30, "max_solver_calls": 4}
COUNTERS = {"total_bytes": 10, "objects": 2, "runtime_seconds": 30, "solver_calls": 4}
POLICY = replace(Policy.from_contract(contract()), **BUDGETS)


def allows(entry: str, host: str) -> bool:
    return replace(POLICY, allowed_hosts=(entry,)).allows_host(host)


def test_from_contract_maps_every_field() -> None:
    document = with_value(contract(), ("budgets",), BUDGETS)
    document = with_value(document, ("policy", "allowed_hosts"), ["feed.example", "*.host.example"])
    document = with_value(document, ("policy", "publish"), False)
    document = with_value(document, ("solver", "independent", "command"), ["recheck", "--strict"])
    document = with_value(document, ("solver", "independent", "command_sha256"), "a" * 64)
    policy = Policy.from_contract(document)
    assert policy == Policy(
        allowed_hosts=("feed.example", "*.host.example"),
        max_total_bytes=10,
        max_objects=2,
        max_runtime_seconds=30,
        max_solver_calls=4,
        publish_enabled=False,
        requires_verifier_attestation=True,
        allowed_external_binaries=("recheck", "python3"),  # the re-decider, then the second reader
    )
    document["policy"]["allowed_hosts"].append("late.example")
    assert not policy.allows_host("late.example")  # later edits to the contract dict cannot widen it


def test_from_contract_swaps_neither_flag_nor_invents_a_binary() -> None:
    document = with_value(contract(), ("policy", "requires_verifier_attestation"), False)
    policy = Policy.from_contract(document)
    assert (policy.publish_enabled, policy.requires_verifier_attestation) == (True, False)
    assert policy.allowed_external_binaries == ("python3",)  # the second reader's, and no other
    unread = with_value(document, ("second_reader",), {"none_because": "none"})
    unread = with_value(unread, ("mode",), "exploratory")
    assert Policy.from_contract(unread).allowed_external_binaries == ()


def test_policy_is_immutable() -> None:
    with pytest.raises(FrozenInstanceError):
        POLICY.max_objects = 99  # type: ignore[misc]


@pytest.mark.parametrize(
    ("path", "value"),
    [
        (("policy", "allowed_hosts"), ["feed.widgets.example", "late.example"]),
        (("budgets", "max_objects"), 1),
    ],
)
def test_from_contract_refuses_an_altered_frozen_contract(path: tuple[str, ...], value: Any) -> None:
    frozen = with_value(contract(), ("mode",), "frozen")
    frozen = with_value(frozen, ("content_sha256",), contract_content_sha256(frozen))
    Policy.from_contract(frozen)
    with pytest.raises(ValidationError) as info:
        Policy.from_contract(with_value(frozen, path, value))
    assert info.value.code == "contract_drift"


@pytest.mark.parametrize(
    ("entry", "host"),
    [
        ("a.example", "a.example"),
        ("a.example", "A.Example"),
        ("A.Example", "a.example"),
        ("*.host.example", "x.host.example"),
        ("*.host.example", "x.y.host.example"),
        ("*.Host.example", "X.HOST.example"),
        ("1.a.example", "1.a.example"),  # numeric labels are fine before the last one
    ],
)
def test_allowed_hosts(entry: str, host: str) -> None:
    assert allows(entry, host)


@pytest.mark.parametrize(
    ("entry", "host"),
    [
        ("a.example", "x.a.example"),  # exact means exact
        ("a.example", "a.example.other.example"),
        ("*.host.example", "host.example"),  # strict subdomains only
        ("*.host.example", "evilhost.example"),
        ("*.host.example", "x.host.example.other.example"),
        ("*.host.example", ".host.example"),
        ("*.host.example", "x..host.example"),
        ("*.host.example", "*.host.example"),
        ("*.host.example", "x.host.example."),
        ("*.host.example", "x.host.example\n"),
        ("*.host.example", "x.host.example:443"),
        ("*.host.example", "\u212a.host.example"),  # KELVIN SIGN lower-cases to an ASCII k
        ("*.host.example", "\u0430.host.example"),
        ("*.host.example", ("a" * 60 + ".") * 5 + "host.example"),  # past the DNS length limit
        ("k.example", "\u212a.example"),
        ("a.example.", "a.example."),
        ("a.example.", "a.example"),
        ("*", "a.example"),  # a bare star is not a wildcard
        ("*", "*"),
        ("*.", "a.example"),
        ("*.", "a."),
        ("", ""),
        ("a.example", ""),
    ],
)
def test_refused_hosts(entry: str, host: str) -> None:
    assert not allows(entry, host)


@pytest.mark.parametrize(
    "literal",
    ["127.0.0.1", "127.1", "2130706433", "0x7f.1", "0x7f000001", "::1", "[::1]", "::ffff:127.0.0.1"],
)
def test_ip_literals_never_match_even_when_listed(literal: str) -> None:
    assert not allows(literal, literal)
    assert not allows("*." + literal.rpartition(".")[2], literal)


@pytest.mark.parametrize("name", COUNTERS)
def test_charge_allows_the_cap_and_refuses_one_more(name: str) -> None:
    usage = Usage()
    usage.charge(POLICY, **{name: COUNTERS[name] - 1})
    usage.charge(POLICY, **{name: 1})
    assert usage.to_dict() == Usage().to_dict() | {name: COUNTERS[name]}
    with pytest.raises(PolicyDeniedError) as info:
        usage.charge(POLICY, **{name: 1})
    assert info.value.code == "budget_exceeded"
    assert info.value.next_action
    assert getattr(usage, name) == COUNTERS[name]


@pytest.mark.parametrize("name", COUNTERS)
def test_zero_budget_means_none(name: str) -> None:
    none_allowed = replace(POLICY, **{f"max_{name}": 0})
    with pytest.raises(PolicyDeniedError) as info:
        Usage().charge(none_allowed, **{name: 1})
    assert info.value.code == "budget_exceeded"
    Usage().charge(none_allowed, **{name: 0})


@pytest.mark.parametrize(
    ("amounts", "code"),
    [
        ({"objects": 1, "total_bytes": 11}, "budget_exceeded"),
        ({"total_bytes": 11, "objects": 1}, "budget_exceeded"),
        ({"objects": 1, "total_bytes": -1}, "invalid_usage"),
        ({"objects": 1, "total_bytes": 1.0}, "invalid_usage"),
        ({"objects": 1, "solver_calls": True}, "invalid_usage"),
        ({"objects": 1, "unknown": 1}, "invalid_usage"),
    ],
)
def test_refused_charge_records_nothing(amounts: dict[str, Any], code: str) -> None:
    usage = Usage(total_bytes=3)
    with pytest.raises(BettongError) as info:
        usage.charge(POLICY, **amounts)
    assert info.value.code == code
    assert usage == Usage(total_bytes=3)


def test_usage_round_trips_through_run_state_counters() -> None:
    assert Usage(**COUNTERS).to_dict() == COUNTERS
    assert Usage.from_dict(COUNTERS) == Usage(**COUNTERS)


@pytest.mark.parametrize(
    "counters",
    [
        {},
        {name: COUNTERS[name] for name in list(COUNTERS)[1:]},
        COUNTERS | {"extra": 0},
        COUNTERS | {"objects": -1},
        COUNTERS | {"objects": "2"},
    ],
)
def test_from_dict_refuses_malformed_counters(counters: dict[str, Any]) -> None:
    with pytest.raises(ValidationError) as info:
        Usage.from_dict(counters)
    assert info.value.code == "invalid_usage"
