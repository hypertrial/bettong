"""Independent controls for review, disclosure, and transaction recovery."""

from contextlib import contextmanager
from copy import deepcopy

import pytest

from bettong.canonical import seal_record
from bettong.errors import BettongError, PolicyDeniedError
from bettong.reconcile_review import Review


def h(digit):
    return str(digit) * 64


class Journal:
    def __init__(self):
        self.state = {
            "case": h(1),
            "assignment": h(2),
            "execution": h(3),
            "handoff": h(4),
            "operator_commitment": "d" * 64,
            "verifier_commitment": "e" * 64,
            "head": None,
            "reviews": {},
            "requests": {},
        }
        self.crash = None
        self.commits = 0
        self.loads = 0

    @contextmanager
    def transaction(self):
        yield self

    def load(self):
        self.loads += 1
        return deepcopy(self.state)

    def commit(self, state):
        if self.crash == "before":
            self.crash = None
            raise KeyboardInterrupt
        self.commits += 1
        self.state = deepcopy(state)
        if self.crash == "after":
            self.crash = None
            raise KeyboardInterrupt


class Host:
    def __init__(self):
        self.journal = Journal()
        self.finding = seal_record(
            {
                "schema": "bettong.finding/1",
                "id": "finding-one",
                "scope": h(5),
                "reading": "reading-one",
                "claim": h(6),
                "premises": [h(7), h(8)],
                "answer": h(9),
                "receipt": h(0),
                "dependencies": [],
            }
        )
        self.auth = {
            "case": h(1),
            "assignment": h(2),
            "execution": h(3),
            "handoff": h(4),
            "principal": "verifier",
            "session": "review-session",
            "grant": "review-grant",
            "operator": "operator",
            "verifier": "verifier",
            "operator_commitment": "d" * 64,
            "verifier_commitment": "e" * 64,
            "operator_session": "operator-session",
            "role": "verifier",
        }
        self.deny = False
        self.bad = set()
        self.calls = []
        self.load_count = 0

    def authorize(self, operation, finding):
        self.calls.append(("authorize", operation, finding))
        if self.deny:
            raise PolicyDeniedError("denied", code="host_denied")
        return deepcopy(self.auth)

    def load_finding(self, handoff, finding):
        self.load_count += 1
        self.calls.append(("finding", handoff, finding))
        if handoff != self.auth["handoff"] or finding != self.finding["digest"]:
            raise ValueError("unrecognized finding")
        return deepcopy(self.finding)

    def verify_evidence(self, kind, digest, context):
        self.calls.append(("evidence", kind, digest, deepcopy(context)))
        return (kind, digest) not in self.bad

    def instance(self):
        return Review(
            authorize=self.authorize,
            journal=self.journal.transaction,
            load_finding=self.load_finding,
            verify_evidence=self.verify_evidence,
        )

    def request(self):
        return {
            "request_id": "review-one",
            "expected_head": None,
            "finding": self.finding["digest"],
            "scope": self.finding["scope"],
            "outcome": "accepted",
            "reason": "checked",
            "calculations": ["a" * 64],
            "challenges": ["b" * 64],
            "receipts": [self.finding["receipt"]],
            "replay": "c" * 64,
        }


def refused(call):
    with pytest.raises(BettongError):
        call()


def test_accept_requires_independent_evidence_and_preserves_handoff():
    host = Host()
    initial_handoff = host.journal.state["handoff"]
    receipt = host.instance().review(host.request())
    state = host.journal.state
    entry = state["reviews"][host.finding["digest"]]
    assert state["handoff"] == initial_handoff
    assert receipt == entry["receipt"]
    assert entry["decision"]["outcome"] == "accepted"
    assert entry["decision"]["finding"] == host.finding["digest"]
    assert entry["decision"]["scope"] == host.finding["scope"]
    assert state["head"] == receipt["digest"]
    verified = {(event[1], event[2]) for event in host.calls if event[0] == "evidence"}
    assert verified == {
        ("premise", h(7)),
        ("premise", h(8)),
        ("calculation", "a" * 64),
        ("challenge", "b" * 64),
        ("receipt", h(0)),
        ("replay", "c" * 64),
    }
    for event in host.calls:
        if event[0] == "evidence":
            context = event[3]
            assert context["finding"] == host.finding
            assert context["auth"] == host.auth
            assert context["request"] == host.request()


