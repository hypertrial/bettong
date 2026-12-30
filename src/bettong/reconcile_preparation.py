"""Host-side preparation boundary; the host supplies isolation and an external journal.

The callbacks and journal are trusted services, not adapters supplied to a role. The
journal transaction must serialize each case, authenticate its external head and pins,
and atomically persist ``commit`` before returning. Authorization must authenticate
live credentials and all external predecessor pins on every call. This module is not
an operating-system sandbox.
"""

from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from copy import deepcopy
from datetime import UTC, datetime
from typing import Any, Protocol

from bettong.canonical import canonical_json_bytes, digest_of
from bettong.errors import PolicyDeniedError, ValidationError


class Transaction(Protocol):
    """Authenticated, serialized external journal transaction."""

    def load(self) -> dict[str, Any]: ...

    def commit(self, state: dict[str, Any]) -> None: ...


def _error(code: str) -> ValidationError:
    return ValidationError("Preparation transition refused.", code=code)


def _denied() -> PolicyDeniedError:
    return PolicyDeniedError("Host authorization denied.", code="host_denied")


def _limit(value: Any, maximum: int) -> None:
    try:
        pending = [(value, 0)]
        while pending:
            item, depth = pending.pop()
            if depth > 32:
                raise _error("profile_limit")
            if isinstance(item, str) and len(item.encode("utf-8")) > 65536:
                raise _error("profile_limit")
            if isinstance(item, (list, dict)):
                if len(item) > 65536:
                    raise _error("profile_limit")
                values = list(item.items()) if isinstance(item, dict) else list(enumerate(item))
                for key, child in values:
                    if isinstance(key, str) and len(key.encode("utf-8")) > 65536:
                        raise _error("profile_limit")
                    pending.append((child, depth + 1))
        if len(canonical_json_bytes(value)) > maximum:
            raise _error("profile_limit")
    except ValidationError as error:
        if error.code == "profile_limit":
            raise
        raise _error("record_invalid") from None
    except (UnicodeError, RecursionError):
        raise _error("record_invalid") from None


