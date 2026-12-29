"""The runner of a second reader and the comparison with what it wrote.

The second readers are small Python scripts in a folder under tmp_path, run by this interpreter. None writes much,
and one that hangs ends by itself after a minute.
"""

import hashlib
import json
import os
import random
import re
import signal
import sys
import time
import traceback
import tracemalloc
import unicodedata
from collections import Counter
from collections.abc import Iterable, Iterator
from pathlib import Path
from typing import Any

import pytest

from bettong import second, store
from bettong.errors import BettongError, BlockedError, ValidationError
from bettong.solver import Verdict
from bettong.store import Store, _remove_tree, sort_key

TABLES = [
    {"id": "days", "fields": [{"id": "mean"}, {"id": "note"}]},
    {"id": "tops", "fields": [{"id": "peak"}]},
]
CLAIMS = [{"id": "mean", "check": "lab"}, {"id": "peak", "check": "lab"}, {"id": "line", "check": "linear"}]
RAW = b"widget,mean\nw1,1.5\n"
SHA = hashlib.sha256(RAW).hexdigest()
ENTRY = {
    "id": "records",
    "sha256": SHA,
    "url": "https://widgets.example/records.csv",
    "media_type": "text/csv",
}
MARK = "zq9marker"

# Every script gets these. argv[1] is a path of the test's own, argv[-1] is job.json.
PREAMBLE = """
import json, os, signal, subprocess, sys, time
with open(sys.argv[-1], encoding="utf-8") as handle:
    job = json.load(handle)

def record(**found):
    with open(sys.argv[1], "w", encoding="utf-8") as handle:
        json.dump(found, handle)

def write(data=b'{"pairs": ["mean", ["u"]]}\\n{"verdicts": ["mean", {"u": "SAT"}]}\\n'):
    with open(job["output"], "wb") as handle:
        handle.write(data)

def sleeper():
    command = [sys.executable, "-S", "-c", "import time; time.sleep(60)"]
    return subprocess.Popen(command).pid
"""
REPLAY = "write(open(sys.argv[1], 'rb').read())"


def rows(unit: str, table: str, *values: dict[str, Any], source: str = SHA) -> str:
    return json.dumps({"rows": [unit, table, source, list(values)]})


def pairs(claim: str, *units: str) -> str:
    return json.dumps({"pairs": [claim, list(units)]})


def verdicts(claim: str, words: dict[str, str]) -> str:
    return json.dumps({"verdicts": [claim, words]})


def day(mean: Any, note: Any = "") -> dict[str, Any]:
    return {"mean": mean, "note": note}


def ours_day(unit: str, mean: str, note: str = "") -> tuple[str, str, str, dict[str, str]]:
    return (unit, "days", SHA, day(mean, note))


GOOD = [pairs("mean", "u1", "u2"), verdicts("mean", {"u1": "SAT", "u2": "UNSAT"})]


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def gone(pid: int) -> bool:
    for _ in range(300):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        time.sleep(0.01)
    return False


