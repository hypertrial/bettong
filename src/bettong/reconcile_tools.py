"""Strict adapter for a trusted, externally isolated reconciliation host.

The host supplies screened operations, active state and authorization. This adapter
is not an isolation boundary and does not issue grants or accept filesystem paths.
"""

import copy
from collections.abc import Callable, Mapping
from typing import Any

from bettong.errors import BettongError

_OPERATIONS = {
    "awaiting_decisions": ("inspect", "prepare"),
    "ready": ("inspect", "run"),
    "frozen": ("run",),
    "investigated": ("run",),
    "replayed": ("run",),
    "handed_off": ("lookup", "replay"),
    "blocked": ("inspect", "prepare"),
    "blocked_run": ("run",),
    "blocked_replay": ("replay",),
}
_DESCRIPTIONS = {
    "status": "Read the host-screened workflow status; this is not fresh verification.",
    "inspect": "Read the host-screened metadata for the authorized case.",
    "prepare": "Prepare the host-owned intent using authorized metadata and constraints.",
    "run": "Run or resume the authorized pinned workflow, including fresh replay.",
    "replay": "Run a fresh authorized replay of the pinned workflow.",
    "lookup": "Read existing pinned findings; lookup is not fresh verification.",
}
_EMPTY = {"type": "object", "properties": {}, "required": [], "additionalProperties": False}
_LOOKUP = {
    "type": "object",
    "properties": {
        "ordinal": {"type": ["integer", "null"], "minimum": 0},
        "offset": {"type": "integer", "minimum": 0},
        "limit": {"type": "integer", "minimum": 1, "maximum": 100},
    },
    "required": ["ordinal", "offset", "limit"],
    "additionalProperties": False,
}


class ToolAdapter:
    """Expose fixed host operations only; host callbacks must enforce isolation and pins.

    ``state`` returns a host-owned state name. ``authorize`` must raise on every
    unauthorized access, including revocation and session expiry. ``operations``
    produce screened JSON-compatible responses and perform the same validation as
    the host CLI workflow. No callback is supplied by the operator.
    """

    def __init__(
        self,
        state: Callable[[], str],
        authorize: Callable[[str], None],
        operations: Mapping[str, Callable[..., Any]],
    ) -> None:
        self._state = state
        self._authorize = authorize
        self._operations = dict(operations)
        if set(self._operations) - set(_DESCRIPTIONS) or "status" not in self._operations:
            raise ValueError("invalid host operations")

    def definitions(self) -> list[dict[str, Any]]:
        """Return only operations allowed in the current host state."""
        self._authorize("status")
        state = self._state()
        if state not in _OPERATIONS:
            raise ValueError("invalid host state")
        names = ("status", *_OPERATIONS[state])
        return [
            {
                "name": name,
                "description": _DESCRIPTIONS[name],
                "inputSchema": copy.deepcopy(_LOOKUP if name == "lookup" else _EMPTY),
            }
            for name in names
            if name in self._operations
        ]

    def strict_definitions(self) -> list[dict[str, Any]]:
        """Return the same active operations as strict function definitions."""
        return [
            {
                "type": "function",
                "name": item["name"],
                "description": item["description"],
                "parameters": item["inputSchema"],
                "strict": True,
            }
            for item in self.definitions()
        ]

    def call(self, name: object, arguments: object) -> dict[str, Any]:
        """Validate before calling the host; errors never expose exception text."""
        if type(name) is not str or type(arguments) is not dict:
            return {"status": "error", "code": "invalid_arguments"}
        if name == "lookup":
            if set(arguments) != {"ordinal", "offset", "limit"}:
                return {"status": "error", "code": "invalid_arguments"}
            ordinal, offset, limit = (arguments[k] for k in ("ordinal", "offset", "limit"))
            if (
                (ordinal is not None and (type(ordinal) is not int or ordinal < 0))
                or type(offset) is not int
                or offset < 0
                or type(limit) is not int
                or not 1 <= limit <= 100
                or (ordinal is not None and offset != 0)
            ):
                return {"status": "error", "code": "invalid_arguments"}
        elif arguments:
            return {"status": "error", "code": "invalid_arguments"}
        try:
            allowed = {item["name"] for item in self.definitions()}
            if name not in allowed:
                return {"status": "error", "code": "action_not_permitted"}
            self._authorize(name)
            result = self._operations[name](**arguments)
            self._authorize(name)
            if isinstance(result, dict) and result.get("status") == "unavailable":
                return {"status": "error", "code": "host_denied"}
            return {"status": "ok", "data": result}
        except BettongError as exc:
            return {"status": "error", "code": exc.code}
        except Exception:
            return {"status": "error", "code": "host_denied"}


