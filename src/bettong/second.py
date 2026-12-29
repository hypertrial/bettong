"""The second reader: a separate program that reads the raw files again, and the comparison with its output.

run_second runs the program on copies of its own files and of the raw files, in a folder of the store's scratch
that the next writer of the store empties when a run was killed, and sorts what it writes to disk.
The three compare functions set that beside our rows, pairs and verdicts, which they take in sorted order.
Nothing here knows of the ledger.
The program is limited in time and output to stop accidents, not a determined author: it runs as the same user,
with the network and the disk, and a process it starts in a session of its own is not killed. A program that is
running when Bettong itself is killed runs on, without a timeout.
"""

import contextlib
import hashlib
import io
import json
import os
import re
import selectors
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import unicodedata
from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import closing
from dataclasses import dataclass, field, replace
from itertools import groupby
from operator import itemgetter
from pathlib import Path
from typing import IO, Any, cast

from bettong.canonical import canonical_json_bytes, digest_of, file_sha256, loads_strict
from bettong.errors import BettongError, BlockedError, PreconditionError, ValidationError
from bettong.leanbridge import _defer_interrupt, is_command, kill_group, wait_for_exit
from bettong.solver import DECISIVE, Verdict, check_timeout
from bettong.store import Store, _open_no_follow, _remove_tree, sort_key

MAX_OUTPUT_BYTES = 1 << 33  # the output file: a million units of 24 rows are a few GiB
MAX_LINE_BYTES = 1 << 26
_PACK_BYTES = 1 << 23  # a pack of sorted lines is cut at this size
_KEPT_ERROR_BYTES = 1 << 20  # the end of the program's standard error
_ERROR_LINES = 20
_FIRST = 100  # differences kept with their data
_FIRST_BYTES = 1 << 24  # and fewer when their lines are this large together
_SHA256 = re.compile(r"[0-9a-f]{64}")
_WORDS = frozenset({Verdict.SAT, Verdict.UNSAT, Verdict.UNKNOWN, Verdict.UNAVAILABLE})
_PAIR, _VERDICT = b"\0", b"\1"  # in a sort key, so that a pair comes before its verdict


@dataclass(frozen=True)
class Second:
    """What the second reader wrote. The packs are assets of store and hold its lines, sorted."""

    program_sha256: str
    rows: dict[str, int]  # per table
    pairs: dict[str, int]  # per claim
    row_packs: tuple[str, ...]  # [unit_ref, table, source_sha256, values in declared order, byte-exact]
    pair_packs: tuple[str, ...]  # [claim_id, unit_ref]
    verdict_packs: tuple[str, ...]  # [claim_id, unit_ref, verdict] of the pairs of "lab" claims
    fields: dict[str, tuple[str, ...]]  # the declared fields of each table, in order
    store: Store = field(repr=False, compare=False)
    # Raises when the caller's budget has run out: called while the packs are read.
    tick: Callable[[], object] = field(default=lambda: None, repr=False, compare=False)
    started_sha256: str | None = (
        None  # of the program started, when the command's first word is not a listed file
    )


@dataclass
class Differences:
    """Where two readings differ. It is true when there is any difference.

    counts is by table or claim, then "only_ours" and "only_theirs". first holds the first 100 in sorted order,
    each with its "side" and data. For verdicts, by claim: agreed counts the pairs both decided alike,
    second_decides those only the second reader decided, and first_decides those only we decided; none of the
    three is a difference.
    """

    counts: dict[str, dict[str, int]] = field(default_factory=dict)
    first: list[dict[str, Any]] = field(default_factory=list)
    agreed: Counter[str] = field(default_factory=Counter)
    second_decides: Counter[str] = field(default_factory=Counter)
    first_decides: Counter[str] = field(default_factory=Counter)
    _size: int = field(default=0, repr=False, compare=False)

    def __bool__(self) -> bool:
        return bool(self.counts)

    def _add(self, side: str, name: str, size: int, data: Mapping[str, Any]) -> None:
        self.counts.setdefault(name, {"only_ours": 0, "only_theirs": 0})[side] += 1
        if len(self.first) < _FIRST and self._size < _FIRST_BYTES:
            self._size += size
            self.first.append({"side": side, **data})