@pytest.mark.parametrize(
    "kind,digest",
    [
        ("premise", h(7)),
        ("premise", h(8)),
        ("calculation", "a" * 64),
        ("challenge", "b" * 64),
        ("receipt", h(0)),
        ("replay", "c" * 64),
    ],
)
def test_one_unverified_input_blocks_acceptance(kind, digest):
    host = Host()
    before = deepcopy(host.journal.state)
    host.bad.add((kind, digest))
    refused(lambda: host.instance().review(host.request()))
    assert host.journal.state == before
    assert host.journal.commits == 0


@pytest.mark.parametrize("field", ["calculations", "challenges", "receipts", "replay"])
def test_missing_required_evidence_blocks_acceptance(field):
    host = Host()
    request = host.request()
    request[field] = None if field == "replay" else []
    refused(lambda: host.instance().review(request))
    assert not host.journal.state["reviews"]
    assert host.journal.commits == 0


def test_unresolved_finding_dependency_blocks_acceptance():
    host = Host()
    host.finding = seal_record(dict(host.finding, dependencies=["d" * 64]))
    host.bad.add(("dependency", "d" * 64))
    refused(lambda: host.instance().review(host.request()))
    assert host.journal.commits == 0


@pytest.mark.parametrize(
    "field,value",
    [
        ("role", "operator"),
        ("principal", "operator"),
        ("principal", "stranger"),
        ("session", "operator-session"),
        ("grant", ""),
    ],
)
def test_wrong_role_and_shared_identity_denied_before_read(field, value):
    host = Host()
    host.auth[field] = value
    with pytest.raises(PolicyDeniedError) as error:
        host.instance().review(host.request())
    assert error.value.code == "host_denied"
    assert host.journal.loads == host.load_count == 0


def test_denial_has_precedence_over_bad_request():
    host = Host()
    host.deny = True
    with pytest.raises(PolicyDeniedError) as error:
        host.instance().review({"request_id": "bad"})
    assert error.value.code == "host_denied"
    assert host.journal.loads == host.load_count == 0


def test_scope_change_cannot_inherit_decision():
    host = Host()
    request = host.request()
    request["scope"] = "d" * 64
    refused(lambda: host.instance().review(request))
    assert host.journal.commits == 0


@pytest.mark.parametrize("field", ["case", "assignment", "execution", "handoff"])
def test_live_grant_must_match_journal(field):
    host = Host()
    host.journal.state[field] = "f" * 64
    before = deepcopy(host.journal.state)
    refused(lambda: host.instance().review(host.request()))
    assert host.journal.state == before
    assert host.journal.commits == 0


@pytest.mark.parametrize("field", ["calculations", "challenges", "receipts"])
def test_duplicate_and_reordered_evidence_rejected(field):
    host = Host()
    request = host.request()
    request[field] = ["f" * 64, "a" * 64]
    refused(lambda: host.instance().review(request))
    request[field] = ["a" * 64, "a" * 64]
    refused(lambda: host.instance().review(request))
    assert host.journal.commits == 0


@pytest.mark.parametrize("stage", ["before", "after"])
def test_commit_interruption_and_identical_retry(stage):
    host = Host()
    request = host.request()
    host.journal.crash = stage
    with pytest.raises(KeyboardInterrupt):
        host.instance().review(request)
    calls_after_crash = len(host.calls)
    commits_after_crash = host.journal.commits
    receipt = host.instance().review(request)
    assert host.instance().review(request) == receipt
    assert host.journal.commits == 1
    assert len(host.journal.state["reviews"]) == 1
    if stage == "after":
        assert host.journal.commits == commits_after_crash
        assert all(
            event[3]["phase"] == "revalidate"
            for event in host.calls[calls_after_crash:]
            if event[0] == "evidence"
        )


