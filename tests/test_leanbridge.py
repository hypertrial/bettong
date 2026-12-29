"""LeanBridge against small re-decider scripts, and the agreement rule.

The re-deciders are Python scripts written to tmp_path and run by this interpreter; no Lean is needed.
"""

import json
import os
import signal
import sys
import time
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

import pytest

from bettong.errors import PreconditionError, ValidationError
from bettong.leanbridge import LeanBridge, check_agreement
from bettong.solver import SolverResult, Verdict, run_solver

SAT, UNSAT, UNKNOWN = Verdict.SAT, Verdict.UNSAT, Verdict.UNKNOWN
TIMEOUT, ERROR, UNAVAILABLE = Verdict.TIMEOUT, Verdict.ERROR, Verdict.UNAVAILABLE
SECRET = "hunter2"
# Decides the claim "reported equals the sum of readings".
RE_DECIDER = """
import json, sys
claim = json.load(sys.stdin)
print("SAT" if claim["reported"] == sum(claim["readings"]) else "UNSAT")
"""
AGREES = {"reported": 5, "readings": [2, 3]}
CONTRADICTS = {"reported": 6, "readings": [2, 3]}


class Adapter:
    """JSON in, one verdict word out. Either half can be replaced; the output it was given is kept."""

    def __init__(
        self,
        serialize: Callable[[Mapping[str, Any]], Any] = json.dumps,
        parse: Callable[[str], Any] = lambda stdout: Verdict(stdout.strip()),
    ) -> None:
        self.serialize = serialize
        self._parse = parse
        self.outputs: list[str] = []

    def parse(self, stdout: str) -> Any:
        self.outputs.append(stdout)
        return self._parse(stdout)


Decide = Callable[..., SolverResult]


@pytest.fixture
def decide(tmp_path: Path) -> Decide:
    """Run source as the re-decider for claim."""

    def run(
        source: str,
        claim: Mapping[str, Any] = AGREES,
        *arguments: str,
        adapter: Adapter | None = None,
        timeout: float = 20,
    ) -> SolverResult:
        script = tmp_path / "redecider.py"
        script.write_text(source, encoding="utf-8")
        command = [sys.executable, str(script), *arguments]
        return LeanBridge(command, timeout, adapter or Adapter()).decide(claim)

    return run


@pytest.mark.parametrize(("claim", "expected"), [(AGREES, SAT), (CONTRADICTS, UNSAT)])
def test_agreement_with_the_solver(decide: Decide, claim: dict[str, Any], expected: Verdict) -> None:
    total = " ".join(map(str, claim["readings"]))
    solver = run_solver(f"(assert (= {claim['reported']} (+ {total})))", 10)
    lean = decide(RE_DECIDER, claim)
    assert (lean.verdict, lean.engine) == (expected, "lean")
    assert check_agreement({"solver": solver.verdict, "lean": lean.verdict}) == expected


def test_disagreement_is_an_error(decide: Decide) -> None:
    lean = decide("print('UNSAT')")
    assert lean.verdict == UNSAT
    assert check_agreement({"exact": SAT, "solver": SAT, "lean": lean.verdict}) == ERROR


@pytest.mark.parametrize("word", ["UNKNOWN", "TIMEOUT", "UNAVAILABLE"])
def test_undecided_answers_are_kept_apart(decide: Decide, word: str) -> None:
    assert decide(f"print('{word}')").verdict == Verdict(word)


@pytest.mark.parametrize("kind", ["absent", "not-on-path", "not-executable", "directory"])
def test_unusable_binary_never_becomes_a_verdict(tmp_path: Path, kind: str) -> None:
    plain = tmp_path / "plain"
    plain.write_text("#!/bin/sh\necho SAT\n", encoding="utf-8")
    plain.chmod(0o644)
    binary = {
        "absent": str(tmp_path / "absent"),
        "not-on-path": "bettong-no-such-binary",
        "not-executable": str(plain),
        "directory": str(tmp_path),
    }[kind]
    with pytest.raises(PreconditionError) as caught:
        LeanBridge([binary], 10, Adapter()).decide(AGREES)
    assert caught.value.code == "redecider_missing"