def listed_sha256(files: Sequence[Mapping[str, Any]]) -> str:
    """Return the digest of the list of a second reader's files, without reading any file.

    Params: files are {"path", "sha256"}, path relative with "/" between its parts. The digest is of the canonical
    JSON of the list sorted by path.
    Raises ValidationError (contract_invalid): no files, another shape, or a path that is absolute or has an empty,
    "." or ".." part, or is listed twice, letter case ignored. No side effects.
    """
    if not isinstance(files, list | tuple) or not files:
        raise _shape("files is not a list of at least one file")
    seen: set[str] = set()
    for at, entry in enumerate(files):
        if not (
            isinstance(entry, Mapping)
            and entry.keys() == {"path", "sha256"}
            and all(isinstance(text, str) for text in entry.values())
            and _SHA256.fullmatch(entry["sha256"])
        ):
            raise _shape(f"files[{at}] is not a path and a lowercase SHA-256")
        if problem := path_problem(entry["path"], seen):
            raise _shape(f"files[{at}].path {problem}")
    listed = [{"path": entry["path"], "sha256": entry["sha256"]} for entry in files]
    return digest_of(sorted(listed, key=itemgetter("path")))


def program_sha256(folder: Path, files: Sequence[Mapping[str, Any]]) -> str:
    """Check the listed files of a second reader below folder, the contract's, and return listed_sha256(files).

    Raises ValidationError: the errors of listed_sha256, and second_reader_changed (a file that is missing, behind
    a link, not regular, unreadable or with another hash). No side effects.
    """
    digest = listed_sha256(files)
    for entry in files:
        if read_listed(folder, entry["path"], entry["sha256"]) is None:
            raise _changed(entry["path"])
    return digest


def path_problem(path: str, seen: set[str]) -> str:
    """Return why path is not a plain relative path listed for the first time, or "" and add it to seen."""
    if "\0" in path or any(part in ("", ".", "..") for part in path.split("/")):
        return "is not a plain relative path"
    folded = unicodedata.normalize("NFC", path).casefold()  # one file on a disk that ignores case
    if folded in seen:
        return "is listed twice"
    seen.add(folded)
    return ""


def read_listed(folder: Path, path: str, sha256: str, *, keep: bool = False) -> bytes | None:
    """Return the bytes of folder/path, empty unless keep, when their SHA-256 is sha256.

    None for a file that is missing, behind a link, not regular, unreadable or with another hash.
    """
    try:
        with open_listed(folder, path) as handle:
            data = handle.read() if keep else b""
            found = hashlib.sha256(data) if keep else hashlib.file_digest(handle, "sha256")
    except OSError:
        return None
    return data if found.hexdigest() == sha256 else None