def test_changed_retry_and_new_id_cannot_replace_review():
    host = Host()
    request = host.request()
    result = host.instance().review(request)
    state = deepcopy(host.journal.state)
    changed = deepcopy(request)
    changed["reason"] = "changed"
    refused(lambda: host.instance().review(changed))
    changed = deepcopy(request)
    changed["request_id"] = "review-two"
    changed["expected_head"] = state["head"]
    refused(lambda: host.instance().review(changed))
    assert host.journal.state == state
    assert host.instance().review(request) == result


def test_retry_requires_live_authority_and_accepts_a_fresh_grant():
    host = Host()
    request = host.request()
    host.instance().review(request)
    before = deepcopy(host.journal.state)
    host.deny = True
    with pytest.raises(PolicyDeniedError):
        host.instance().review(request)
    host.deny = False
    host.auth["grant"] = "replacement"
    recovered = host.instance().review(request)
    assert recovered == before["reviews"][host.finding["digest"]]["receipt"]
    assert host.journal.state == before


def test_lookup_reauthorizes_and_checks_saved_subject_without_search():
    host = Host()
    receipt = host.instance().review(host.request())
    calls = len(host.calls)
    result = host.instance().lookup(host.finding["digest"])
    assert result["receipt"] == receipt
    assert all(call[3]["phase"] == "revalidate" for call in host.calls[calls:] if call[0] == "evidence")
    host.deny = True
    with pytest.raises(PolicyDeniedError):
        host.instance().lookup(host.finding["digest"])


def test_stale_or_tampered_checkpoint_never_discloses_review():
    host = Host()
    host.instance().review(host.request())
    host.journal.state["reviews"][host.finding["digest"]]["decision"]["scope"] = "e" * 64
    refused(lambda: host.instance().lookup(host.finding["digest"]))


def test_withheld_decision_does_not_claim_acceptance():
    host = Host()
    request = host.request()
    request.update(
        outcome="withheld",
        reason="unresolved-evidence",
        calculations=[],
        challenges=[],
        receipts=[],
        replay=None,
    )
    receipt = host.instance().review(request)
    assert receipt["finding"] == host.finding["digest"]
    assert host.journal.state["reviews"][host.finding["digest"]]["decision"]["outcome"] == "withheld"
    assert host.journal.state["handoff"] == h(4)


def test_revocation_under_lock_prevents_evidence_read_or_commit():
    host = Host()
    count = 0
    authorize = host.authorize

    def revoke(operation, finding):
        nonlocal count
        count += 1
        if count >= 2:
            raise PolicyDeniedError("revoked", code="host_denied")
        return authorize(operation, finding)

    host.authorize = revoke
    with pytest.raises(PolicyDeniedError):
        host.instance().review(host.request())
    assert host.journal.commits == 0
    assert not any(event[0] == "evidence" for event in host.calls)


def test_resealed_finding_with_changed_body_does_not_match_handoff():
    host = Host()
    original = host.request()
    host.finding = seal_record(dict(host.finding, scope="d" * 64))
    refused(lambda: host.instance().review(original))
    assert host.journal.commits == 0


def test_stale_expected_head_does_not_append_review():
    host = Host()
    request = host.request()
    request["expected_head"] = "f" * 64
    before = deepcopy(host.journal.state)
    refused(lambda: host.instance().review(request))
    assert host.journal.state == before


def test_original_finding_receipt_cannot_be_replaced_by_other_valid_receipt():
    host = Host()
    request = host.request()
    request["receipts"] = ["f" * 64]
    refused(lambda: host.instance().review(request))
    assert host.journal.commits == 0


def test_lookup_with_fresh_authorized_grant_keeps_saved_decision():
    host = Host()
    host.instance().review(host.request())
    host.auth["grant"] = "replacement"
    assert host.instance().lookup(host.finding["digest"])["decision"]["outcome"] == "accepted"


def test_lookup_of_unauthorized_or_unknown_finding_does_not_search():
    host = Host()
    host.instance().review(host.request())
    evidence_calls = sum(call[0] == "evidence" for call in host.calls)
    refused(lambda: host.instance().lookup("f" * 64))
    assert sum(call[0] == "evidence" for call in host.calls) == evidence_calls


