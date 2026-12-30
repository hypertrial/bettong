"""Host-side protocol for the fixed local isolation rehearsal.

This is a development boundary, not an isolation attestation. The caller owns all
paths, pins, policy and the lifetime of the sandboxed process.
"""

import json
from collections.abc import Callable

from bettong.canonical import digest_of, loads_strict
from bettong.errors import BettongError
from bettong.reconcile_host import HostCase

_MAX_REQUEST = 256
_MAX_REQUESTS = 32
_ACTIONS = frozenset({"metadata", "eligibility", "inspect", "recover", "freeze", "run"})


class Boundary:
    """Accept only fixed, argument-free requests and emit outcome-independent refusals."""

    def __init__(
        self,
        host: HostCase,
        freeze: Callable[[], tuple[str, str]],
        can_freeze: Callable[[], bool],
        issue_grant: Callable[[], None],
        log: Callable[[str], None],
    ):
        self.host = host
        self.freeze = freeze
        self.log = log
        self.can_freeze = can_freeze
        self.issue_grant = issue_grant
        self.freeze_attempted = False
        self.frozen = False
        self.requests = 0

    def request(self, raw: bytes) -> bytes:
        self.requests += 1
        try:
            if self.requests > _MAX_REQUESTS or len(raw) > _MAX_REQUEST or not raw.endswith(b"\n"):
                raise ValueError
            request = loads_strict(raw)
            if not isinstance(request, dict) or set(request) != {"action"}:
                raise ValueError
            action = request["action"]
            if not isinstance(action, str) or action not in _ACTIONS:
                raise ValueError
        except (BettongError, ValueError, TypeError, UnicodeError):
            self.log("invalid")
            return b'{"status":"unavailable"}\n'
        self.log(action)
        response = {"status": "pending"}
        if action == "metadata":
            # Static, preauthorized material; no source-derived strings or counts.
            response = {"status": "ready", "profile": "synthetic-table"}
        elif action == "eligibility":
            response = {"status": "ready", "decision": "host-authorized"}
        elif action == "freeze":
            try:
                if self.freeze_attempted or not self.can_freeze():
                    raise ValueError
                self.freeze_attempted = True
                pins = self.freeze()
                if pins != (self.host.plan, self.host.freeze):
                    raise ValueError
                self.log("freeze-pinned")
                self.issue_grant()
                self.host.authorize("investigate", self.host.plan, self.host.freeze)
                self.log("grant-authorized")
                self.frozen = True
                response = {"status": "ready"}
            except Exception:
                self.log("freeze-denied")
                self.frozen = False
                response = {"status": "unavailable"}
        elif action == "run":
            if self.frozen:
                response = self.host.run()
                self.log("computation-" + response["status"])
            else:
                self.log("computation-denied")
        # Inspection and recovery deliberately expose no existing receipt before freeze.
        return json.dumps(response, sort_keys=True, separators=(",", ":")).encode() + b"\n"


def pinned_freeze(host: HostCase) -> tuple[str, str]:
    """Resolve, compare, save and recheck a host-owned freeze in the case directory."""
    import contextlib
    import io
    import os

    from bettong import cli, reconcile_handoff
    from bettong.reconcile_host import _LOCK

    with _LOCK:
        previous = os.getcwd()
        try:
            os.chdir(host.case)
            plan, document = reconcile_handoff._resolve(False)
            if plan["plan"] != host.plan or digest_of(document) != host.freeze:
                raise ValueError("pin mismatch")
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                result = cli.main(["plan", "--freeze", "--summary"])
            envelope = loads_strict(output.getvalue())
            if result != 0 or envelope["status"] != "ok":
                raise ValueError("freeze failed")
            receipt = envelope["data"]
            if receipt["plan"] != host.plan or receipt["freeze"]["sha256"] != host.freeze:
                raise ValueError("pin mismatch")
            reconcile_handoff.check_freeze(document, host.freeze)
            return host.plan, host.freeze
        finally:
            os.chdir(previous)