def run_second(
    folder: Path,
    files: Sequence[Mapping[str, Any]],
    command: Sequence[str],
    timeout_seconds: float,
    sources: Sequence[Mapping[str, Any]],
    tables: Sequence[Mapping[str, Any]],
    claims: Sequence[Mapping[str, Any]],
    store: Store,
    tick: Callable[[], object] = lambda: None,
    pinned: str | None = None,
    verdicts: bool = True,
    private: bool = False,
) -> Second:
    """Run the second reader over the raw files, and return what it wrote, sorted on disk.

    Params: folder and files as program_sha256; command is the program and its arguments, an argument that is a
    listed path standing for that file, and the first word an absolute or listed path or a name on PATH;
    sources are the registry entries of the raw files, each with "id" and "sha256"; tables and claims are
    those of a valid contract; store holds the raw files and is open for writing. tick is called while the output
    is read, sorted and, later, compared: it raises when the caller has no time left. A first word that is not a
    listed path leads to a program that is hashed before it starts (Second.started_sha256) and again before
    its output is used. Both hashes must agree with pinned when supplied. A listed first word must be executable.

    The program runs in a private copy of its files in the store's scratch folder, with the path of job.json as its last argument, only PATH,
    HOME, TMPDIR and LANG, and no standard input or output. job.json holds sources (each with the "path" of a
    read-only copy), tables, claims, "verdicts" (whether verdicts are requested) and "output", the file of JSON lines it must write:
    {"rows": [unit_ref, table, source_sha256, [{field: text}, ...]]}, {"pairs": [claim_id, [unit_ref, ...]]}
    and, when verdicts is true, for "lab" claims, {"verdicts": [claim_id, {unit_ref: SAT, UNSAT, UNKNOWN or UNAVAILABLE}]}.
    When verdicts is false, any verdict line is invalid.

    Raises ValidationError: command_changed, contract_invalid, invalid_timeout, second_reader_changed and
    second_reader_invalid
    (no output file, a fault in it, no pairs, or too large); BlockedError: second_reader_missing (the program
    cannot be started), second_reader_failed (an exit status other than 0) and second_reader_timeout;
    PreconditionError (write_failed) and the errors of Store. A failed or late program has the last 20 lines of
    its standard error written to ours, never into the error. With private=True, that text is suppressed.
    Side effects: one process group, killed before the return, a temporary folder, removed, and packs in store.
    """
    if not is_command(command):
        raise _shape("command is not a list of strings starting with a program")
    check_timeout(timeout_seconds)
    store.require_writer()
    digest = program_sha256(folder, files)
    with _private_folder(store) as root:
        output = root / "output.jsonl"
        program = root / "program"
        hashes = [source["sha256"] for source in sources]
        raw = {sha256: store.raw_path(sha256) for sha256 in hashes}
        with _writing():
            program.mkdir()
            (root / "sources").mkdir()
            listed = {entry["path"]: _copy_listed(folder, entry, program) for entry in files}
            copies = {sha256: _copy_source(path, root / "sources" / sha256) for sha256, path in raw.items()}
            job = {
                "sources": [{**source, "path": copies[source["sha256"]]} for source in sources],
                "tables": list(tables),
                "claims": list(claims),
                "verdicts": verdicts,
                "output": str(output),
            }
            (root / "job.json").write_bytes(canonical_json_bytes(job))
        first = listed.get(command[0], command[0])
        if not os.path.isabs(first):
            found = None if "/" in first else shutil.which(first)
            if found is None:
                raise _missing(command[0], "it is not on PATH, listed or an absolute path")
            first = os.path.abspath(found)
        started = None if command[0] in listed else _started_sha256(first, command[0], pinned)
        argv = [first, *(listed.get(part, part) for part in command[1:]), str(root / "job.json")]
        _run(
            argv,
            command[0],
            root,
            timeout_seconds,
            private=private or any(source.get("restricted") for source in sources),
        )
        if started is not None:
            _started_sha256(first, command[0], started)
        fields = {table["id"]: tuple(item["id"] for item in table["fields"]) for table in tables}
        checks = {claim["id"]: claim["check"] for claim in claims}
        with _open_output(output) as handle:
            found_output = _sorted_output(handle, digest, fields, checks, set(hashes), store, tick, verdicts)
        return replace(found_output, started_sha256=started)


def compare_rows(second: Second, ours: Iterable[tuple[str, str, str, Mapping[str, str]]]) -> Differences:
    """Compare, unit by unit, the two multisets of rows, as exact UTF-8 text including outer spaces.

    Params: ours gives (unit_ref, table, source_sha256, values), the rows of a unit together and the units in
    the order of store.sort_key(unit_ref).
    Raises ValidationError (rows_invalid: not the declared table and fields), BettongError (internal: ours is out
    of order) and the errors of Store.get_pack_bytes. No side effects.
    """
    names = {table: dict.fromkeys(fields) for table, fields in second.fields.items()}

    def lines() -> Iterator[tuple[bytes, bytes]]:
        previous = b""
        for unit, rows in groupby(ours, key=itemgetter(0)):
            key = sort_key(unit)
            if key <= previous:
                raise _unsorted()
            previous = key
            found = []
            for _, table, source, values in rows:
                declared = names.get(table)
                if declared is None or values.keys() != declared.keys():
                    raise ValidationError(
                        "a row does not have a declared table and its fields",
                        code="rows_invalid",
                        next_action="Give every declared field of the row's table as a string.",
                    )
                texts = [values[name] for name in declared]
                found.append(canonical_json_bytes([unit, table, source, texts]))
            for line in sorted(found):
                yield key, line

    theirs = ((sort_key(json.loads(line)[0]), line) for line in pack_lines(second, second.row_packs))
    differences = Differences()
    for side, line in _apart(theirs, lines()):
        unit, table, source, texts = json.loads(line)
        values = dict(zip(second.fields[table], texts, strict=True))
        data = {"unit_ref": unit, "table": table, "source_sha256": source, "values": values}
        differences._add(side, table, len(line), data)
    return differences


