"""The supervisor's protocol is closed and requires a pinned freeze."""

import importlib.util
from pathlib import Path

import pytest

spec = importlib.util.spec_from_file_location(
    "operator_boundary", Path(__file__).resolve().parents[1] / "scripts" / "operator_boundary.py"
)
assert spec and spec.loader
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


class Host:
    plan = "a" * 64
    freeze = "b" * 64

    def __init__(self):
        self.allowed = True
        self.calls = 0

    def authorize(self, *args):
        if not self.allowed:
            raise ValueError("private error")

    def run(self):
        if not self.allowed:
            return {"status": "unavailable"}
        self.calls += 1
        return {"status": "complete"}


def test_freeze_is_required_and_revocation_is_checked():
    host = Host()
    log = []
    boundary = module.Boundary(host, lambda: (host.plan, host.freeze), lambda: True, lambda: None, log.append)
    assert boundary.request(b'{"action":"run"}\n') == b'{"status":"pending"}\n'
    assert host.calls == 0
    assert boundary.request(b'{"action":"freeze"}\n') == b'{"status":"ready"}\n'
    assert boundary.request(b'{"action":"run"}\n') == b'{"status":"complete"}\n'
    host.allowed = False
    assert boundary.request(b'{"action":"run"}\n') == b'{"status":"unavailable"}\n'
    assert log.index("freeze-pinned") < log.index("computation-complete")


@pytest.mark.parametrize(
    "raw",
    [
        b"{}\n",
        b'{"action":"run","path":"secret"}\n',
        b'{"action":"run","action":"freeze"}\n',
        b'{"action":"shell"}\n',
        b"\xff\n",
        b"{}",
        b" " * 257 + b"\n",
    ],
)
def test_invalid_requests_are_opaque_and_have_no_effect(raw):
    host = Host()
    boundary = module.Boundary(
        host, lambda: (host.plan, host.freeze), lambda: True, lambda: None, lambda _: None
    )
    assert boundary.request(raw) == b'{"status":"unavailable"}\n'
    assert host.calls == 0 and not boundary.frozen


def test_wrong_freeze_fails_closed():
    host = Host()
    boundary = module.Boundary(
        host, lambda: (host.plan, "c" * 64), lambda: True, lambda: None, lambda _: None
    )
    assert boundary.request(b'{"action":"freeze"}\n') == b'{"status":"unavailable"}\n'
    assert boundary.request(b'{"action":"run"}\n') == b'{"status":"pending"}\n'
    assert host.calls == 0


def test_rehearsal_integrates_host_case_and_cli(tmp_path, monkeypatch):
    import sys

    from bettong import reconcile, reconcile_rules
    from bettong.canonical import file_sha256

    scripts = Path(__file__).resolve().parents[1] / "scripts"
    monkeypatch.syspath_prepend(str(scripts))
    sys.modules["operator_boundary"] = module
    import isolation_host

    class Socket:
        def bind(self, address):
            pass

        def listen(self, count):
            pass

        def getsockname(self):
            return ("127.0.0.1", 1234)

        def close(self):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

    monkeypatch.setattr(isolation_host.socket, "socket", Socket)
    monkeypatch.setattr(isolation_host.socket, "create_connection", lambda *args, **kwargs: Socket())
    checker = Path(__file__).resolve()
    monkeypatch.setattr(reconcile, "_environment", lambda: ({"checker": file_sha256(checker)}, checker))
    monkeypatch.setattr(
        reconcile_rules, "check_lines", lambda command, seconds, questions: [True] * len(questions)
    )

    def simulated_operator(root, factory, log, *, after_request=None):
        running = True
        host, can_freeze, retain_freeze, issue_grant = factory(
            "first-session" if not (root / "seen").exists() else "second-session",
            lambda: (
                "first-session"
                if running and not (root / "seen").exists()
                else "second-session"
                if running
                else None
            ),
        )
        boundary = module.Boundary(host, retain_freeze, can_freeze, issue_grant, log)
        responses = []
        for action in (
            "metadata",
            "eligibility",
            "inspect",
            "recover",
            "shell",
            "invalid-path",
            "run",
            "freeze",
            "run",
            "run",
        ):
            request = (
                {"action": "inspect", "path": "private"} if action == "invalid-path" else {"action": action}
            )
            response = boundary.request(json.dumps(request).encode() + b"\n")
            responses.append(response)
            if after_request:
                after_request(len(responses), response)
        running = False
        (root / "seen").touch()
        return responses, {"setup_seconds": 0, "teardown_seconds": 0}

    import json

    result = isolation_host.rehearsal(
        tmp_path / "private",
        operator=simulated_operator,
        probe=lambda *args: (isolation_host._EXPECTED, 0),
    )
    assert result["result"] == "scripted_checks_passed"
    events = [
        json.loads(line)["event"]
        for line in (tmp_path / "private" / "chronology.jsonl").read_text().splitlines()
    ]
    assert (
        events.index("freeze-pinned")
        < events.index("grant-issued")
        < events.index("computation-complete")
        < events.index("grant-revoked")
    )
    assert (tmp_path / "private" / "summary.json").exists()


def test_grant_is_issued_only_after_pins_and_cannot_be_reissued():
    host = Host()
    events = []
    grant = []

    def freeze():
        assert not grant
        events.append("pins-retained")
        return host.plan, host.freeze

    def issue():
        assert events == ["freeze", "pins-retained", "freeze-pinned"]
        grant.append("issued")

    boundary = module.Boundary(host, freeze, lambda: True, issue, events.append)
    assert boundary.request(b'{"action":"freeze"}\n') == b'{"status":"ready"}\n'
    host.allowed = False
    assert boundary.request(b'{"action":"run"}\n') == b'{"status":"unavailable"}\n'
    assert boundary.request(b'{"action":"freeze"}\n') == b'{"status":"unavailable"}\n'
    assert grant == ["issued"] and "freeze-denied" in events


def test_missing_isolation_and_failed_freeze_cannot_issue_grant():
    host = Host()
    actions = []
    boundary = module.Boundary(
        host, lambda: actions.append("freeze"), lambda: False, lambda: actions.append("grant"), lambda _: None
    )
    assert boundary.request(b'{"action":"freeze"}\n') == b'{"status":"unavailable"}\n'
    assert actions == []
    boundary = module.Boundary(
        host, lambda: (host.plan, "c" * 64), lambda: True, lambda: actions.append("grant"), lambda _: None
    )
    assert boundary.request(b'{"action":"freeze"}\n') == b'{"status":"unavailable"}\n'
    assert actions == []