class Preparation:
    """Coordinate protected preparation using host-owned services.

    ``authorize`` must return live authenticated grant bindings including principal,
    session, assignment, grant, view and members, and must reject revoked credentials,
    expired grants, changed installation or predecessor pins, and lost isolation.
    The journal must be inaccessible to role callers and reject rollback or copies.
    The trusted callbacks screen complete nested views, read bounded members, validate
    comparison and coverage, and produce a provisional execution grant respectively.
    The external authority must activate that grant only after its journal commit.
    """

    def __init__(
        self,
        *,
        authorize: Callable[[str, str, str | None], dict[str, Any]],
        journal: Callable[[], AbstractContextManager[Transaction]],
        view: Callable[[str], dict[str, Any]],
        read_member: Callable[[str], bytes],
        validate_reconstruction: Callable[[dict[str, Any]], bool],
        compare: Callable[[dict[str, Any], dict[str, Any]], dict[str, Any]],
        freeze: Callable[[dict[str, Any], dict[str, Any]], dict[str, Any]],
    ) -> None:
        self._authorize = authorize
        self._journal = journal
        self._view = view
        self._read_member = read_member
        self._validate_reconstruction = validate_reconstruction
        self._compare = compare
        self._freeze = freeze

    @contextmanager
    def _transaction(self) -> Iterator[Transaction]:
        # Host failures can include private paths or source material.
        try:
            with self._journal() as tx:
                yield tx
        except ValidationError as error:
            if error.code in {
                "record_invalid",
                "binding_mismatch",
                "commitment_conflict",
                "independence_lost",
                "profile_limit",
            }:
                raise _error(error.code) from None
            raise _denied() from None
        except Exception:
            raise _denied() from None

    def _auth(self, operation: str, role: str, member: str | None = None) -> dict[str, Any]:
        try:
            auth = self._authorize(operation, role, member)
            if not isinstance(auth, dict) or any(
                not isinstance(auth.get(k), str) or not auth[k]
                for k in ("principal", "session", "assignment", "case")
            ):
                raise _denied()
            if role in {"operator", "verifier"}:
                if any(not isinstance(auth.get(k), str) or not auth[k] for k in ("grant", "view")):
                    raise _denied()
                if (
                    not isinstance(auth.get("members"), list)
                    or member is not None
                    and member not in auth["members"]
                ):
                    raise _denied()
            if member is not None and any(
                not isinstance(auth.get(k), str) or not auth[k] for k in ("source", "edition")
            ):
                raise _denied()
            return deepcopy(auth)
        except Exception:
            raise _denied() from None

    @staticmethod
    def _state(tx: Transaction, auth: dict[str, Any]) -> dict[str, Any]:
        state = tx.load()
        if not isinstance(state, dict) or state.get("assignment") != auth["assignment"]:
            raise _error("binding_mismatch")
        if state.get("independence_lost") is not False:
            raise _error("independence_lost")
        if not isinstance(state.get("roles"), dict) or not isinstance(state.get("receipts"), dict):
            raise _error("binding_mismatch")
        return deepcopy(state)

    @staticmethod
    def _role(state: dict[str, Any], role: str, auth: dict[str, Any]) -> None:
        if role not in {"operator", "verifier"}:
            raise _denied()
        roles = state["roles"]
        other = "verifier" if role == "operator" else "operator"
        own = roles.get(role)
        peer = roles.get(other)
        if own is not None and (own.get("principal"), own.get("session")) != (
            auth["principal"],
            auth["session"],
        ):
            raise _denied()
        if peer is not None and (
            peer.get("principal") == auth["principal"] or peer.get("session") == auth["session"]
        ):
            raise _denied()
        if own is None:
            roles[role] = {
                "principal": auth["principal"],
                "session": auth["session"],
                "view": auth["view"],
                "commitment": None,
            }
        elif own.get("view") != auth["view"]:
            raise _error("binding_mismatch")

    def _again(self, operation: str, role: str, member: str | None, auth: dict[str, Any]) -> None:
        if canonical_json_bytes(self._auth(operation, role, member)) != canonical_json_bytes(auth):
            raise _denied()

    def _views(self, state: dict[str, Any]) -> dict[str, dict[str, Any]]:
        try:
            views = {role: self._view(role) for role in ("operator", "verifier")}
            if any(not isinstance(view, dict) for view in views.values()):
                raise _error("binding_mismatch")
            if views["operator"].get("common") is None or canonical_json_bytes(
                views["operator"]["common"]
            ) != canonical_json_bytes(views["verifier"].get("common")):
                raise _error("binding_mismatch")
            for role, view in views.items():
                if view.get("role") != role or view.get("assignment") != state["assignment"]:
                    raise _error("binding_mismatch")
                if any(not isinstance(view.get(k), str) or not view[k] for k in ("principal", "session")):
                    raise _error("binding_mismatch")
            if any(views["operator"][k] == views["verifier"][k] for k in ("principal", "session")):
                raise _error("binding_mismatch")
            for role, binding in state["roles"].items():
                if role not in views or digest_of(views[role]) != binding.get("view"):
                    raise _error("binding_mismatch")
                if any(views[role][k] != binding.get(k) for k in ("principal", "session")):
                    raise _error("binding_mismatch")
            return views
        except ValidationError:
            raise _error("binding_mismatch") from None
        except Exception:
            raise _denied() from None

    def assignment_view(self, role: str) -> dict[str, Any]:
        auth = self._auth("reconstruct", role)
        with self._transaction() as tx:
            self._again("reconstruct", role, None, auth)
            state = self._state(tx, auth)
            self._role(state, role, auth)
            selected = self._views(state)[role]
            self._again("reconstruct", role, None, auth)
            tx.commit(state)
            self._again("reconstruct", role, None, auth)
            return deepcopy(selected)

    def member(self, role: str, member: str) -> bytes:
        auth = self._auth("reconstruct", role, member)
        with self._transaction() as tx:
            self._again("reconstruct", role, member, auth)
            state = self._state(tx, auth)
            self._role(state, role, auth)
            self._views(state)
            exposures = state.setdefault("exposures", [])
            if not isinstance(exposures, list):
                raise _error("binding_mismatch")
            if len(exposures) >= 65536:
                raise _error("profile_limit")
            predecessor = digest_of(exposures[-1]) if exposures else None
            if "exposure_head" in state and state["exposure_head"] != predecessor:
                raise _error("binding_mismatch")
            event = {
                "principal": auth["principal"],
                "session": auth["session"],
                "edition": auth["edition"],
                "source": auth["source"],
                "member": member,
                "population": None,
                "field": None,
                "occurrence": None,
                "decision": None,
                "reading": None,
                "activity": auth["grant"],
                "first_seen": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
                "prior": predecessor,
            }
            exposures.append(event)
            state["exposure_head"] = digest_of(event)
            self._again("reconstruct", role, member, auth)
            tx.commit(state)
            self._again("reconstruct", role, member, auth)
            try:
                result = self._read_member(member)
            except Exception:
                raise _denied() from None
            if not isinstance(result, bytes):
                raise _denied()
            self._again("reconstruct", role, member, auth)
            return result

    def commit(self, role: str, request: dict[str, Any]) -> dict[str, Any]:
        auth = self._auth("commit", role)
        with self._transaction() as tx:
            self._again("commit", role, None, auth)
            state = self._state(tx, auth)
            self._role(state, role, auth)
            self._views(state)
            _limit(request, 65536)
            fields = {"schema", "case", "operation", "subject", "request_id", "expected_head", "payload"}
            if (
                not isinstance(request, dict)
                or set(request) != fields
                or request.get("schema") != "bettong.transition-request/1"
            ):
                raise _error("record_invalid")
            if request.get("operation") != "commit" or not all(
                isinstance(request.get(k), str) and request[k] for k in ("case", "subject", "request_id")
            ):
                raise _error("record_invalid")
            if request["case"] != auth["case"] or request["subject"] != auth["assignment"]:
                raise _error("binding_mismatch")
            key = digest_of(
                [request["case"], auth["principal"], "commit", request["subject"], request["request_id"]]
            )
            request_digest = digest_of(request)
            prior = state["receipts"].get(key)
            if prior is not None and prior["request"] != request_digest:
                raise _error("commitment_conflict")
            payload = request["payload"]
            if not isinstance(payload, dict):
                raise _error("record_invalid")
            if any(
                payload.get(k) != v
                for k, v in {
                    "assignment": auth["assignment"],
                    "role": role,
                    "principal": auth["principal"],
                    "session": auth["session"],
                    "grant": auth["grant"],
                    "view": auth["view"],
                }.items()
            ):
                raise _error("binding_mismatch")
            if prior is not None:
                if digest_of(state["roles"][role]["commitment"]) != prior["receipt"]["commitment"]:
                    raise _error("binding_mismatch")
                self._again("commit", role, None, auth)
                return deepcopy(prior["receipt"])
            try:
                valid = self._validate_reconstruction(deepcopy(payload))
            except Exception:
                raise _denied() from None
            if valid is not True:
                raise _error("record_invalid")
            if state["roles"][role]["commitment"] is not None:
                raise _error("commitment_conflict")
            heads = state.setdefault("heads", {})
            if request["expected_head"] != heads.get(role):
                raise _error("binding_mismatch")
            receipt = {
                "schema": "bettong.preparation-receipt/1",
                "request": request_digest,
                "commitment": digest_of(payload),
                "prior": heads.get(role),
            }
            state["roles"][role]["commitment"] = deepcopy(payload)
            state["receipts"][key] = {"request": request_digest, "receipt": receipt}
            heads[role] = digest_of(receipt)
            self._again("commit", role, None, auth)
            tx.commit(state)
            self._again("commit", role, None, auth)
            return deepcopy(receipt)

    def comparison(self) -> dict[str, Any]:
        auth = self._auth("compare", "supervisor")
        with self._transaction() as tx:
            self._again("compare", "supervisor", None, auth)
            state = self._state(tx, auth)
            roles = state["roles"]
            if any(
                not isinstance(roles.get(role), dict) or not isinstance(roles[role].get("commitment"), dict)
                for role in ("operator", "verifier")
            ):
                raise _denied()
            self._views(state)
            result = state.get("comparison")
            if result is None:
                try:
                    result = self._compare(
                        deepcopy(roles["operator"]["commitment"]), deepcopy(roles["verifier"]["commitment"])
                    )
                except Exception:
                    raise _denied() from None
            _limit(result, 8 * 1024 * 1024)
            if (
                not isinstance(result, dict)
                or result.get("assignment") != auth["assignment"]
                or result.get("operator") != digest_of(roles["operator"]["commitment"])
                or result.get("verifier") != digest_of(roles["verifier"]["commitment"])
            ):
                raise _error("binding_mismatch")
            if state.get("comparison") is not None:
                self._again("compare", "supervisor", None, auth)
                return deepcopy(result)
            state["comparison"] = deepcopy(result)
            self._again("compare", "supervisor", None, auth)
            tx.commit(state)
            self._again("compare", "supervisor", None, auth)
            return deepcopy(result)

    def execution(self, execution: dict[str, Any]) -> dict[str, Any]:
        auth = self._auth("freeze", "supervisor")
        with self._transaction() as tx:
            self._again("freeze", "supervisor", None, auth)
            state = self._state(tx, auth)
            _limit(execution, 8 * 1024 * 1024)
            comparison = state.get("comparison")
            if not isinstance(comparison, dict) or not isinstance(execution, dict):
                raise _error("binding_mismatch")
            if execution.get("assignment") != auth["assignment"] or execution.get("comparison") != digest_of(
                comparison
            ):
                raise _error("binding_mismatch")
            self._views(state)
            if state.get("execution") is not None:
                if canonical_json_bytes(state["execution"]) != canonical_json_bytes(
                    execution
                ) or not isinstance(state.get("execution_grant"), dict):
                    raise _error("commitment_conflict")
                self._again("freeze", "supervisor", None, auth)
                return deepcopy(state["execution_grant"])
            try:
                grant = self._freeze(deepcopy(execution), deepcopy(comparison))
            except Exception:
                raise _denied() from None
            if not isinstance(grant, dict) or grant.get("execution") != digest_of(execution):
                raise _error("binding_mismatch")
            if state.get("execution") is not None and canonical_json_bytes(
                state["execution"]
            ) != canonical_json_bytes(execution):
                raise _error("commitment_conflict")
            state["execution"] = deepcopy(execution)
            state["execution_grant"] = deepcopy(grant)
            self._again("freeze", "supervisor", None, auth)
            tx.commit(state)
            self._again("freeze", "supervisor", None, auth)
            return deepcopy(grant)
