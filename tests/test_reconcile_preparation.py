"""Synthetic host authorization and durable preparation recovery."""

from contextlib import contextmanager
from copy import deepcopy

import pytest

from bettong.canonical import digest_of
from bettong.errors import BettongError, PolicyDeniedError
from bettong.reconcile_preparation import Preparation


class Journal:
    def __init__(self):
        self.state = {
            "assignment": "assignment",
            "independence_lost": False,
            "roles": {},
            "receipts": {},
            "head": None,
        }
        self.crash = None

    @contextmanager
    def transaction(self):
        yield self

    def load(self):
        return deepcopy(self.state)

    def commit(self, state):
        if self.crash == "before":
            self.crash = None
            raise KeyboardInterrupt
        self.state = deepcopy(state)
        if self.crash == "after":
            self.crash = None
            raise KeyboardInterrupt


class Host:
    def __init__(self):
        self.journal = Journal()
        self.views = {
            r: {
                "assignment": "assignment",
                "role": r,
                "principal": r,
                "session": r + "-session",
                "common": {"edition": "one"},
            }
            for r in ("operator", "verifier")
        }
        self.grants = {
            r: {
                "case": "case",
                "source": "source",
                "edition": "one",
                "principal": r,
                "session": r + "-session",
                "assignment": "assignment",
                "grant": r + "-grant",
                "view": digest_of(self.views[r]),
                "members": ["one"],
            }
            for r in self.views
        }
        self.grants["supervisor"] = {
            "case": "case",
            "principal": "supervisor",
            "session": "supervisor-session",
            "assignment": "assignment",
        }
        self.denied = False
        self.reads = []
        self.compares = []

    def authorize(self, operation, role, member):
        if self.denied:
            raise PolicyDeniedError("denied", code="host_denied")
        return deepcopy(self.grants[role])

    def read(self, member):
        self.reads.append(member)
        return b"synthetic"

    def compare(self, operator, verifier):
        self.compares.append((operator, verifier))
        return {"assignment": "assignment", "operator": digest_of(operator), "verifier": digest_of(verifier)}

    def instance(self):
        return Preparation(
            validate_reconstruction=lambda _: True,
            authorize=self.authorize,
            journal=self.journal.transaction,
            view=lambda r: deepcopy(self.views[r]),
            read_member=self.read,
            compare=self.compare,
            freeze=lambda execution, comparison: {"execution": digest_of(execution)},
        )

    def request(self, role):
        auth = self.grants[role]
        payload = {k: auth[k] for k in ("assignment", "principal", "session", "grant", "view")}
        payload["role"] = role
        return {
            "schema": "bettong.transition-request/1",
            "case": "case",
            "operation": "commit",
            "subject": "assignment",
            "request_id": role + "-request",
            "expected_head": None,
            "payload": payload,
        }


def refused(code, callback):
    with pytest.raises(BettongError) as error:
        callback()
    assert error.value.code == code


def test_two_distinct_commitments_before_comparison():
    host = Host()
    prep = host.instance()
    assert prep.assignment_view("operator")["common"] == prep.assignment_view("verifier")["common"]
    refused("host_denied", prep.comparison)
    prep.commit("operator", host.request("operator"))
    refused("host_denied", prep.comparison)
    assert host.compares == []
    prep.commit("verifier", host.request("verifier"))
    assert prep.comparison()["assignment"] == "assignment"
    assert len(host.compares) == 1


@pytest.mark.parametrize("field", ["principal", "session"])
def test_separate_principals_and_sessions_required(field):
    host = Host()
    prep = host.instance()
    prep.assignment_view("operator")
    host.grants["verifier"][field] = host.grants["operator"][field]
    refused("host_denied", lambda: prep.assignment_view("verifier"))


def test_member_authorization_and_revocation_precede_disclosure():
    host = Host()
    prep = host.instance()
    assert prep.member("operator", "one") == b"synthetic"
    refused("host_denied", lambda: prep.member("operator", "hidden"))
    host.denied = True
    refused("host_denied", lambda: prep.member("operator", "one"))
    assert host.reads == ["one"]


def test_lost_assignment_pin_and_divergent_views_fail_closed():
    host = Host()
    prep = host.instance()
    host.journal.state["assignment"] = "changed"
    refused("binding_mismatch", lambda: prep.assignment_view("operator"))
    host.journal.state["assignment"] = "assignment"
    host.views["verifier"]["common"]["edition"] = "other"
    refused("binding_mismatch", lambda: prep.assignment_view("operator"))


@pytest.mark.parametrize("crash", ["before", "after"])
def test_interruption_and_recovery_of_commit(crash):
    host = Host()
    request = host.request("operator")
    host.journal.crash = crash
    with pytest.raises(KeyboardInterrupt):
        host.instance().commit("operator", request)
    receipt = host.instance().commit("operator", request)
    assert host.instance().commit("operator", request) == receipt
    assert len(host.journal.state["receipts"]) == 1
    refused("host_denied", host.instance().comparison)
    changed = deepcopy(request)
    changed["payload"]["extra"] = "changed"
    refused("commitment_conflict", lambda: host.instance().commit("operator", changed))
    host.denied = True
    refused("host_denied", lambda: host.instance().commit("operator", request))


