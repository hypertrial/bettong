"""Review findings through host-authenticated grants, evidence and a journal.

The host authenticates live authority and predecessor pins. The finding reader
checks manifest membership and report index. The evidence verifier checks the
original sources and semantic facts in the supplied context. The transaction
atomically commits the decision, retry receipt and head. These services are not
supplied by the person requesting review.
"""

import re
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from copy import deepcopy
from typing import Any

from bettong.canonical import canonical_json_bytes, digest_of, seal_record, verify_seal
from bettong.errors import PolicyDeniedError, ValidationError
from bettong.reconcile_preparation import Transaction, _limit


def _error(code: str) -> ValidationError:
    return ValidationError("Finding review refused.", code=code)


def _denied() -> PolicyDeniedError:
    return PolicyDeniedError("Host authorization denied.", code="host_denied")


def _digest(value: object) -> bool:
    return type(value) is str and re.fullmatch(r"[0-9a-f]{64}", value) is not None


def _id(value: object) -> bool:
    return type(value) is str and re.fullmatch(r"[a-z][a-z0-9_-]{0,63}", value) is not None


def _set(value: object) -> bool:
    return (
        type(value) is list
        and len(value) <= 65536
        and all(_digest(v) for v in value)
        and value == sorted(set(value))
    )


class Review:
    """Append independent decisions while preserving the handed-off checkpoint.

    The verifier callback authenticates originals, calculations, strongest-reading
    challenge, proof coverage and replay against the complete finding context.
    It is a trusted host service. The host records and charges failed attempts.
    """

    def __init__(
        self,
        *,
        authorize: Callable[[str, str], dict[str, Any]],
        journal: Callable[[], AbstractContextManager[Transaction]],
        load_finding: Callable[[str, str], dict[str, Any]],
        verify_evidence: Callable[[str, str, dict[str, Any]], bool],
    ) -> None:
        self._authorize = authorize
        self._journal = journal
        self._load_finding = load_finding
        self._verify_evidence = verify_evidence

    @contextmanager
    def _transaction(self) -> Iterator[Transaction]:
        try:
            with self._journal() as tx:
                yield tx
        except ValidationError as error:
            if error.code in {
                "record_invalid",
                "binding_mismatch",
                "commitment_conflict",
                "review_stale",
                "reader_unqualified",
                "profile_limit",
            }:
                raise _error(error.code) from None
            raise _denied() from None
        except Exception:
            raise _denied() from None

    def _auth(self, operation: str, subject: str) -> dict[str, Any]:
        try:
            auth = self._authorize(operation, subject)
            fields = (
                "case",
                "assignment",
                "execution",
                "handoff",
                "principal",
                "session",
                "grant",
                "operator",
                "verifier",
                "operator_session",
                "operator_commitment",
                "verifier_commitment",
                "role",
            )
            if type(auth) is not dict or any(type(auth.get(k)) is not str or not auth[k] for k in fields):
                raise _denied()
            if not all(_digest(auth[k]) for k in ("operator_commitment", "verifier_commitment")):
                raise _denied()
            if auth["operator_commitment"] == auth["verifier_commitment"]:
                raise _denied()
            if auth["operator"] == auth["verifier"]:
                raise _denied()
            if operation == "review" and (
                auth["role"] != "verifier"
                or auth["principal"] != auth["verifier"]
                or auth["session"] == auth["operator_session"]
            ):
                raise _denied()
            if operation == "lookup" and (
                (auth["role"] == "verifier" and auth["principal"] != auth["verifier"])
                or (auth["role"] == "verifier" and auth["session"] == auth["operator_session"])
                or (auth["role"] == "operator" and auth["principal"] != auth["operator"])
                or auth["role"] not in {"operator", "verifier"}
            ):
                raise _denied()
            return deepcopy(auth)
        except Exception:
            raise _denied() from None

    def _again(self, operation: str, subject: str, auth: dict[str, Any]) -> None:
        if canonical_json_bytes(self._auth(operation, subject)) != canonical_json_bytes(auth):
            raise _denied()

    @staticmethod
    def _state(tx: Transaction, auth: dict[str, Any]) -> dict[str, Any]:
        state = tx.load()
        if (
            type(state) is not dict
            or any(
                state.get(k) != auth[k]
                for k in (
                    "case",
                    "assignment",
                    "execution",
                    "handoff",
                    "operator_commitment",
                    "verifier_commitment",
                )
            )
            or type(state.get("reviews")) is not dict
            or type(state.get("requests")) is not dict
            or "head" not in state
            or (state["head"] is not None and not _digest(state["head"]))
        ):
            raise _error("binding_mismatch")
        Review._chain(state, auth)
        return deepcopy(state)

    @staticmethod
    def _chain(state: dict[str, Any], auth: dict[str, Any]) -> None:
        """Validate every receipt, retry binding and link to the authenticated head."""
        decisions = state["reviews"]
        requests = state["requests"]
        if len(decisions) > 65536 or len(requests) != len(decisions):
            raise _error("review_stale")
        by_head: dict[str, dict[str, Any]] = {}
        for subject, item in decisions.items():
            if not _digest(subject) or type(item) is not dict or set(item) != {"decision", "receipt"}:
                raise _error("review_stale")
            decision, receipt = item["decision"], item["receipt"]
            if (
                type(decision) is not dict
                or type(receipt) is not dict
                or set(decision)
                != {
                    "schema",
                    "finding",
                    "scope",
                    "outcome",
                    "reason",
                    "calculations",
                    "challenges",
                    "receipts",
                    "digest",
                }
                or set(receipt)
                != {
                    "schema",
                    "execution",
                    "handoff",
                    "operator",
                    "operator_session",
                    "operator_commitment",
                    "verifier_commitment",
                    "reviewer",
                    "session",
                    "grant",
                    "finding",
                    "decision",
                    "replay",
                    "request",
                    "prior",
                    "digest",
                }
                or decision.get("schema") != "bettong.finding-decision/1"
                or receipt.get("schema") != "bettong.review-receipt/1"
                or not verify_seal(decision)
                or not verify_seal(receipt)
                or decision.get("finding") != subject
                or receipt.get("finding") != subject
                or receipt.get("decision") != decision.get("digest")
                or receipt.get("execution") != auth["execution"]
                or receipt.get("handoff") != auth["handoff"]
                or any(
                    receipt.get(k) != auth[k]
                    for k in ("operator", "operator_session", "operator_commitment", "verifier_commitment")
                )
                or receipt.get("reviewer") != auth["verifier"]
                or not _digest(receipt.get("request"))
                or not _digest(receipt.get("digest"))
                or not (receipt.get("prior") is None or _digest(receipt["prior"]))
                or receipt["digest"] in by_head
            ):
                raise _error("review_stale")
            by_head[receipt["digest"]] = receipt
        seen_requests: set[str] = set()
        for key, entry in requests.items():
            if (
                not _digest(key)
                or type(entry) is not dict
                or set(entry) != {"request", "receipt", "proposal"}
                or not _digest(entry.get("request"))
                or type(entry.get("receipt")) is not dict
            ):
                raise _error("review_stale")
            receipt = entry["receipt"]
            try:
                proposal = Review._request(entry["proposal"])
            except ValidationError:
                raise _error("review_stale") from None
            expected_key = digest_of(
                [auth["case"], auth["verifier"], "review", proposal["finding"], proposal["request_id"]]
            )
            decision = decisions.get(proposal["finding"], {}).get("decision")
            expected_decision = seal_record(
                {
                    "schema": "bettong.finding-decision/1",
                    **{
                        name: proposal[name]
                        for name in (
                            "finding",
                            "scope",
                            "outcome",
                            "reason",
                            "calculations",
                            "challenges",
                            "receipts",
                        )
                    },
                }
            )
            if (
                key != expected_key
                or entry["request"] != digest_of(proposal)
                or receipt.get("prior") != proposal["expected_head"]
                or receipt.get("replay") != proposal["replay"]
                or decision != expected_decision
            ):
                raise _error("review_stale")
            identity = receipt.get("digest")
            if (
                not _digest(identity)
                or identity in seen_requests
                or by_head.get(identity) != receipt
                or entry["request"] != receipt.get("request")
            ):
                raise _error("review_stale")
            seen_requests.add(identity)
        current = state["head"]
        seen: set[str] = set()
        while current is not None:
            if current in seen or current not in by_head:
                raise _error("review_stale")
            seen.add(current)
            current = by_head[current]["prior"]
        if len(seen) != len(by_head) or seen != seen_requests:
            raise _error("review_stale")

    def _finding(self, auth: dict[str, Any], identity: str) -> dict[str, Any]:
        try:
            finding = self._load_finding(auth["handoff"], identity)
        except Exception:
            raise _denied() from None
        _limit(finding, 8 * 1024 * 1024)
        keys = {
            "schema",
            "id",
            "scope",
            "reading",
            "claim",
            "premises",
            "answer",
            "receipt",
            "dependencies",
            "digest",
        }
        if (
            type(finding) is not dict
            or set(finding) != keys
            or finding.get("schema") != "bettong.finding/1"
            or not _id(finding.get("id"))
            or any(not _digest(finding.get(k)) for k in ("scope", "claim", "answer"))
            or not (finding.get("reading") is None or _id(finding.get("reading")))
            or not _set(finding.get("premises"))
            or not _set(finding.get("dependencies"))
            or not (finding.get("receipt") is None or _digest(finding["receipt"]))
            or not verify_seal(finding)
            or finding["digest"] != identity
        ):
            raise _error("review_stale")
        return deepcopy(finding)

    @staticmethod
    def _request(request: object) -> dict[str, Any]:
        _limit(request, 65536)
        fields = {
            "request_id",
            "expected_head",
            "finding",
            "scope",
            "outcome",
            "reason",
            "calculations",
            "challenges",
            "receipts",
            "replay",
        }
        if (
            type(request) is not dict
            or set(request) != fields
            or not _id(request.get("request_id"))
            or not _digest(request.get("finding"))
            or not _digest(request.get("scope"))
            or request.get("outcome") not in {"accepted", "withheld"}
            or not _id(request.get("reason"))
            or any(not _set(request.get(k)) for k in ("calculations", "challenges", "receipts"))
            or not (request.get("replay") is None or _digest(request["replay"]))
            or not (request.get("expected_head") is None or _digest(request["expected_head"]))
        ):
            raise _error("record_invalid")
        return deepcopy(request)

    def _evidence(
        self, auth: dict[str, Any], finding: dict[str, Any], request: dict[str, Any], phase: str = "review"
    ) -> None:
        if request["outcome"] == "accepted" and (
            not finding["premises"]
            or finding["receipt"] is None
            or finding["receipt"] not in request["receipts"]
            or not request["calculations"]
            or not request["challenges"]
            or not request["receipts"]
            or request["replay"] is None
        ):
            raise _error("reader_unqualified")
        # Host verifier is trusted and must treat this detached context as read-only.
        context = deepcopy({"auth": auth, "finding": finding, "request": request, "phase": phase})
        checks = (
            (
                [("dependency", x) for x in finding["dependencies"]]
                + [("premise", x) for x in finding["premises"]]
                if request["outcome"] == "accepted"
                else []
            )
            + [("calculation", x) for x in request["calculations"]]
            + [("challenge", x) for x in request["challenges"]]
            + [("receipt", x) for x in request["receipts"]]
            + ([("replay", request["replay"])] if request["replay"] is not None else [])
        )
        for kind, identity in checks:
            try:
                good = self._verify_evidence(kind, identity, context)
            except Exception:
                raise _denied() from None
            if good is not True:
                raise _error("reader_unqualified")

    @staticmethod
    def _saved(saved: object, auth: dict[str, Any], finding: dict[str, Any]) -> dict[str, Any]:
        if type(saved) is not dict or set(saved) != {"decision", "receipt"}:
            raise _error("review_stale")
        decision, receipt = saved["decision"], saved["receipt"]
        if (
            type(decision) is not dict
            or type(receipt) is not dict
            or not verify_seal(decision)
            or not verify_seal(receipt)
            or decision.get("finding") != finding["digest"]
            or decision.get("scope") != finding["scope"]
            or receipt.get("finding") != finding["digest"]
            or receipt.get("execution") != auth["execution"]
            or receipt.get("handoff") != auth["handoff"]
            or any(
                receipt.get(k) != auth[k]
                for k in ("operator", "operator_session", "operator_commitment", "verifier_commitment")
            )
            or receipt.get("reviewer") != auth["verifier"]
            or receipt.get("decision") != decision["digest"]
        ):
            raise _error("review_stale")
        return deepcopy(saved)

    def review(self, request: dict[str, Any]) -> dict[str, Any]:
        candidate = request.get("finding") if type(request) is dict else None
        subject = candidate if type(candidate) is str else ""
        try:
            original = canonical_json_bytes(request)
        except (ValidationError, RecursionError, TypeError):
            original = None
        auth = self._auth("review", subject)
        with self._transaction() as tx:
            self._again("review", subject, auth)
            state = self._state(tx, auth)
            proposal = self._request(request)
            if (
                original is None
                or canonical_json_bytes(proposal) != original
                or proposal["finding"] != subject
            ):
                raise _error("binding_mismatch")
            finding = self._finding(auth, proposal["finding"])
            if proposal["scope"] != finding["scope"]:
                raise _error("review_stale")
            key = digest_of([auth["case"], auth["principal"], "review", subject, proposal["request_id"]])
            fingerprint = digest_of(proposal)
            prior = state["requests"].get(key)
            saved = state["reviews"].get(subject)
            if prior is not None:
                if type(prior) is not dict or prior.get("request") != fingerprint:
                    raise _error("commitment_conflict")
                old = self._saved(saved, auth, finding)
                if prior.get("receipt") != old["receipt"]:
                    raise _error("review_stale")
                self._evidence(auth, finding, proposal, "revalidate")
                self._again("review", subject, auth)
                result = deepcopy(old["receipt"])
            else:
                if saved is not None:
                    raise _error("commitment_conflict")
                if proposal["expected_head"] != state["head"]:
                    raise _error("binding_mismatch")
                self._evidence(auth, finding, proposal)
                decision = seal_record(
                    {
                        "schema": "bettong.finding-decision/1",
                        **{
                            name: proposal[name]
                            for name in (
                                "finding",
                                "scope",
                                "outcome",
                                "reason",
                                "calculations",
                                "challenges",
                                "receipts",
                            )
                        },
                    }
                )
                receipt = seal_record(
                    {
                        "schema": "bettong.review-receipt/1",
                        "execution": auth["execution"],
                        "handoff": auth["handoff"],
                        "operator": auth["operator"],
                        "operator_session": auth["operator_session"],
                        "operator_commitment": auth["operator_commitment"],
                        "verifier_commitment": auth["verifier_commitment"],
                        "reviewer": auth["principal"],
                        "session": auth["session"],
                        "grant": auth["grant"],
                        "finding": subject,
                        "decision": decision["digest"],
                        "replay": proposal["replay"],
                        "request": fingerprint,
                        "prior": state["head"],
                    }
                )
                state["reviews"][subject] = {"decision": decision, "receipt": receipt}
                state["requests"][key] = {"request": fingerprint, "receipt": receipt, "proposal": proposal}
                state["head"] = receipt["digest"]
                self._again("review", subject, auth)
                tx.commit(state)
                self._again("review", subject, auth)
                result = deepcopy(receipt)
        self._again("review", subject, auth)
        return result

    def lookup(self, finding_id: str) -> dict[str, Any]:
        auth = self._auth("lookup", finding_id)
        with self._transaction() as tx:
            self._again("lookup", finding_id, auth)
            state = self._state(tx, auth)
            if auth["role"] == "operator" and any(
                item["receipt"]["session"] == auth["session"] for item in state["reviews"].values()
            ):
                raise _denied()
            if not _digest(finding_id):
                raise _error("record_invalid")
            finding = self._finding(auth, finding_id)
            saved = self._saved(state["reviews"].get(finding_id), auth, finding)
            entries = [r for r in state["requests"].values() if r["receipt"] == saved["receipt"]]
            if len(entries) != 1:
                raise _error("review_stale")
            self._evidence(auth, finding, entries[0]["proposal"], "revalidate")
            self._again("lookup", finding_id, auth)
        self._again("lookup", finding_id, auth)
        return saved