def compare_pairs(second: Second, ours: Iterable[tuple[str, str]]) -> Differences:
    """Compare the two sets of (claim_id, unit_ref) pairs. ours is sorted. A pair that ours repeats differs.

    Raises BettongError (internal: ours is out of order) and the errors of Store.get_pack_bytes. No side effects.
    """
    theirs = ((sort_key(*json.loads(line)), line) for line in pack_lines(second, second.pair_packs))

    def mine() -> Iterator[tuple[bytes, bytes]]:
        previous = b""
        for pair in ours:
            key = sort_key(*pair)
            if key < previous:
                raise _unsorted()
            previous = key
            yield key, canonical_json_bytes(list(pair))

    differences = Differences()
    for side, line in _apart(theirs, mine()):
        claim_id, unit = json.loads(line)
        differences._add(side, claim_id, len(line), {"claim_id": claim_id, "unit_ref": unit})
    return differences


def compare_verdicts(second: Second, ours: Iterable[tuple[str, str, str]]) -> Differences:
    """Compare the verdicts of the "lab" claims. ours gives (claim_id, unit_ref, verdict) in pair order.

    They differ where one says SAT and the other UNSAT, and the pair then counts on both sides. A decided
    verdict of ours without one of theirs for the pair is only ours. Alike is counted in agreed, and one side
    alone deciding in second_decides or first_decides. Raises BettongError (internal: ours is out of order) and
    the errors of Store.get_pack_bytes. No side effects.
    """
    differences = Differences()

    def add(side: str, claim_id: str, unit: str, verdict: str) -> None:
        size = len(claim_id) + len(unit)
        differences._add(side, claim_id, size, {"claim_id": claim_id, "unit_ref": unit, "verdict": verdict})

    theirs = (
        (sort_key(claim_id, unit), verdict)
        for claim_id, unit, verdict in map(json.loads, pack_lines(second, second.verdict_packs))
    )
    other = next(theirs, None)

    def alone(found: tuple[bytes, str]) -> None:  # a pair of theirs that ours does not give
        if found[1] in DECISIVE:
            differences.second_decides[found[0].split(b"\0\0", 1)[0].decode()] += 1

    previous = b""
    for claim_id, unit, verdict in ours:
        key = sort_key(claim_id, unit)
        if key < previous:
            raise _unsorted()
        previous = key
        while other is not None and other[0] < key:
            alone(other)
            other = next(theirs, None)
        if other is None or other[0] != key:
            if verdict in DECISIVE:
                add("only_ours", claim_id, unit, str(verdict))
            continue
        word = other[1]
        if verdict in DECISIVE and word in DECISIVE:
            if verdict != word:
                add("only_ours", claim_id, unit, str(verdict))
                add("only_theirs", claim_id, unit, word)
            else:
                differences.agreed[claim_id] += 1
        elif word in DECISIVE:
            differences.second_decides[claim_id] += 1
        elif verdict in DECISIVE:
            differences.first_decides[claim_id] += 1
        other = next(theirs, None)
    while other is not None:  # to the end, where the last pack is read
        alone(other)
        other = next(theirs, None)
    return differences