def test_revocation_under_lock_prevents_member_read():
    host = Host()
    count = 0

    def authorize(operation, role, member):
        nonlocal count
        count += 1
        if count == 2:
            raise PolicyDeniedError("denied", code="host_denied")
        return deepcopy(host.grants[role])

    prep = Preparation(
        validate_reconstruction=lambda _: True,
        authorize=authorize,
        journal=host.journal.transaction,
        view=lambda r: deepcopy(host.views[r]),
        read_member=host.read,
        compare=host.compare,
        freeze=lambda execution, comparison: {"execution": digest_of(execution)},
    )
    refused("host_denied", lambda: prep.member("operator", "one"))
    assert host.reads == []
    assert not host.journal.state.get("exposures")


def test_execution_cannot_freeze_before_comparison():
    host = Host()
    prep = host.instance()
    refused("binding_mismatch", lambda: prep.execution({"assignment": "assignment", "comparison": "none"}))


@pytest.mark.parametrize("crash", ["before", "after"])
def test_verifier_commit_recovers_without_replacing_operator(crash):
    host = Host()
    prep = host.instance()
    first = prep.commit("operator", host.request("operator"))
    request = host.request("verifier")
    host.journal.crash = crash
    with pytest.raises(KeyboardInterrupt):
        prep.commit("verifier", request)
    second = host.instance().commit("verifier", request)
    assert host.instance().commit("verifier", request) == second
    assert host.instance().commit("operator", host.request("operator") | {"expected_head": None}) == first
    assert len(host.journal.state["receipts"]) == 2
    assert prep.comparison()["verifier"] == second["commitment"]


def test_request_cannot_substitute_case_or_assignment():
    host = Host()
    prep = host.instance()
    for key in ("case", "subject"):
        request = host.request("operator")
        request[key] = "other"
        refused("binding_mismatch", lambda request=request: prep.commit("operator", request))
    assert host.journal.state["receipts"] == {}


def test_host_rejects_reconstruction_that_fails_validation():
    host = Host()
    prep = Preparation(
        authorize=host.authorize,
        journal=host.journal.transaction,
        view=lambda r: deepcopy(host.views[r]),
        read_member=host.read,
        compare=host.compare,
        freeze=lambda execution, comparison: {"execution": digest_of(execution)},
        validate_reconstruction=lambda _: False,
    )
    refused("record_invalid", lambda: prep.commit("operator", host.request("operator")))
    assert host.journal.state["receipts"] == {}


def test_exposure_is_durable_before_read_and_chained():
    host = Host()
    observed = []

    def read(member):
        events = host.journal.state["exposures"]
        observed.append(deepcopy(events[-1]))
        return b"synthetic"

    prep = Preparation(
        authorize=host.authorize,
        journal=host.journal.transaction,
        view=lambda r: deepcopy(host.views[r]),
        read_member=read,
        compare=host.compare,
        freeze=lambda execution, comparison: {"execution": digest_of(execution)},
        validate_reconstruction=lambda _: True,
    )
    prep.member("operator", "one")
    prep.member("operator", "one")
    assert observed[0]["prior"] is None
    assert observed[1]["prior"] == digest_of(observed[0])
    assert observed[0]["source"] == "source" and observed[0]["edition"] == "one"


def test_saved_comparison_retry_neither_recomputes_nor_writes():
    host = Host()
    prep = host.instance()
    prep.commit("operator", host.request("operator"))
    prep.commit("verifier", host.request("verifier"))
    result = prep.comparison()
    host.journal.crash = "before"
    assert prep.comparison() == result
    assert len(host.compares) == 1
    host.denied = True
    refused("host_denied", prep.comparison)


def test_saved_commit_retry_does_not_require_validator():
    host = Host()
    request = host.request("operator")
    receipt = host.instance().commit("operator", request)
    prep = Preparation(
        authorize=host.authorize,
        journal=host.journal.transaction,
        view=lambda r: deepcopy(host.views[r]),
        read_member=host.read,
        compare=host.compare,
        freeze=lambda execution, comparison: {"execution": digest_of(execution)},
        validate_reconstruction=lambda _: (_ for _ in ()).throw(RuntimeError()),
    )
    assert prep.commit("operator", request) == receipt
    changed = deepcopy(request)
    changed["payload"]["extra"] = "different"
    refused("commitment_conflict", lambda: prep.commit("operator", changed))


def test_oversized_request_fails_before_commit():
    host = Host()
    request = host.request("operator")
    request["payload"]["large"] = "x" * (9 * 1024 * 1024)
    refused("profile_limit", lambda: host.instance().commit("operator", request))
    assert not host.journal.state["receipts"]


def test_new_exposure_links_inherited_history():
    host = Host()
    inherited = {"principal": "operator", "source": "source", "member": "old", "prior": None}
    host.journal.state["exposures"] = [inherited]
    host.instance().member("operator", "one")
    state = host.journal.state
    assert state["exposures"][-1]["prior"] == digest_of(inherited)
    assert state["exposure_head"] == digest_of(state["exposures"][-1])


def test_prior_commit_cannot_cross_a_grant_change():
    host = Host()
    request = host.request("operator")
    host.instance().commit("operator", request)
    frozen = deepcopy(host.journal.state)
    host.grants["operator"]["grant"] = "different"
    refused("binding_mismatch", lambda: host.instance().commit("operator", request))
    assert host.journal.state == frozen