def protected_host(host: Any) -> ToolAdapter:
    """Bind the adapter to a HostCase, retaining host paths, pins and grants.

    This is only for a supervisor that independently isolates the operator and
    supplies the live session callback. Existing frozen cases are supported; it
    does not create freezes, grants, or authorize pre-freeze inspection.
    """
    import os
    from pathlib import Path

    from bettong import reconcile, reconcile_workflow
    from bettong.reconcile_host import _LOCK, HostCase, _private

    if not isinstance(host, HostCase):
        raise TypeError("HostCase required")

    def authorize(action: str) -> None:
        stage = (
            "handoff" if action in {"lookup", "status"} else "verify" if action == "replay" else "investigate"
        )
        host.authorize(stage, host.plan, host.freeze)
        _private(host.case, directory=True)
        _private(host.vault, directory=True)
        if not all(path.is_absolute() for path in (host.case, host.vault, host.grant)):
            raise ValueError("host paths must be absolute")
        case, vault = host.case.resolve(strict=True), host.vault.resolve(strict=True)
        if case == vault or case in vault.parents or vault in case.parents:
            raise ValueError("host paths overlap")

    def in_case(operation: Callable[[], Any]) -> Any:
        with _LOCK:
            previous = Path.cwd()
            token = reconcile._ACCESS.set(lambda: authorize("status"))
            try:
                os.chdir(host.case)
                return operation()
            finally:
                reconcile._ACCESS.reset(token)
                os.chdir(previous)

    def receipt() -> dict[str, Any] | None:
        from bettong.canonical import digest_of

        with reconcile_workflow._locked(host.vault, host.ref) as path:
            if not path.exists() and not path.is_symlink():
                return None
            data = reconcile_workflow._read(path)
            if (
                data.get("plan") != host.plan
                or data.get("freeze") != host.freeze
                or data.get("policy") != digest_of(host.policy)
                or data.get("grant_required") is not True
                or data.get("exploratory") is not False
            ):
                raise ValueError("unprotected or mismatched receipt")
            reconcile_workflow._access(data, host.authorize, "handoff")
            return data

    def state() -> str:
        data = in_case(receipt)
        if data is None:
            return "frozen"
        if "blocked" in data:
            return "blocked_replay" if data["state"] == "handed_off" else "blocked_run"
        return str(data["state"])

    def status() -> dict[str, Any]:
        data = in_case(receipt)
        if data is None:
            return {"state": "frozen", "next_action": "run", "independent_review": "pending"}
        return reconcile_workflow._state(data) | {"mode": "stored receipt"}

    def run() -> dict[str, str]:
        return host.run(resume=state() != "frozen" or (host.vault / (host.ref + ".json")).exists())

    def replay() -> dict[str, str]:
        return host.run(resume=True)

    def lookup(ordinal: int | None, offset: int, limit: int) -> Any:
        return in_case(
            lambda: reconcile_workflow.lookup(
                host.vault,
                host.ref,
                authorize=host.authorize,
                ordinal=ordinal,
                offset=offset,
                limit=limit,
                all_rows=ordinal is None,
            )
        )

    return ToolAdapter(state, authorize, {"status": status, "run": run, "replay": replay, "lookup": lookup})


def approved_preparation(
    workspace: Any,
    directories: list[str],
    intent: dict[str, Any],
    *,
    recheck: Callable[[], None],
    screen: Callable[[dict[str, Any]], dict[str, Any]],
    template: dict[str, Any] | None = None,
    pin: str | None = None,
) -> ToolAdapter:
    """Bind fixed, independently authorized preparation inputs to a supervisor.

    ``recheck`` enforces the active session and authorization before and after
    operations. ``screen`` must remove all unauthorized pre-freeze information.
    Neither callback is supplied by the operator. This creates no execution grant.
    """
    import copy
    import os
    from pathlib import Path

    from bettong import reconcile_compile, reconcile_declaration
    from bettong.reconcile_host import _LOCK, _private

    root = Path(workspace)
    if not root.is_absolute() or not callable(recheck) or not callable(screen):
        raise ValueError("trusted workspace and callbacks required")
    names = copy.deepcopy(directories)
    fixed_intent = copy.deepcopy(intent)
    fixed_template = copy.deepcopy(template)

    def authorize(_action: str) -> None:
        recheck()
        _private(root, directory=True)

    def invoke(operation: Callable[[], Any]) -> Any:
        with _LOCK:
            authorize("prepare")
            previous = Path.cwd()
            try:
                os.chdir(root)
                result = operation()
                authorize("prepare")
                return result
            finally:
                os.chdir(previous)

    def inspect() -> dict[str, Any]:
        return invoke(lambda: screen(reconcile_compile.inspect_workspace(names)))

    def prepare() -> dict[str, Any]:
        def execute() -> dict[str, Any]:
            compiled = reconcile_compile.compile_intent(fixed_intent, template=fixed_template, pin=pin)
            if compiled["state"] == "ready":
                # Recheck immediately before the first write as well as after it.
                authorize("prepare")
                compiled["written"] = reconcile_declaration.materialize(compiled)
            return screen(compiled)

        return invoke(execute)

    def state() -> str:
        return "ready" if (root / "reconcile.json").exists() else "awaiting_decisions"

    def status() -> dict[str, Any]:
        return {"state": state(), "execution_authority": "not granted"}

    return ToolAdapter(state, authorize, {"status": status, "inspect": inspect, "prepare": prepare})