@pytest.mark.parametrize("command", ["lean --run x", [], [""], ["lean", 1], ["lean", "a\0b"]])
def test_command_must_be_separate_strings(command: Any) -> None:
    with pytest.raises(ValidationError) as caught:
        LeanBridge(command, 10, Adapter())
    assert caught.value.code == "invalid_command"


@pytest.mark.parametrize("timeout", [0, -1, float("nan"), float("inf"), True, "10"])
def test_timeout_must_be_positive_and_finite(timeout: Any) -> None:
    with pytest.raises(ValidationError) as caught:
        LeanBridge([sys.executable], timeout, Adapter())
    assert caught.value.code == "invalid_timeout"


@pytest.mark.parametrize(
    "source",
    [
        "print('SAT'); raise SystemExit(3)",
        "import os, signal; print('SAT', flush=True); os.kill(os.getpid(), signal.SIGKILL)",
        "",
        "print('perhaps')",
        "print('SAT UNSAT')",
        r"import sys; sys.stdout.buffer.write(b'SAT\xff')",
    ],
    ids=["exit-3", "killed", "silent", "garbage", "two-verdicts", "not-utf-8"],
)
def test_bad_exit_or_output_is_an_error(decide: Decide, source: str) -> None:
    assert decide(source).verdict == ERROR