def test_revocation_after_commit_blocks_disclosure_then_retry_recovers():
    host = Host()
    request = host.request()
    commit = host.journal.commit

    def revoke_after_commit(state):
        commit(state)
        host.deny = True

    host.journal.commit = revoke_after_commit
    with pytest.raises(PolicyDeniedError):
        host.instance().review(request)
    assert host.journal.commits == 1
    assert host.finding["digest"] in host.journal.state["reviews"]
    calls_after_commit = len(host.calls)
    host.deny = False
    recovered = host.instance().review(request)
    assert recovered == host.journal.state["reviews"][host.finding["digest"]]["receipt"]
    assert host.journal.commits == 1
    assert all(
        event[3]["phase"] == "revalidate"
        for event in host.calls[calls_after_commit:]
        if event[0] == "evidence"
    )


@pytest.mark.parametrize("bad", ["Has Uppercase", "with space", "_starts-underscore", "a/../../b"])
def test_request_id_must_be_a_canonical_id(bad):
    host = Host()
    request = host.request()
    request["request_id"] = bad
    refused(lambda: host.instance().review(request))
    assert host.journal.commits == 0


def test_resolved_external_assumption_requires_host_verification():
    host = Host()
    host.finding = seal_record(dict(host.finding, dependencies=["d" * 64]))
    receipt = host.instance().review(host.request())
    assert receipt["finding"] == host.finding["digest"]
    assert any(event[:3] == ("evidence", "dependency", "d" * 64) for event in host.calls)


def test_authorization_cannot_mutate_request_to_another_finding():
    host = Host()
    request = host.request()
    original = deepcopy(host.finding)
    other = seal_record(dict(host.finding, id="finding-two", scope="d" * 64))
    seen = []
    authorize = host.authorize

    def mutate(operation, subject):
        if not seen:
            request["finding"] = other["digest"]
            request["scope"] = other["scope"]
        seen.append((operation, subject))
        return authorize(operation, subject)

    def reader(handoff, identity):
        host.load_count += 1
        return deepcopy({original["digest"]: original, other["digest"]: other}[identity])

    host.authorize = mutate
    host.load_finding = reader
    refused(lambda: host.instance().review(request))
    assert host.load_count == 0
    assert host.journal.commits == 0


def test_verifier_lookup_cannot_reuse_operator_session():
    host = Host()
    host.instance().review(host.request())
    before = host.journal.loads
    host.auth["session"] = host.auth["operator_session"]
    with pytest.raises(PolicyDeniedError):
        host.instance().lookup(host.finding["digest"])
    assert host.journal.loads == before


def test_resealed_altered_review_cannot_bypass_head_or_retry_binding():
    host = Host()
    host.instance().review(host.request())
    entry = host.journal.state["reviews"][host.finding["digest"]]
    entry["decision"] = seal_record(dict(entry["decision"], outcome="withheld", reason="changed"))
    entry["receipt"] = seal_record(dict(entry["receipt"], decision=entry["decision"]["digest"]))
    refused(lambda: host.instance().lookup(host.finding["digest"]))


def test_two_findings_keep_separate_review_history():
    host = Host()
    first = deepcopy(host.finding)
    second = seal_record(dict(first, id="finding-two", scope="d" * 64))
    findings = {first["digest"]: first, second["digest"]: second}

    def reader(handoff, identity):
        assert handoff == host.auth["handoff"]
        return deepcopy(findings[identity])

    host.load_finding = reader
    first_receipt = host.instance().review(host.request())
    host.finding = second
    request = host.request()
    request["request_id"] = "review-two"
    request["expected_head"] = first_receipt["digest"]
    second_receipt = host.instance().review(request)
    assert second_receipt["prior"] == first_receipt["digest"]
    assert host.instance().lookup(first["digest"])["receipt"] == first_receipt
    assert host.instance().lookup(second["digest"])["receipt"] == second_receipt
    assert host.journal.state["head"] == second_receipt["digest"]
    assert host.journal.state["handoff"] == h(4)