def _apart(
    theirs: Iterator[tuple[bytes, bytes]], ours: Iterator[tuple[bytes, bytes]]
) -> Iterator[tuple[str, bytes]]:
    """Yield the side and line of every item that only one of two sorted streams holds, repeats counted."""
    their, our = next(theirs, None), next(ours, None)
    while their is not None or our is not None:
        if their == our:
            their, our = next(theirs, None), next(ours, None)
        elif our is None or (their is not None and their < our):
            yield "only_theirs", cast(tuple[bytes, bytes], their)[1]
            their = next(theirs, None)
        else:
            yield "only_ours", our[1]
            our = next(ours, None)


def pack_lines(second: Second, packs: Sequence[str]) -> Iterator[bytes]:
    for digest in packs:
        second.tick()
        yield from second.store.get_pack_bytes(digest).split(b"\n")[:-1]


def open_listed(folder: Path, path: str) -> io.BufferedReader:
    """Open folder/path for reading, or raise OSError when a part below folder is a link or of the wrong kind."""
    current = folder
    parts = path.split("/")
    for part in parts[:-1]:
        current = current / part
        if not stat.S_ISDIR(current.lstat().st_mode):
            raise OSError("not a folder")
    handle = open(current / parts[-1], "rb", opener=_open_no_follow)
    if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
        handle.close()
        raise OSError("not a regular file")
    return handle


def _copy(handle: IO[bytes], target: Path, mode: int) -> str:
    """Copy handle to the new file target and return the SHA-256 of the bytes written."""
    hasher = hashlib.sha256()
    with open(target, "xb") as output:
        while chunk := handle.read(1 << 20):
            hasher.update(chunk)
            output.write(chunk)
    target.chmod(mode)
    return hasher.hexdigest()


def _copy_listed(folder: Path, entry: Mapping[str, str], program: Path) -> str:
    target = program / entry["path"]
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        handle = open_listed(folder, entry["path"])
    except OSError as error:
        raise _changed(entry["path"]) from error
    with handle:
        mode = 0o500 if os.fstat(handle.fileno()).st_mode & 0o111 else 0o400
        if _copy(handle, target, mode) != entry["sha256"]:
            raise _changed(entry["path"])
    return str(target)


def _copy_source(path: Path, target: Path) -> str:
    # a copy, never a link: through a link the program could change the store
    with open(path, "rb", opener=_open_no_follow) as handle:
        if _copy(handle, target, 0o400) != target.name:
            raise ValidationError(
                f"object does not match its digest: {path}",
                code="object_corrupt",
                next_action="Store the original bytes again to repair the object.",
            )
    return str(target)


@contextlib.contextmanager
def _writing() -> Iterator[None]:
    try:
        yield
    except OSError as error:
        raise PreconditionError(
            f"cannot prepare the folder of the second reader: {error.strerror}",
            code="write_failed",
            next_action="Check that the temporary folder is writable and has room for the raw files.",
        ) from error


@contextlib.contextmanager
def _private_folder(store: Store) -> Iterator[Path]:
    with _writing():
        root = Path(tempfile.mkdtemp(prefix="second-", dir=store.root / "scratch")).resolve()
    try:
        yield root
    finally:
        _remove_tree(root)