@pytest.mark.parametrize(
    "adapter",
    [
        Adapter(serialize=lambda claim: 1 // 0),
        Adapter(serialize=lambda claim: None),
        Adapter(serialize=lambda claim: "\ud800"),
        Adapter(parse=lambda stdout: 1 // 0),
        Adapter(parse=lambda stdout: "SAT"),
        Adapter(parse=lambda stdout: None),
        Adapter(parse=lambda stdout: True),
    ],
    ids=["serialize-raises", "no-text", "surrogate", "parse-raises", "plain-string", "none", "bool"],
)
def test_faulty_adapter_is_an_error(decide: Decide, adapter: Adapter) -> None:
    assert decide("print('SAT')", adapter=adapter).verdict == ERROR


def test_output_limit(decide: Decide) -> None:
    lenient = Adapter(parse=lambda stdout: SAT)
    exact = "import sys; sys.stdout.write('x' * (1 << 20))"
    assert decide(exact, adapter=lenient).verdict == SAT
    assert decide(exact.replace("20)", "20) + 'x'"), adapter=lenient).verdict == ERROR
    # Endless output must be cut off by size, long before the timeout.
    assert decide("while True: print('SAT' * 9999)", adapter=lenient).verdict == ERROR
    assert len(lenient.outputs) == 1


def test_large_payload_that_is_never_read_does_not_block(decide: Decide) -> None:
    assert decide("print('SAT')", {"padding": "x" * 2_000_000}).verdict == SAT


def alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


@pytest.mark.parametrize(
    "ending",
    [
        "time.sleep(60)",
        "os.close(1); time.sleep(60)",
    ],
    ids=["hangs", "closes-stdout"],
)
def test_timeout_kills_the_whole_process_group(decide: Decide, tmp_path: Path, ending: str) -> None:
    pids = tmp_path / "pids"
    source = f"""
import os, sys, time
child = os.fork()
if child:
    with open({str(pids)!r}, "w") as file:
        file.write(f"{{os.getpid()}} {{child}}")
{ending}
"""
    processes: list[int] = []
    try:
        started = time.monotonic()
        assert decide(source, timeout=0.8).verdict == TIMEOUT
        assert time.monotonic() - started < 10
        processes = [int(pid) for pid in pids.read_text(encoding="utf-8").split()]
        assert len(processes) == 2
        deadline = time.monotonic() + 5  # init reaps the orphan a moment later
        while any(map(alive, processes)) and time.monotonic() < deadline:
            time.sleep(0.01)
        assert not any(map(alive, processes))
    finally:
        if not processes and pids.exists():
            processes = [int(pid) for pid in pids.read_text(encoding="utf-8").split()]
        for pid in processes:
            if alive(pid):
                os.kill(pid, signal.SIGKILL)


@pytest.mark.parametrize("keeps_stdout", [True, False])
def test_leader_exit_cleans_up_descendant(decide: Decide, tmp_path: Path, keeps_stdout: bool) -> None:
    pids = tmp_path / "child"
    source = f"""
import os, time
child = os.fork()
if child:
    with open({str(pids)!r}, "w") as file:
        file.write(str(child))
    print("SAT", flush=True)
    os._exit(0)
if not {keeps_stdout!r}:
    os.close(1)
time.sleep(60)
"""
    child = None
    try:
        started = time.monotonic()
        assert decide(source, timeout=5).verdict == SAT
        assert time.monotonic() - started < 4
        child = int(pids.read_text(encoding="utf-8"))
        deadline = time.monotonic() + 5
        while alive(child) and time.monotonic() < deadline:
            time.sleep(0.01)
        assert not alive(child)
    finally:
        if child is None and pids.exists():
            child = int(pids.read_text(encoding="utf-8"))
        if child is not None and alive(child):
            os.kill(child, signal.SIGKILL)


def test_shell_metacharacters_stay_literal(
    decide: Decide, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workdir = tmp_path / "work"
    workdir.mkdir()
    monkeypatch.chdir(workdir)
    hostile = "$(touch made) `touch made`; touch made | cat > made && echo $HOME * ~ 'x' \"y\" \\ \n#"
    echo = "import json, sys; print(json.dumps([sys.argv[1:], sys.stdin.read()]))"
    adapter = Adapter(serialize=lambda claim: claim["text"], parse=lambda stdout: SAT)
    assert decide(echo, {"text": hostile}, hostile, "", adapter=adapter).verdict == SAT
    assert json.loads(adapter.outputs[0]) == [[hostile, ""], hostile]
    assert list(workdir.iterdir()) == []


def test_parent_secrets_do_not_reach_the_child(decide: Decide, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("WIDGETS_TOKEN", SECRET)
    adapter = Adapter(parse=lambda stdout: SAT)
    source = "import json, os; print(json.dumps(dict(os.environ)))"
    assert decide(source, adapter=adapter).verdict == SAT
    seen = json.loads(adapter.outputs[0])
    assert seen["PATH"] == os.environ["PATH"]
    assert "WIDGETS_TOKEN" not in seen
    assert SECRET not in adapter.outputs[0]


@pytest.mark.parametrize(("status", "expected"), [(0, SAT), (1, ERROR)])
def test_stderr_does_not_reach_the_result(
    decide: Decide, capfd: pytest.CaptureFixture[str], status: int, expected: Verdict
) -> None:
    adapter = Adapter()
    source = f"import sys; print('SAT'); print('{SECRET}', file=sys.stderr); sys.exit({status})"
    result = decide(source, adapter=adapter)
    assert result.verdict == expected
    assert SECRET not in repr(result)
    assert SECRET not in "".join(adapter.outputs)
    assert capfd.readouterr() == ("", "")


def test_failure_details_do_not_quote_output_or_adapter_messages(decide: Decide) -> None:
    def refuse(text: Any) -> Any:
        raise ValueError(SECRET)

    results = [
        decide(f"print('{SECRET}')"),
        decide(f"print('{SECRET}'); raise SystemExit(1)"),
        decide("print('SAT')", adapter=Adapter(parse=refuse)),
        decide("print('SAT')", adapter=Adapter(serialize=refuse)),
    ]
    assert [result.verdict for result in results] == [ERROR] * 4
    assert SECRET not in repr(results)


ORDER = [SAT, UNSAT, UNKNOWN, TIMEOUT, ERROR, UNAVAILABLE]
PAIRS = {
    SAT: [SAT, ERROR, UNKNOWN, TIMEOUT, ERROR, UNAVAILABLE],
    UNSAT: [ERROR, UNSAT, UNKNOWN, TIMEOUT, ERROR, UNAVAILABLE],
    UNKNOWN: [UNKNOWN, UNKNOWN, UNKNOWN, TIMEOUT, ERROR, UNKNOWN],
    TIMEOUT: [TIMEOUT, TIMEOUT, TIMEOUT, TIMEOUT, ERROR, TIMEOUT],
    ERROR: [ERROR] * 6,
    UNAVAILABLE: [UNAVAILABLE, UNAVAILABLE, UNKNOWN, TIMEOUT, ERROR, UNAVAILABLE],
}


@pytest.mark.parametrize("first", ORDER)
def test_agreement_of_one_and_two_methods(first: Verdict) -> None:
    assert check_agreement({"only": first}) is first
    assert [check_agreement({"a": first, "b": second}) for second in ORDER] == PAIRS[first]


@pytest.mark.parametrize(
    ("verdicts", "expected"),
    [
        ([], ERROR),
        ([SAT, SAT, SAT], SAT),
        ([UNSAT, UNSAT, UNSAT], UNSAT),
        ([SAT, SAT, UNSAT], ERROR),
        ([SAT, TIMEOUT, UNSAT], ERROR),  # a disagreement is not hidden by an undecided method
        ([UNAVAILABLE, SAT, UNKNOWN], UNKNOWN),
        ([UNAVAILABLE, UNKNOWN, TIMEOUT, SAT], TIMEOUT),
        ([UNAVAILABLE, UNKNOWN, TIMEOUT, SAT, ERROR], ERROR),
        ([SAT, "maybe"], ERROR),
        ([SAT, "sat"], ERROR),
        ([SAT, None], ERROR),
        ([SAT, True], ERROR),
        ([SAT, SolverResult(SAT)], ERROR),
        ([SAT, 1], ERROR),
        ([SAT, []], ERROR),  # unhashable
        ([SAT, {"verdict": "SAT"}], ERROR),
    ],
)
def test_agreement_of_several_methods(verdicts: list[Any], expected: Verdict) -> None:
    named = {f"method-{index}": verdict for index, verdict in enumerate(verdicts)}
    assert check_agreement(named) is expected


def test_sigint_during_popen_return_reaps_and_unregisters(monkeypatch: pytest.MonkeyPatch) -> None:
    import subprocess

    from bettong import leanbridge

    real_popen = subprocess.Popen
    started = []

    class InterruptingPopen(real_popen):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            started.append(self)
            os.kill(os.getpid(), signal.SIGINT)

    def custom_handler(signum, frame):
        raise KeyboardInterrupt

    original = signal.signal(signal.SIGINT, custom_handler)
    monkeypatch.setattr(leanbridge.subprocess, "Popen", InterruptingPopen)
    try:
        with pytest.raises(KeyboardInterrupt):
            leanbridge._run([sys.executable, "-c", "import time; time.sleep(60)"], 10, b"")
        assert signal.getsignal(signal.SIGINT) is custom_handler
        assert len(started) == 1
        process = started[0]
        assert process.returncode is not None
        assert process.stdout is not None and process.stdout.closed
        assert process not in leanbridge._running
        with pytest.raises(ProcessLookupError):
            os.killpg(process.pid, 0)
    finally:
        signal.signal(signal.SIGINT, original)
        for process in started:
            if process.returncode is None:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                process.wait(timeout=5)
            if process.stdout is not None:
                process.stdout.close()


def test_external_checker_inherits_the_original_sigint_mask() -> None:
    from bettong import leanbridge

    blocked = signal.SIGINT in signal.pthread_sigmask(signal.SIG_BLOCK, set())
    script = "import signal; print(signal.SIGINT in signal.pthread_sigmask(signal.SIG_BLOCK, set()))"
    assert leanbridge._run([sys.executable, "-c", script], 5, b"") == (0, f"{blocked}\n".encode())


def test_launch_failure_restores_sigint_and_preserves_ignored_signal() -> None:
    from bettong import leanbridge

    original = signal.getsignal(signal.SIGINT)
    try:
        for handler in (signal.default_int_handler, signal.SIG_IGN):
            signal.signal(signal.SIGINT, handler)
            with pytest.raises(PreconditionError) as error:
                leanbridge._run(["/no/such/checker"], 5, b"")
            assert error.value.code == "redecider_missing"
            assert signal.getsignal(signal.SIGINT) is handler
    finally:
        signal.signal(signal.SIGINT, original)