class Bench:
    def __init__(self, root: Path, opened: Store) -> None:
        self.folder = root / "contract"
        self.folder.mkdir()
        self.private = opened.root / "scratch"  # where the program's folder is made
        self.record = root / "record.json"
        self.store = opened
        assert opened.ingest_stream([RAW]) == (SHA, len(RAW))

    def put(self, name: str, text: str) -> dict[str, str]:
        path = self.folder / name
        path.parent.mkdir(exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return {"path": name, "sha256": digest(path)}

    def script(self, body: str) -> list[dict[str, str]]:
        return [self.put("reader.py", PREAMBLE + body)]

    def run(
        self,
        body: str = "write()",
        *,
        files: list[dict[str, str]] | None = None,
        command: list[str] | None = None,
        timeout: float = 30,
        sources: list[dict[str, Any]] | None = None,
        verdicts: bool = True,
    ) -> second.Second:
        files = self.script(body) if files is None else files
        command = command or [sys.executable, "-S", "reader.py", str(self.record)]
        sources = [ENTRY] if sources is None else sources
        return second.run_second(
            self.folder, files, command, timeout, sources, TABLES, CLAIMS, self.store, verdicts=verdicts
        )

    def reading(self, lines: Iterable[str | bytes], end: bytes = b"\n") -> second.Second:
        """Run a reader that writes exactly these lines."""
        data = b"\n".join(line.encode() if isinstance(line, str) else line for line in lines)
        self.record.write_bytes(data + end if data else b"")
        return self.run(REPLAY)

    def found(self) -> dict[str, Any]:
        return json.loads(self.record.read_text(encoding="utf-8"))

    def left(self) -> list[Path]:
        return list(self.private.iterdir())


@pytest.fixture
def bench(tmp_path: Path) -> Iterator[Bench]:
    with Store(tmp_path / "root") as opened:
        made = Bench(tmp_path, opened)
        yield made
    assert made.left() == []


def refused(kind: type[BettongError], code: str, call: Any) -> BettongError:
    with pytest.raises(kind) as caught:
        call()
    assert caught.value.code == code
    return caught.value


def test_unlisted_executable_is_rechecked_before_output(
    bench: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    executable = bench.folder / "executable"
    executable.write_bytes(b"before")
    files = bench.script("write()")

    def change(*args: Any, **kwargs: Any) -> None:
        executable.write_bytes(b"after")

    monkeypatch.setattr(second, "_run", change)
    refused(ValidationError, "command_changed", lambda: bench.run(files=files, command=[str(executable)]))


# program_sha256


@pytest.fixture
def program(tmp_path: Path) -> tuple[Path, list[dict[str, str]]]:
    folder = tmp_path / "contract"
    (folder / "lib").mkdir(parents=True)
    listed = []
    for name in ("reader.py", "lib/helper.py"):
        (folder / name).write_text(f"# {name}\n", encoding="utf-8")
        listed.append({"path": name, "sha256": digest(folder / name)})
    return folder, listed


def test_one_list_has_one_digest(program: tuple[Path, list[dict[str, str]]]) -> None:
    folder, files = program
    first = second.program_sha256(folder, files)
    assert re.fullmatch("[0-9a-f]{64}", first)
    assert second.program_sha256(folder, files[::-1]) == first
    assert second.program_sha256(folder, files[:1]) != first
    (folder / "reader.py").write_text("# changed\n", encoding="utf-8")
    files[0]["sha256"] = digest(folder / "reader.py")
    assert second.program_sha256(folder, files) != first


@pytest.mark.parametrize("change", ["changed", "absent", "folder", "link", "linked folder", "fifo"])
def test_a_file_that_is_not_the_listed_one(program: tuple[Path, list[dict[str, str]]], change: str) -> None:
    folder, files = program
    target = folder / "lib" / "helper.py"
    if change == "changed":
        target.write_text("# other\n", encoding="utf-8")
    elif change == "linked folder":  # the same bytes, reached through a link
        (folder / "lib").rename(folder / "real")
        (folder / "lib").symlink_to(folder / "real")
    else:
        target.rename(folder / "lib" / "kept.py")
        if change == "folder":
            target.mkdir()
        elif change == "link":
            target.symlink_to(folder / "lib" / "kept.py")
        elif change == "fifo":
            os.mkfifo(target)
    error = refused(ValidationError, "second_reader_changed", lambda: second.program_sha256(folder, files))
    assert "lib/helper.py" in str(error)


UP = "." * 2
HASH = "0" * 64


@pytest.mark.parametrize(
    "path",
    [
        "",
        ".",
        UP,
        "/reader.py",
        "lib//helper.py",
        "lib/",
        "./reader.py",
        "lib/./helper.py",
        f"{UP}/contract/reader.py",
        f"lib/{UP}/reader.py",
    ],
)
def test_a_path_that_is_not_plain(program: tuple[Path, list[dict[str, str]]], path: str) -> None:
    folder, files = program
    listed = [{"path": path, "sha256": files[0]["sha256"]}]
    refused(ValidationError, "contract_invalid", lambda: second.program_sha256(folder, listed))


def test_an_absolute_path_is_refused_even_when_it_is_the_file(program: tuple[Path, list]) -> None:
    folder, files = program
    listed = [{**files[0], "path": str(folder / "reader.py")}]
    refused(ValidationError, "contract_invalid", lambda: second.program_sha256(folder, listed))


@pytest.mark.parametrize(
    "files",
    [
        [],
        "reader.py",
        ["reader.py"],
        [{"path": "reader.py"}],
        [{"sha256": HASH}],
        [{"path": "reader.py", "sha256": HASH, "mode": "755"}],
        [{"path": 1, "sha256": HASH}],
        [{"path": "reader.py", "sha256": None}],
    ],
)
def test_a_list_of_another_shape(program: tuple[Path, list], files: Any) -> None:
    refused(ValidationError, "contract_invalid", lambda: second.program_sha256(program[0], files))


@pytest.mark.parametrize(
    ("one", "other"),
    [
        ("reader.py", "reader.py"),
        ("reader.py", "READER.py"),
        ("lib/helper.py", "Lib/helper.py"),
        ("\u00e9.py", unicodedata.normalize("NFD", "\u00e9.py")),
    ],
)
def test_no_path_twice(tmp_path: Path, one: str, other: str) -> None:
    (tmp_path / one).parent.mkdir(exist_ok=True)
    (tmp_path / one).write_text("# one\n", encoding="utf-8")
    listed = [{"path": name, "sha256": digest(tmp_path / one)} for name in (one, other)]
    refused(ValidationError, "contract_invalid", lambda: second.program_sha256(tmp_path, listed))


# What the program gets

LOOK = """
try:
    typed = os.read(0, 100).decode()
except OSError:
    typed = ""
seen = []
for entry in job["sources"]:
    path = entry["path"]
    status = os.stat(path)
    with open(path, "rb") as handle:
        data = handle.read()
    seen.append({"path": os.path.abspath(path), "mode": status.st_mode, "links": status.st_nlink,
                 "inode": status.st_ino, "data": data.decode()})
with open("lib/helper.py", encoding="utf-8") as handle:
    helper = handle.read()
record(job=job, argv=sys.argv, jobfile=sys.argv[-1], env=dict(os.environ), typed=typed, cwd=os.getcwd(),
       sources=seen, helper=helper, beside=sorted(os.listdir(".")))
write()
"""


@pytest.fixture
def typed_input() -> Iterator[None]:
    """Give this process input to inherit, so that a program that does inherit it would see it."""
    saved = os.dup(0)
    reading, writing = os.pipe()
    os.write(writing, b"typed by the parent")
    os.close(writing)
    os.dup2(reading, 0)
    os.close(reading)
    yield
    os.dup2(saved, 0)
    os.close(saved)


def test_what_the_program_gets(bench: Bench, monkeypatch: pytest.MonkeyPatch, typed_input: None) -> None:
    monkeypatch.setenv("BETTONG_MARKER", "not for the program")
    helper = bench.put("lib/helper.py", "WORD = 'helper'\n")
    bench.put("unlisted.py", "# not part of the program\n")
    files = [*bench.script("from lib.helper import WORD\n" + LOOK), helper]
    command = [sys.executable, "-S", "reader.py", str(bench.record), "lib/helper.py", "--a b;c", "reader.pyc"]
    result = bench.run(files=files, command=command)
    found = bench.found()

    assert set(found["job"]) == {"sources", "tables", "claims", "output", "verdicts"}
    assert found["job"]["verdicts"] is True
    assert found["job"]["tables"] == TABLES
    assert found["job"]["claims"] == CLAIMS
    (entry,) = found["job"]["sources"]
    assert entry == {**ENTRY, "path": entry["path"]}

    copy = Path(found["cwd"])
    assert copy != bench.folder.resolve()
    assert copy.is_relative_to(bench.private.resolve())
    assert found["argv"][0] == str(copy / "reader.py")
    assert found["argv"][2:-1] == [str(copy / "lib" / "helper.py"), "--a b;c", "reader.pyc"]
    assert Path(found["jobfile"]).name == "job.json"
    assert set(found["beside"]) - {"__pycache__"} == {"reader.py", "lib"}  # not the unlisted file
    assert found["helper"] == "WORD = 'helper'\n"

    env = found["env"]
    assert set(env) - {"LC_CTYPE", "__CF_USER_TEXT_ENCODING"} == {"PATH", "HOME", "TMPDIR", "LANG"}
    assert (env["LANG"], env["PATH"]) == ("C.UTF-8", os.environ["PATH"])
    assert env["HOME"] == env["TMPDIR"] != os.environ.get("HOME")
    assert copy.is_relative_to(Path(env["HOME"]).resolve())
    assert found["typed"] == ""

    (source,) = found["sources"]
    assert Path(source["path"]).parts[-2:] == ("sources", SHA)
    assert source["data"] == RAW.decode()
    assert source["mode"] & 0o222 == 0
    assert source["links"] == 1
    assert source["inode"] != bench.store.raw_path(SHA).stat().st_ino
    assert result.program_sha256 == second.program_sha256(bench.folder, files)
    assert result.pairs["mean"] == 1


def test_writing_into_a_source_leaves_the_store_alone(bench: Bench) -> None:
    bench.run("""
path = job["sources"][0]["path"]
os.chmod(path, 0o600)
with open(path, "wb") as handle:
    handle.write(b"tampered")
write()
""")
    assert bench.store.raw_path(SHA).read_bytes() == RAW  # raw_path re-hashes


def test_two_entries_with_the_same_bytes(bench: Bench) -> None:
    bench.run(
        "record(ids=[e['id'] for e in job['sources']], read=[open(e['path']).read() for e in job['sources']])\n"
        "write()",
        sources=[ENTRY, {**ENTRY, "id": "again"}],
    )
    assert bench.found() == {"ids": ["records", "again"], "read": [RAW.decode()] * 2}


def test_a_changed_source_is_not_handed_over(bench: Bench) -> None:
    held = bench.store.raw_path(SHA)
    held.chmod(0o600)
    held.write_bytes(b"other bytes")
    refused(ValidationError, "object_corrupt", lambda: bench.run("record()\nwrite()"))
    assert not bench.record.exists()


def test_a_listed_program_is_started_as_the_first_word(bench: Bench) -> None:
    body = bench.script("record(argv=sys.argv)\nwrite()")
    start = bench.put("start.sh", f"#!/bin/sh\nexec '{sys.executable}' -S reader.py \"$@\"\n")
    (bench.folder / "start.sh").chmod(0o755)
    bench.run(files=[*body, start], command=["start.sh", str(bench.record)])
    assert bench.found()["argv"][-1].endswith("job.json")


def test_the_first_word_is_looked_up_on_the_callers_path(
    bench: Bench, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tools = tmp_path / "tools"
    tools.mkdir()
    tool = tools / "widget-reader"
    tool.write_text(f"#!/bin/sh\nexec '{sys.executable}' -S \"$@\"\n", encoding="utf-8")
    tool.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tools}{os.pathsep}{os.environ['PATH']}")
    bench.run(command=["widget-reader", "reader.py", str(bench.record)])


def test_a_source_is_hashed_as_it_is_copied(
    bench: Bench, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "other").write_bytes(b"other bytes")
    monkeypatch.setattr(
        bench.store, "raw_path", lambda sha256: tmp_path / "other"
    )  # changed after the store looked
    refused(ValidationError, "object_corrupt", lambda: bench.run("record()\nwrite()"))
    assert not bench.record.exists()


@pytest.mark.parametrize("when", ["before the run", "after the check"])
def test_a_changed_program_never_runs(bench: Bench, monkeypatch: pytest.MonkeyPatch, when: str) -> None:
    files = bench.script("record()\nwrite()")

    def change() -> None:
        (bench.folder / "reader.py").write_text(PREAMBLE + "record()\nwrite()\n# other", encoding="utf-8")

    if when == "before the run":
        change()
    else:
        check = second.program_sha256

        def then_change(folder: Path, listed: Any) -> str:
            found = check(folder, listed)
            change()
            return found

        monkeypatch.setattr(second, "program_sha256", then_change)
    refused(ValidationError, "second_reader_changed", lambda: bench.run(files=files))
    assert not bench.record.exists()


# Failures


@pytest.mark.parametrize("word", ["widget-reader-that-is-nowhere", "absolute"])
def test_a_program_that_is_not_there(bench: Bench, word: str) -> None:
    first = str(bench.folder / "nowhere") if word == "absolute" else word
    refused(BlockedError, "second_reader_missing", lambda: bench.run(command=[first, "reader.py"]))


@pytest.mark.parametrize(
    ("body", "named"),
    [
        ("write()\nsys.exit(3)", r"\b3\b"),
        ("write()\nos.kill(os.getpid(), signal.SIGKILL)", r"\b9\b|SIGKILL"),
        ("os.kill(os.getpid(), signal.SIGTERM)", r"\b15\b|SIGTERM"),
    ],
)
def test_a_program_that_fails(bench: Bench, body: str, named: str) -> None:
    error = refused(BlockedError, "second_reader_failed", lambda: bench.run(body))
    assert re.search(named, str(error))
    assert bench.left() == []


def test_the_error_text_goes_to_standard_error_only(bench: Bench, capfd: pytest.CaptureFixture[str]) -> None:
    body = f"""
print("{MARK}-on-standard-output", flush=True)
for n in range(1, 31):
    print(f"{MARK} line-{{n:02d}}", file=sys.stderr)
sys.stderr.write("bell\\x07 colour\\x1b[31m nul\\x00 back\\x08 end\\r\\n")
sys.exit(3)
"""
    error = refused(BlockedError, "second_reader_failed", lambda: bench.run(body))
    out, err = capfd.readouterr()
    assert out == ""
    assert f"{MARK}-on-standard-output" not in err
    # The last 20 lines: 12 to 30, and the one with the control characters.
    assert re.findall(r"line-(\d\d)", err) == [f"{n:02d}" for n in range(12, 31)]
    assert "bell" in err and "colour" in err and "end" in err
    assert [c for c in err if c != "\n" and unicodedata.category(c) == "Cc"] == []
    told = "".join(traceback.format_exception(error)) + repr(error) + error.next_action
    assert MARK not in told and "line-30" not in told


def test_only_the_end_of_a_long_error_text_is_kept(
    bench: Bench, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(second, "_KEPT_ERROR_BYTES", 200)
    body = "sys.stderr.write('first-word ' + 'x' * 50_000 + ' last-word'); sys.exit(1)"
    refused(BlockedError, "second_reader_failed", lambda: bench.run(body))
    err = capfd.readouterr().err
    assert "last-word" in err and "first-word" not in err
    assert len(err) < 600


HANGS = {
    "ignores SIGTERM": "signal.signal(signal.SIGTERM, signal.SIG_IGN)\nrecord(pids=[os.getpid()])\ntime.sleep(60)",
    "has a child": "record(pids=[os.getpid(), sleeper()])\ntime.sleep(60)",
    "closed its streams": "record(pids=[os.getpid()])\nos.close(1)\nos.close(2)\ntime.sleep(60)",
}


@pytest.mark.parametrize("how", HANGS)
def test_a_program_that_hangs_is_killed_at_the_timeout(bench: Bench, how: str) -> None:
    started = time.monotonic()
    refused(BlockedError, "second_reader_timeout", lambda: bench.run(HANGS[how], timeout=1))
    assert time.monotonic() - started < 15
    assert all(gone(pid) for pid in bench.found()["pids"])
    assert bench.left() == []


@pytest.mark.parametrize("status", [0, 3])
def test_a_child_that_keeps_running_is_killed(bench: Bench, status: int) -> None:
    body = f"record(pids=[os.getpid(), sleeper()])\nwrite()\nsys.exit({status})"
    started = time.monotonic()
    if status:
        refused(BlockedError, "second_reader_failed", lambda: bench.run(body))
    else:
        assert bench.run(body).pairs["mean"] == 1
    assert time.monotonic() - started < 15
    assert all(gone(pid) for pid in bench.found()["pids"])


def test_ctrl_c_in_the_parent_kills_the_program(bench: Bench) -> None:
    body = f"""
record(pids=[os.getpid(), sleeper()])
if os.getppid() == {os.getpid()}:
    os.kill(os.getppid(), signal.SIGINT)
time.sleep(60)
"""
    before = signal.signal(signal.SIGINT, signal.default_int_handler)
    try:
        started = time.monotonic()
        with pytest.raises(KeyboardInterrupt):
            bench.run(body, timeout=20)
    finally:
        signal.signal(signal.SIGINT, before)
    assert time.monotonic() - started < 15
    assert all(gone(pid) for pid in bench.found()["pids"])
    assert bench.left() == []


# Removing the private folder


def test_removal_copes_with_taken_permissions_and_never_follows_links(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "kept").write_text("kept", encoding="utf-8")
    root = tmp_path / "root"
    locked = root / "program" / "locked"
    locked.mkdir(parents=True)
    (locked / "file").write_text("x", encoding="utf-8")
    (root / "program" / "to-outside").symlink_to(outside)
    (root / "program" / "to-file").symlink_to(outside / "kept")
    locked.chmod(0o500)
    root.chmod(0o500)
    mode = outside.stat().st_mode
    _remove_tree(root)
    assert not root.exists()
    assert (outside / "kept").read_text(encoding="utf-8") == "kept"
    assert outside.stat().st_mode == mode


def test_removal_of_a_link_leaves_its_target(tmp_path: Path) -> None:
    (tmp_path / "outside").mkdir()
    (tmp_path / "outside" / "kept").write_text("kept", encoding="utf-8")
    (tmp_path / "root").symlink_to(tmp_path / "outside")
    _remove_tree(tmp_path / "root")
    assert not (tmp_path / "root").is_symlink()
    assert (tmp_path / "outside" / "kept").read_text(encoding="utf-8") == "kept"


# The form of the output


def test_a_good_output(bench: Bench) -> None:
    result = bench.reading(
        [
            verdicts("peak", {"u1": "UNAVAILABLE"}),  # before its pair: any order
            rows("u1", "days", day("1"), day("1")),
            rows("u2", "tops", {"peak": "7"}),
            pairs("mean", "u2"),
            verdicts("mean", {"u1": "UNKNOWN"}),
            pairs("peak", "u1"),
            rows("u1", "days", day("2")),
            pairs("mean", "u1"),
            verdicts("mean", {"u2": "UNSAT"}),
            pairs("line", "u1", "u2"),  # declared: no verdict
        ],
        end=b"",
    )
    assert result.rows == {"days": 3, "tops": 1}
    assert result.pairs == {"mean": 2, "peak": 1, "line": 2}


BAD = {
    "not JSON": f"{MARK} {{",
    "blank": "",
    "a list": json.dumps([MARK]),
    "a string": json.dumps(MARK),
    "an empty object": "{}",
    "an unknown kind": json.dumps({MARK: []}),
    "two kinds": json.dumps({"pairs": ["line", [MARK]], "rows": [MARK, "tops", SHA, []]}),
    "a fourth kind beside": json.dumps({"pairs": ["line", [MARK]], MARK: 1}),
    "rows not a list": json.dumps({"rows": {MARK: 1}}),
    "rows of three": json.dumps({"rows": [MARK, "tops", SHA]}),
    "rows of five": json.dumps({"rows": [MARK, "tops", SHA, [], MARK]}),
    "a unit that is a number": json.dumps({"rows": [7, "tops", SHA, [{"peak": MARK}]]}),
    "an empty unit": rows("", "tops", {"peak": MARK}),
    "a lone surrogate": rows("\ud800", "tops", {"peak": MARK}),
    "an unknown table": rows("u1", MARK, {"peak": "1"}),
    "a table that is a list": json.dumps({"rows": [MARK, ["tops"], SHA, []]}),
    "an unknown source": rows("u1", "tops", {"peak": MARK}, source="1" * 64),
    "values not a list": json.dumps({"rows": [MARK, "tops", SHA, {"peak": "1"}]}),
    "a row that is a list": json.dumps({"rows": [MARK, "tops", SHA, [["1"]]]}),
    "a field missing": rows("u1", "days", {"mean": MARK}),
    "an unknown field": rows("u1", "tops", {MARK: "1"}),
    "a field too many": rows("u1", "tops", {"peak": "1", MARK: "1"}),
    "a number": rows("u1", "tops", {"peak": 918273}),
    "a null": rows("u1", "days", day(MARK, None)),
    "a name twice in a row": f'{{"rows": ["u1", "tops", "{SHA}", [{{"peak": "1", "peak": "{MARK}"}}]]}}',
    "a kind twice": f'{{"pairs": ["line", ["{MARK}"]], "pairs": ["line", ["b"]]}}',
    "a verdict twice in a line": f'{{"verdicts": ["mean", {{"{MARK}": "SAT", "{MARK}": "SAT"}}]}}',
    "not UTF-8": b'{"pairs": ["line", ["' + MARK.encode() + b'\xff"]]}',
    "pairs of an unknown claim": pairs(MARK, "u1"),
    "pairs not a list": json.dumps({"pairs": ["line", MARK]}),
    "pairs of three": json.dumps({"pairs": ["line", [MARK], 1]}),
    "a pair that is no text": json.dumps({"pairs": ["line", [MARK, 4]]}),
    "a pair twice in a line": pairs("line", MARK, MARK),
    "a pair twice": pairs("mean", "u1"),
    "verdicts of an unknown claim": verdicts(MARK, {"u1": "SAT"}),
    "verdicts of a declared claim": verdicts("line", {MARK: "SAT"}),
    "no verdicts for a declared claim": verdicts("line", {}),
    "verdicts not an object": json.dumps({"verdicts": ["mean", [MARK]]}),
    "a verdict of no pair": verdicts("mean", {MARK: "SAT"}),
    "a second verdict": verdicts("mean", {"u1": "SAT"}),
    "a timeout": verdicts("peak", {MARK: "TIMEOUT"}),
    "a word in small letters": verdicts("peak", {MARK: "sat"}),
    "a verdict that is a list": json.dumps({"verdicts": ["peak", {MARK: ["SAT"]}]}),
}


@pytest.mark.parametrize("fault", BAD)
def test_a_line_of_another_form(bench: Bench, fault: str) -> None:
    error = refused(ValidationError, "second_reader_invalid", lambda: bench.reading([*GOOD, BAD[fault]]))
    assert re.search(r"\bline 3\b", str(error)), str(error)
    told = str(error) + error.next_action
    assert MARK not in told and "918273" not in told


def test_a_declared_claim_takes_no_verdict_even_for_its_own_pair(bench: Bench) -> None:
    lines = [*GOOD, pairs("line", MARK), verdicts("line", {MARK: "SAT"})]
    error = refused(ValidationError, "second_reader_invalid", lambda: bench.reading(lines))
    assert re.search(r"\bline 4\b", str(error)) and MARK not in str(error)


@pytest.mark.parametrize(
    "lines",
    [
        [],
        [rows(MARK, "tops", {"peak": "1"})],
        [pairs("mean", MARK)],
        [pairs("mean", MARK, "u2"), verdicts("mean", {MARK: "SAT"})],
        [pairs("mean", "u1"), pairs("peak", MARK), verdicts("mean", {"u1": "SAT"})],
    ],
    ids=["empty", "no pairs", "no verdicts", "a pair without one", "a claim without any"],
)
def test_a_missing_kind(bench: Bench, lines: list[str]) -> None:
    error = refused(ValidationError, "second_reader_invalid", lambda: bench.reading(lines))
    assert MARK not in str(error)


@pytest.mark.parametrize("place", ["nothing", "a link", "a folder"])
def test_no_output_file(bench: Bench, tmp_path: Path, place: str) -> None:
    good = tmp_path / "good.jsonl"
    good.write_text("\n".join(GOOD) + "\n", encoding="utf-8")
    body = {
        "nothing": "pass",
        "a link": f"os.symlink({str(good)!r}, job['output'])",
        "a folder": "os.mkdir(job['output'])",
    }[place]
    refused(ValidationError, "second_reader_invalid", lambda: bench.run(body))


def test_the_limit_of_a_line(bench: Bench, monkeypatch: pytest.MonkeyPatch) -> None:
    long = rows("u" * 500, "tops", {"peak": "1"})
    monkeypatch.setattr(second, "MAX_LINE_BYTES", len(long) + 1)
    assert bench.reading([*GOOD, long]).rows["tops"] == 1
    monkeypatch.setattr(second, "MAX_LINE_BYTES", len(long) - 1)
    for end in (b"\n", b""):
        error = refused(
            ValidationError, "second_reader_invalid", lambda end=end: bench.reading([*GOOD, long], end)
        )
        assert re.search(r"\bline 3\b", str(error))


def test_the_limit_of_the_output(bench: Bench, monkeypatch: pytest.MonkeyPatch) -> None:
    size = len("\n".join(GOOD)) + 1
    monkeypatch.setattr(second, "MAX_OUTPUT_BYTES", size)
    assert bench.reading(GOOD).pairs["mean"] == 2
    monkeypatch.setattr(second, "MAX_OUTPUT_BYTES", size - 1)
    refused(ValidationError, "second_reader_invalid", lambda: bench.reading(GOOD))


# Comparing

PAIRED = [pairs("line", "u1")]


def read_days(bench: Bench, *lines: str) -> second.Second:
    return bench.reading([*PAIRED, *lines])


def sides(found: second.Differences) -> Counter[str]:
    return Counter(entry["side"] for entry in found.first)


def test_rows_in_several_lines_and_any_order(bench: Bench) -> None:
    lines = [
        rows("b", "days", day("2", " x ")),
        rows("a", "tops", {"peak": "9"}),
        rows("b", "days", day(" 1 ")),
    ]
    lines += [rows("a", "days", day("5")), rows("b", "days", day("2", "x"))]
    ours = [ours_day("a", "5"), ("a", "tops", SHA, {"peak": "9"})]
    ours += [ours_day("b", " 1 "), ("b", "days", SHA, {"note": " x ", "mean": "2"}), ours_day("b", "2", "x")]
    one = read_days(bench, *lines)
    found = second.compare_rows(one, iter(ours))
    assert not found
    assert (found.counts, found.first) == ({}, [])
    assert not second.compare_rows(one, iter(ours))  # what is compared is on disk, and can be read again
    other = read_days(bench, *lines[::-1])
    assert other == one  # the same readings give the same packs


ONE = [rows("a", "days", day("1.5"), day("1.5")), rows("b", "days", day("2"))]
OURS = [ours_day("a", "1.5"), ours_day("a", "1.5"), ours_day("b", "2")]


@pytest.mark.parametrize(
    ("ours", "only_ours", "only_theirs"),
    [
        ([*OURS, ours_day("b", "2")], 1, 0),  # they lost a duplicate
        (OURS[1:], 0, 1),  # they have one too many
        ([*OURS[:2], ours_day("b", "3")], 1, 1),
        ([*OURS[:2], ours_day("b", "2.0")], 1, 1),
        ([*OURS[:2], ours_day("b", " 2")], 1, 1),
        ([*OURS[:2], ours_day("b", "2 ")], 1, 1),
        ([*OURS[:2], ours_day("b", "", "2")], 1, 1),  # the text in another field
        ([*OURS[:2], ("b", "days", "1" * 64, day("2"))], 1, 1),  # from another source
        (OURS[:2], 0, 1),  # a unit only they have, last
        (OURS[2:], 0, 2),  # and first
        ([ours_day("0", "0"), *OURS], 1, 0),  # a unit only we have, first
        ([*OURS, ours_day("c", "0")], 1, 0),  # and last
        ([ours_day("a", "1.5"), ours_day("a", "2"), ours_day("b", "1.5")], 2, 2),  # totals agree
        ([], 0, 3),
    ],
)
def test_a_difference_in_rows(bench: Bench, ours: list, only_ours: int, only_theirs: int) -> None:
    found = second.compare_rows(read_days(bench, *ONE), iter(ours))
    assert found
    assert found.counts == {"days": {"only_ours": only_ours, "only_theirs": only_theirs}}
    assert sides(found) == Counter(only_ours=only_ours, only_theirs=only_theirs)


def test_ours_out_of_order_is_a_fault_of_bettong(bench: Bench) -> None:
    program = read_days(bench, *ONE)
    refused(BettongError, "internal", lambda: second.compare_rows(program, iter([OURS[2], OURS[0]])))
    pairs_back = iter([("mean", "b"), ("mean", "a")])
    refused(BettongError, "internal", lambda: second.compare_pairs(program, pairs_back))


def test_precision_is_text_and_the_data_is_kept(bench: Bench) -> None:
    found = second.compare_rows(
        read_days(bench, rows("a", "days", day("1.5"))), iter([ours_day("a", "1.50")])
    )
    assert {(e["side"], e["unit_ref"], e["table"], e["source_sha256"]) for e in found.first} == {
        ("only_ours", "a", "days", SHA),
        ("only_theirs", "a", "days", SHA),
    }
    told = {e["side"]: json.dumps(e["values"]) for e in found.first}
    assert '"1.50"' in told["only_ours"] and '"1.5"' in told["only_theirs"]


def test_the_same_row_in_another_table(bench: Bench) -> None:
    result = read_days(bench, rows("a", "tops", {"peak": "1"}))
    found = second.compare_rows(result, iter([("a", "days", SHA, day("1"))]))
    assert found.counts == {
        "days": {"only_ours": 1, "only_theirs": 0},
        "tops": {"only_ours": 0, "only_theirs": 1},
    }


@pytest.mark.parametrize("cap", [None, 1])
def test_the_first_hundred_differences(
    bench: Bench, monkeypatch: pytest.MonkeyPatch, cap: int | None
) -> None:
    if cap:
        monkeypatch.setattr(second, "_FIRST_BYTES", cap)
    units = [f"u{n}" for n in range(150)] + ["\uffff", "\U0001f600", "a", "a\0", "a b"]
    result = read_days(bench, *(rows(unit, "tops", {"peak": "1"}) for unit in units))
    found = second.compare_rows(result, iter(()))
    assert found.counts == {"tops": {"only_ours": 0, "only_theirs": 155}}
    kept = [entry["unit_ref"] for entry in found.first]
    assert kept == sorted(units, key=sort_key)[: 1 if cap else 100]


@pytest.mark.parametrize("seed", range(6))
def test_rows_against_a_plain_counter(bench: Bench, seed: int) -> None:
    chance = random.Random(seed)
    units = ["a", "a0", "b", "\u00e9", "\uffff", "\U0001f600"]
    texts = ["1", "1.0", " 1", "2 ", "", "x\ty", 'q"']

    def one_row() -> tuple[str, str, tuple[str, ...]]:
        table = chance.choice(["days", "tops"])
        return chance.choice(units), table, tuple(chance.choices(texts, k=2 if table == "days" else 1))

    theirs = [one_row() for _ in range(chance.randrange(40))]
    ours = [row for row in theirs if chance.random() < 0.8] + [one_row() for _ in range(chance.randrange(6))]
    names = {"days": ("mean", "note"), "tops": ("peak",)}

    def mapping(row: tuple[str, str, tuple[str, ...]]) -> dict[str, str]:
        return dict(zip(names[row[1]], row[2], strict=True))

    lines = [rows(row[0], row[1], mapping(row)) for row in theirs]
    chance.shuffle(ours)
    ours.sort(key=lambda row: sort_key(row[0]))
    found = second.compare_rows(read_days(bench, *lines), ((r[0], r[1], SHA, mapping(r)) for r in ours))

    def counted(some: list) -> Counter:
        return Counter((unit, table, tuple(values)) for unit, table, values in some)

    expected: dict[str, dict[str, int]] = {}
    missing = {"only_ours": counted(ours) - counted(theirs), "only_theirs": counted(theirs) - counted(ours)}
    for side, rest in missing.items():
        for (_, table, _), count in rest.items():
            expected.setdefault(table, {"only_ours": 0, "only_theirs": 0})[side] += count
    assert found.counts == expected
    assert bool(found) == bool(expected)
    assert sides(found) == Counter({side: rest.total() for side, rest in missing.items()})
    order = [sort_key(entry["unit_ref"]) for entry in found.first]
    assert order == sorted(order)


def test_pairs(bench: Bench) -> None:
    result = bench.reading([pairs("line", "u2", "u1"), pairs("mean", "u1"), verdicts("mean", {"u1": "SAT"})])
    same = [("line", "u1"), ("line", "u2"), ("mean", "u1")]
    assert not second.compare_pairs(result, iter(same))
    found = second.compare_pairs(
        result, iter([("line", "u1"), ("mean", "u1"), ("mean", "u2"), ("peak", "u1")])
    )
    assert found.counts == {
        "line": {"only_ours": 0, "only_theirs": 1},
        "mean": {"only_ours": 1, "only_theirs": 0},
        "peak": {"only_ours": 1, "only_theirs": 0},
    }
    assert [(e["side"], e["claim_id"], e["unit_ref"]) for e in found.first] == [
        ("only_theirs", "line", "u2"),
        ("only_ours", "mean", "u2"),
        ("only_ours", "peak", "u1"),
    ]


def test_the_first_hundred_pairs(bench: Bench) -> None:
    units = [f"u{n:03d}" for n in range(120)]
    found = second.compare_pairs(bench.reading([pairs("line", *units[::-1])]), iter(()))
    assert found.counts == {"line": {"only_ours": 0, "only_theirs": 120}}
    assert [entry["unit_ref"] for entry in found.first] == units[:100]


THEIRS = {
    "a": "SAT",
    "b": "UNSAT",
    "c": "SAT",
    "d": "UNSAT",
    "e": "UNKNOWN",
    "f": "UNAVAILABLE",
    "g": "UNKNOWN",
}


def test_verdicts(bench: Bench) -> None:
    result = bench.reading([pairs("mean", *THEIRS), verdicts("mean", THEIRS)])

    def compare(**words: str) -> second.Differences:
        return second.compare_verdicts(result, (("mean", u, w) for u, w in {**THEIRS, **words}.items()))

    same = compare()
    assert not same
    assert (same.first, same.second_decides, same.first_decides) == ([], Counter(), Counter())
    assert same.agreed == {"mean": 4}  # a, b, c and d are decided alike

    # c and d: theirs decided, ours not; e and f: ours decided, theirs not; g: neither.
    apart = compare(c="UNKNOWN", d="UNAVAILABLE", e="SAT", f="UNSAT", g="UNAVAILABLE")
    assert not apart
    assert (apart.counts, apart.first, apart.agreed) == ({}, [], {"mean": 2})
    assert (apart.second_decides, apart.first_decides) == ({"mean": 2}, {"mean": 2})
    assert compare(a=Verdict.UNSAT).counts == {"mean": {"only_ours": 1, "only_theirs": 1}}
    for word in ("TIMEOUT", "ERROR"):
        assert compare(a=word).second_decides == {"mean": 1}

    opposite = compare(a="UNSAT", b="SAT")  # two errors that cancel in a tally
    assert opposite.counts == {"mean": {"only_ours": 2, "only_theirs": 2}}
    assert Counter((e["side"], e["unit_ref"], e["verdict"]) for e in opposite.first) == Counter(
        [("only_ours", "a", "UNSAT"), ("only_theirs", "a", "SAT")]
        + [("only_ours", "b", "SAT"), ("only_theirs", "b", "UNSAT")]
    )
    assert [e["unit_ref"] for e in opposite.first] == ["a", "a", "b", "b"]


def test_our_decided_pair_without_a_verdict_of_theirs(bench: Bench) -> None:
    result = bench.reading(
        [pairs("mean", "b"), verdicts("mean", {"b": "SAT"}), pairs("peak", "c")]
        + [verdicts("peak", {"c": "UNSAT"})]
    )
    ours = [("mean", "a", "SAT"), ("mean", "b", "SAT"), ("mean", "z", "UNSAT"), ("peak", "c", "UNSAT")]
    found = second.compare_verdicts(result, iter(ours))
    assert found.counts == {"mean": {"only_ours": 2, "only_theirs": 0}}
    assert [(e["claim_id"], e["unit_ref"]) for e in found.first] == [("mean", "a"), ("mean", "z")]


# Memory

GENERATE = """
count = int(sys.argv[2])
with open(job["output"], "w", encoding="utf-8") as handle:
    for n in range(count):
        unit = f"u{n * 7919 % count:06d}"
        values = [{"mean": str(k), "note": "n" * 20} for k in range(4)]
        for line in ({"rows": [unit, "days", job["sources"][0]["sha256"], values]},
                     {"pairs": ["mean", [unit]]}, {"verdicts": ["mean", {unit: "SAT"}]}):
            handle.write(json.dumps(line) + "\\n")
"""


def test_memory_does_not_grow_with_the_population(bench: Bench, monkeypatch: pytest.MonkeyPatch) -> None:
    for name, cap in (("MAX_HELD", 500), ("MAX_HELD_BYTES", 1 << 18), ("MAX_MERGE", 8)):
        monkeypatch.setattr(store, name, cap)
    monkeypatch.setattr(second, "_PACK_BYTES", 1 << 16)

    def peak(count: int) -> int:
        units = [f"u{n:06d}" for n in range(count)]
        command = [sys.executable, "-S", "reader.py", str(bench.record), str(count)]
        ours_rows = ((u, "days", SHA, day(str(k), "n" * 20)) for u in units for k in range(4))
        ours_pairs = (("mean", u) for u in units)
        ours_words = (("mean", u, "SAT") for u in units)
        tracemalloc.start()
        try:
            result = bench.run(GENERATE, command=command)
            assert result.rows["days"] == 4 * count
            assert not second.compare_rows(result, ours_rows)
            assert not second.compare_pairs(result, ours_pairs)
            assert not second.compare_verdicts(result, ours_words)
            return tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()

    small, large = peak(2_000), peak(20_000)
    # The list of names that this test holds itself is about 60 bytes a unit.
    assert large - small < 2_500_000, (small, large)


def test_what_is_read_is_stored_in_packs_of_a_bounded_size(
    bench: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(second, "_PACK_BYTES", 200)
    units = [f"u{n:02d}" for n in range(40)]
    found = bench.reading([pairs("line", unit) for unit in units])
    assert len(found.pair_packs) >= 3
    sizes = [len(bench.store.get_pack_bytes(digest)) for digest in found.pair_packs]
    assert max(sizes) < 300  # the cap, and the one line that reaches it
    assert not second.compare_pairs(found, (("line", unit) for unit in units))


def test_no_verdicts_requested_accepts_pairs_and_rejects_verdict_lines(bench: Bench) -> None:
    bench.record.write_text(pairs("mean", "u1") + "\n", encoding="utf-8")
    result = bench.run(REPLAY, verdicts=False)
    assert result.pairs["mean"] == 1
    assert result.verdict_packs == ()

    bench.record.write_text("\n".join(GOOD) + "\n", encoding="utf-8")
    with pytest.raises(ValidationError) as error:
        bench.run(REPLAY, verdicts=False)
    assert error.value.code == "second_reader_invalid"


@pytest.mark.parametrize("custom", [False, True])
def test_sigint_during_popen_return_reaps_and_closes(tmp_path, monkeypatch, custom):
    import subprocess
    import sys

    from bettong import second

    (tmp_path / "program").mkdir()
    real_popen = subprocess.Popen
    started = []

    def interrupting_popen(*args, **kwargs):
        process = real_popen(*args, **kwargs)
        started.append(process)
        os.kill(os.getpid(), signal.SIGINT)
        return process

    def custom_handler(signum, frame):
        raise KeyboardInterrupt

    handler = custom_handler if custom else signal.default_int_handler
    original = signal.signal(signal.SIGINT, handler)
    monkeypatch.setattr(second.subprocess, "Popen", interrupting_popen)
    try:
        with pytest.raises(KeyboardInterrupt):
            second._run([sys.executable, "-c", "import time; time.sleep(60)"], "fixture", tmp_path, 10)
        assert signal.getsignal(signal.SIGINT) is handler
        assert len(started) == 1
        process = started[0]
        assert process.returncode is not None
        assert process.stderr is not None and process.stderr.closed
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
            if process.stderr is not None:
                process.stderr.close()