def _run(argv: list[str], name: str, root: Path, timeout_seconds: float, *, private: bool = False) -> None:
    """Run argv in root/program to its end. Its process group is killed however this returns."""
    environment = {"HOME": str(root), "TMPDIR": str(root), "LANG": "C.UTF-8"}
    if "PATH" in os.environ:
        environment["PATH"] = os.environ["PATH"]
    tail = bytearray()
    process = None
    try:
        with _defer_interrupt():
            try:
                process = subprocess.Popen(
                    argv,
                    cwd=root / "program",
                    env=environment,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.PIPE,
                    start_new_session=True,
                )
            except OSError as error:
                raise _missing(name, type(error).__name__) from error
        late = _wait(process, root / "output.jsonl", tail, timeout_seconds)
    finally:
        if process is not None:
            kill_group(process.pid)  # also what it left behind after it ended
            process.wait()
            with closing(cast(IO[bytes], process.stderr)) as stderr:
                # An interrupt at launch can bypass _wait's nonblocking setup.
                os.set_blocking(stderr.fileno(), False)
                for _ in range(64):  # bounded: a process that left the group may write for ever
                    if not _keep(stderr.fileno(), tail):
                        break
    if late:
        if not private:
            _show(name, tail)
        raise BlockedError(
            f"the second reader {name!r} did not end within {timeout_seconds} seconds",
            code="second_reader_timeout",
            next_action="Make the program faster, or raise its timeout_seconds in a new contract version.",
        )
    if late is None:
        raise _invalid(f"the output is larger than {MAX_OUTPUT_BYTES} bytes")
    if process.returncode:
        if not private:
            _show(name, tail)
        status = process.returncode
        ended = f"ended with exit code {status}" if status > 0 else f"was killed by signal {-status}"
        raise BlockedError(
            f"the second reader {name!r} {ended}",
            code="second_reader_failed",
            next_action="Read the end of its error output on the console, correct the program and run again.",
        )


def _wait(
    process: subprocess.Popen[bytes], output: Path, tail: bytearray, timeout_seconds: float
) -> bool | None:
    """Keep the end of the error output until the process ends (False), the time is up (True) or the output is
    too large (None).
    """
    descriptor = cast(IO[bytes], process.stderr).fileno()
    os.set_blocking(descriptor, False)
    deadline = time.monotonic() + timeout_seconds
    with selectors.DefaultSelector() as selector:
        selector.register(descriptor, selectors.EVENT_READ)
        # Keep the leader unreaped until _run signals its group, so its PID cannot be reused.
        while not wait_for_exit(process, 0):
            if time.monotonic() > deadline:
                return True
            with contextlib.suppress(FileNotFoundError):
                if output.lstat().st_size > MAX_OUTPUT_BYTES:
                    return None
            if not selector.get_map():
                time.sleep(0.02)
            elif selector.select(0.02) and _keep(descriptor, tail) == b"":
                selector.unregister(descriptor)  # closed, and then always readable
    return False


def _keep(descriptor: int, tail: bytearray) -> bytes | None:
    """Read one piece into tail, and return it: b"" at the end, None when there is nothing yet."""
    try:
        chunk = os.read(descriptor, 1 << 16)
    except BlockingIOError:
        return None
    tail += chunk
    del tail[:-_KEPT_ERROR_BYTES]
    return chunk


def _show(name: str, tail: bytearray) -> None:
    """Write the last lines of the program's standard error to ours, without control characters."""
    lines = tail.decode("utf-8", "replace").splitlines()[-_ERROR_LINES:]
    text = "\n".join("".join(char for char in line if char.isprintable() or char == "\t") for line in lines)
    with contextlib.suppress(OSError):
        print(f"second reader {name!r}, end of its error output:\n{text}", file=sys.stderr, flush=True)


def _open_output(path: Path) -> IO[bytes]:
    try:
        handle = open(path, "rb", opener=_open_no_follow)
    except OSError as error:
        raise _invalid("there is no output file, or a link or folder in its place") from error
    status = os.fstat(handle.fileno())
    if not stat.S_ISREG(status.st_mode) or status.st_size > MAX_OUTPUT_BYTES:
        handle.close()
        raise _invalid(f"the output is not a file of at most {MAX_OUTPUT_BYTES} bytes")
    return handle