@pytest.mark.parametrize(
    "kind,digest",
    [("calculation", "a" * 64), ("challenge", "b" * 64), ("receipt", h(0)), ("replay", "c" * 64)],
)
def test_withheld_decision_authenticates_any_supplied_evidence(kind, digest):
    host = Host()
    request = host.request()
    request["outcome"] = "withheld"
    request["reason"] = "unresolved-evidence"
    host.bad.add((kind, digest))
    refused(lambda: host.instance().review(request))
    assert host.journal.commits == 0


def test_evidence_callback_must_explicitly_accept():
    host = Host()
    host.verify_evidence = lambda kind, digest, context: 1
    refused(lambda: host.instance().review(host.request()))
    assert host.journal.commits == 0


@pytest.mark.parametrize("action", ["retry", "lookup"])
def test_changed_replay_pin_refuses_retry_and_lookup_without_new_commit(action):
    host = Host()
    request = host.request()
    host.instance().review(request)
    state = deepcopy(host.journal.state)
    host.bad.add(("replay", "c" * 64))
    if action == "retry":
        refused(lambda: host.instance().review(request))
    else:
        refused(lambda: host.instance().lookup(host.finding["digest"]))
    assert host.journal.state == state
    assert host.journal.commits == 1


@pytest.mark.parametrize("field", ["operator_commitment", "verifier_commitment"])
def test_changed_reconstruction_commitment_blocks_review_and_lookup(field):
    host = Host()
    request = host.request()
    host.instance().review(request)
    before = deepcopy(host.journal.state)
    host.auth[field] = "f" * 64
    refused(lambda: host.instance().review(request))
    refused(lambda: host.instance().lookup(host.finding["digest"]))
    assert host.journal.state == before


@pytest.mark.parametrize(
    "field", ["operator_commitment", "verifier_commitment", "operator", "operator_session"]
)
def test_resealed_review_receipt_cannot_change_reconstruction_bindings(field):
    host = Host()
    host.instance().review(host.request())
    entry = host.journal.state["reviews"][host.finding["digest"]]
    entry["receipt"] = seal_record(dict(entry["receipt"], **{field: "f" * 64}))
    refused(lambda: host.instance().lookup(host.finding["digest"]))


@pytest.mark.parametrize("bad", ["Has Uppercase", "with space", "_starts-underscore", "a/../../b"])
def test_reason_must_be_a_canonical_id(bad):
    host = Host()
    request = host.request()
    request["reason"] = bad
    refused(lambda: host.instance().review(request))
    assert host.journal.commits == 0


def test_operator_lookup_cannot_reuse_saved_verifier_session():
    host = Host()
    receipt = host.instance().review(host.request())
    host.auth.update(role="operator", principal="operator", session=receipt["session"])
    with pytest.raises(PolicyDeniedError):
        host.instance().lookup(host.finding["digest"])


@pytest.mark.parametrize("operation", ["new-review", "retry", "lookup"])
def test_revocation_during_journal_exit_prevents_disclosure(operation):
    host = Host()
    request = host.request()
    if operation != "new-review":
        host.instance().review(request)
    before = deepcopy(host.journal.state)
    transaction = host.journal.transaction

    @contextmanager
    def revoke_on_exit():
        with transaction() as tx:
            yield tx
        host.deny = True

    host.journal.transaction = revoke_on_exit
    with pytest.raises(PolicyDeniedError):
        if operation == "lookup":
            host.instance().lookup(host.finding["digest"])
        else:
            host.instance().review(request)
    if operation == "new-review":
        assert host.journal.state["head"] is not None
        assert len(host.journal.state["reviews"]) == 1
    else:
        assert host.journal.state == before


def test_identical_reconstruction_commitments_are_denied_before_journal_read():
    host = Host()
    shared = host.auth["operator_commitment"]
    host.auth["verifier_commitment"] = shared
    host.journal.state["verifier_commitment"] = shared
    with pytest.raises(PolicyDeniedError):
        host.instance().review(host.request())
    assert host.journal.loads == 0
    assert host.journal.commits == 0