class _Reader:
    """Turns the lines of the output into the items to sort, and counts the rows."""

    def __init__(
        self,
        fields: Mapping[str, tuple[str, ...]],
        checks: Mapping[str, str],
        sources: set[str],
        tick: Callable[[], object],
        verdicts: bool,
    ):
        self.tick = tick
        self.verdicts = verdicts
        self.fields = {table: dict.fromkeys(names) for table, names in fields.items()}
        self.checks = checks
        self.sources = sources
        self.rows: Counter[str] = Counter()

    def items(self, handle: IO[bytes]) -> Iterator[tuple[bytes, bytes]]:
        total = number = 0
        while line := handle.readline(MAX_LINE_BYTES + 2):
            self.tick()
            number += 1
            total += len(line)
            if len(line.removesuffix(b"\n")) > MAX_LINE_BYTES:
                raise _invalid(f"line {number} is longer than {MAX_LINE_BYTES} bytes")
            if total > MAX_OUTPUT_BYTES:
                raise _invalid(f"the output is larger than {MAX_OUTPUT_BYTES} bytes")
            fault = ""
            try:
                found = self._line(loads_strict(line), number.to_bytes(8, "big"))
            except ValidationError:  # its message may quote the line, so it is not chained
                fault = "is not strict JSON in UTF-8"
            except ValueError as error:
                fault = str(error)
            if fault:
                raise _invalid(f"line {number} {fault}")
            yield from found

    def _line(self, value: Any, number: bytes) -> list[tuple[bytes, bytes]]:
        """Return the items of one line. Raises ValueError with the kind of fault, which holds no data."""
        kind, body = next(iter(value.items())) if type(value) is dict and len(value) == 1 else ("", None)
        match kind, body:
            case "rows", [str() as unit, str() as table, str() as source, list() as rows]:
                names = self.fields.get(table)
                if names is None:
                    raise ValueError("names an unknown table")
                if source not in self.sources:
                    raise ValueError("names an unknown source")
                key = b"r" + sort_key(_unit(unit))
                found = []
                for values in rows:
                    if type(values) is not dict or values.keys() != names.keys():
                        raise ValueError("has a row without exactly the declared fields of its table")
                    texts = [values[name] for name in names]
                    if not all(type(text) is str for text in texts):
                        raise ValueError("has a value that is not text")
                    found.append((key, canonical_json_bytes([unit, table, source, texts])))
                self.rows[table] += len(rows)
                return found
            case "pairs", [str() as claim_id, list() as units]:
                if claim_id not in self.checks:
                    raise ValueError("names an unknown claim")
                return [
                    (
                        b"c" + sort_key(claim_id, _unit(unit)) + _PAIR + number,
                        canonical_json_bytes([claim_id, unit]),
                    )
                    for unit in units
                ]
            case "verdicts", [str() as claim_id, dict() as words]:
                if not self.verdicts:
                    raise ValueError("has verdicts when none were requested")
                if self.checks.get(claim_id) != "lab":
                    raise ValueError('has verdicts for a claim that is unknown or not checked by "lab"')
                if not all(type(word) is str and word in _WORDS for word in words.values()):
                    raise ValueError("has a verdict that is not SAT, UNSAT, UNKNOWN or UNAVAILABLE")
                return [
                    (
                        b"c" + sort_key(claim_id, _unit(unit)) + _VERDICT + number,
                        canonical_json_bytes([claim_id, unit, word]),
                    )
                    for unit, word in words.items()
                ]
        raise ValueError("is not rows, pairs or verdicts of the stated shape")


def _unit(unit: object) -> str:
    if type(unit) is not str or not unit.strip():
        raise ValueError("has a unit that is no text")
    return unit


class _Packs:
    """Stores lines in packs of about _PACK_BYTES."""

    def __init__(self, store: Store) -> None:
        self.store = store
        self.digests: list[str] = []
        self.held: list[bytes] = []
        self.size = 0

    def add(self, line: bytes) -> None:
        self.held.append(line)
        self.size += len(line)
        if self.size >= _PACK_BYTES:
            self._store()

    def done(self) -> tuple[str, ...]:
        if self.held:
            self._store()
        return tuple(self.digests)

    def _store(self) -> None:
        self.digests.append(self.store.put_pack(self.held))
        self.held, self.size = [], 0


def _sorted_output(
    handle: IO[bytes],
    program: str,
    fields: dict[str, tuple[str, ...]],
    checks: Mapping[str, str],
    sources: set[str],
    store: Store,
    tick: Callable[[], object],
    want_verdicts: bool,
) -> Second:
    """Sort the lines of the output, check the pairs against each other and the verdicts, and store them."""
    paced = _paced(tick)
    reader = _Reader(fields, checks, sources, paced, want_verdicts)
    rows, pairs, verdicts = _Packs(store), _Packs(store), _Packs(store)
    counts = dict.fromkeys(checks, 0)
    lab = {claim_id.encode() for claim_id, check in checks.items() if check == "lab"}
    current = b""
    wanted = 0  # the line of the last pair while it waits for its verdict
    merged = store.sorted_lines(reader.items(handle))
    with closing(cast(Any, merged)):  # removes its scratch files, on failure too
        for key, line in merged:
            paced()
            if key[:1] == b"r":
                rows.add(line)
                continue
            pair, kind, number = key[1:-9], key[-9:-8], int.from_bytes(key[-8:], "big")
            if kind == _PAIR:
                if pair == current:
                    raise _invalid(f"line {number} lists a pair a second time")
                if wanted:
                    raise _invalid(f"line {wanted} lists a pair of a lab claim that has no verdict")
                current = pair
                claim = pair.split(b"\0\0", 1)[0]
                wanted = number if want_verdicts and claim in lab else 0
                counts[claim.decode()] += 1
                pairs.add(line)
            else:
                if pair != current:
                    raise _invalid(f"line {number} has a verdict for a pair that no line lists")
                if not wanted:
                    raise _invalid(f"line {number} has a second verdict for a pair")
                wanted = 0
                verdicts.add(line)
    if wanted:
        raise _invalid(f"line {wanted} lists a pair of a lab claim that has no verdict")
    if not any(counts.values()):
        raise _invalid("it lists no pairs")
    return Second(
        program_sha256=program,
        rows={table: reader.rows[table] for table in fields},
        pairs=counts,
        row_packs=rows.done(),
        pair_packs=pairs.done(),
        verdict_packs=verdicts.done(),
        fields=fields,
        store=store,
        tick=tick,
    )


def _paced(tick: Callable[[], object]) -> Callable[[], None]:
    """Return a function that calls tick at most ten times a second, cheap enough for every line."""
    due = 0.0

    def call() -> None:
        nonlocal due
        if time.monotonic() >= due:
            tick()
            due = time.monotonic() + 0.1

    return call


def _unsorted() -> BettongError:
    return BettongError(
        "what is compared with the second reader is not sorted",
        code="internal",
        next_action="Report this as a fault in Bettong.",
    )


def _shape(detail: str) -> ValidationError:
    return ValidationError(
        f"second_reader is invalid: {detail}",
        code="contract_invalid",
        next_action="Give a command, and each file of the program once as a relative path and its SHA-256.",
    )


def _changed(path: str) -> ValidationError:
    return ValidationError(
        f"a file of the second reader is missing or changed: {path}",
        code="second_reader_changed",
        next_action="Restore the file, or list its new hash in a new contract version.",
    )


def _started_sha256(path: str, name: str, pinned: str | None) -> str:
    try:
        found = file_sha256(Path(path))
    except PreconditionError as error:
        raise _missing(name, "there is no file there that can be read") from error
    if pinned not in (None, found):
        raise ValidationError(
            f"the program {name!r} that runs the second reader is not the one that compared these readings",
            code="command_changed",
            next_action="Restore that program, or run every phase again from compare_readers.",
        )
    return found


def check_started_program(command: Sequence[str], pinned: str) -> None:
    """Check that an unlisted command still resolves to the pinned executable."""
    name = command[0]
    path = name if os.path.isabs(name) else (None if "/" in name else shutil.which(name))
    if path is None:
        raise _missing(name, "it is not on PATH or an absolute path")
    _started_sha256(os.path.abspath(path), name, pinned)


def _missing(name: str, detail: str) -> BlockedError:
    return BlockedError(
        f"the second reader {name!r} could not be started: {detail}",
        code="second_reader_missing",
        next_action="Install the program named first in second_reader.command, or correct the command.",
    )


def _invalid(detail: str) -> ValidationError:
    return ValidationError(
        f"output of the second reader is invalid: {detail}",
        code="second_reader_invalid",
        next_action="Correct the second reader, then run again.",
    )
