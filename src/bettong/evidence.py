"""Evidence records and packs: building sealed records from a checker's result, reading them, replaying them."""

import hashlib
import pickle
import re
import time
from collections import deque
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from copy import deepcopy
from dataclasses import dataclass, field, replace
from functools import partial
from pathlib import Path
from typing import Any, Literal, NamedTuple, TypedDict, get_origin, get_type_hints

from bettong.canonical import (
    canonical_json_bytes,
    loads_strict,
    read_failure,
    seal_record,
    sha256_hex,
    verify_seal,
)
from bettong.contracts import contract_content_sha256, validate_contract
from bettong.documents import applying, compile_contract
from bettong.errors import (
    NOT_JUDGED,
    BettongError,
    BlockedError,
    PolicyDeniedError,
    PreconditionError,
    ValidationError,
)
from bettong.leanbridge import check_lines
from bettong.rules import (
    MAX_DECISION_BYTES,
    Rules,
    UnitData,
    check_decision,
    checker_questions,
    decide,
    only_readings,
    read_unit,
    replay_decision,
    rests_on_a_solver,
    solver_work,
    timely_rules,
)
from bettong.schemas import raise_problems, validate_instance
from bettong.solver import DECISIVE, Solver, Verdict, check_timeout
from bettong.store import pack_values
from bettong.worker import Workers, loads_plain


class ClaimResult(TypedDict):
    """What a lab's checker returns for one claim about one unit.

    recomputed maps field names to strings, or to None when the value is unavailable. The published values are
    not the checker's to state: Bettong reads them.
    subclaims hold id, verdict and detail; the id "population" is reserved. derivation holds kind
    ("smtlib", "lean-input" or "exact") and payload. population holds the counts expected and observed.
    """

    unit_ref: str
    claim_id: str
    verdict: str
    recomputed: dict[str, str | None]
    subclaims: list[dict[str, str]]
    assumptions: list[str]
    derivation: dict[str, str]
    population: dict[str, int]


_CLAIM_TYPES = {name: get_origin(hint) or hint for name, hint in get_type_hints(ClaimResult).items()}
_FIX_CHECKER = "Correct the checker so that its ClaimResult fits the contract and the unit."
_LOCAL_SOURCE = re.compile(r"local:[A-Za-z0-9._-]+")
_LABEL = r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
# Matched whole rather than parsed, because urlsplit accepts malformed URLs that hide credentials in the path.
# Group 1 ends before the query. The last host label may not be a number, decimal or hex, as in an IPv4 address.
_HTTPS_URL = re.compile(
    rf"((?i:https)://(?:{_LABEL}\.)*(?!(?:[0-9]+|0[xX][0-9A-Fa-f]*)(?:[:/?#]|\Z)){_LABEL}"
    r"(?::443)?(?:/[!-\"$->@-\[\]-~]*)?)"
    r"(?:[?#][!-\[\]-~]*)?"
)


@dataclass(frozen=True)
class ReplayResult:
    """Outcome of a replay. Only "verified" confirms the record; "inconclusive" asserts no claim.

    verdict is the re-derived verdict, or the recorded one when the record is not decisive. It is
    UNAVAILABLE when no solver or adapter was supplied. An inconclusive result never holds SAT or UNSAT.
    unproven: some result in a declared record is only a solver's word, whatever the status and the detail.
    """

    status: Literal["verified", "inconclusive"]
    verdict: Verdict
    detail: str
    unproven: bool = False


ReplayAdapter = Callable[[Mapping[str, Any]], Verdict]

MAX_RECORD_BYTES = 1 << 24  # the line of one record: a replay kit refuses a longer one
# What of a record a pass needs: "records" is all of it.
_NEEDED = {"counts": ("verdict", "with_late", "late", "subject", "source"), "records": ()}
_NEEDED["rows"] = (*_NEEDED["counts"], "reported", "recomputed")
_NEEDED["replay"] = ()  # outcomes, and records only where the caller has to replay them itself
_ROW = ("ref", "source_sha256", "values")  # what a record holds of a row
# A process of the second checker ends its batch at either; the first keeps its answers within leanbridge's limit.
_BATCH_LINES, _BATCH_BYTES = 10_000, 1 << 24
Rows = Mapping[str, Sequence[Mapping[str, Any]]]  # by table: the rows of one unit, each as _ROW
MAX_CHECKED = 10_000  # packs that a session remembers


@dataclass(frozen=True)
class Packs:
    """The packs an index lists, loaded one at a time, as often as they are iterated.

    entries are those of an index, each with sha256. load returns the records of the pack with that digest, after
    hashing its bytes, as Store.get_pack does.

    With path, the packs are on disk, for checked_packs to check in workers: load then returns the bytes, as
    Store.get_pack_bytes does, and path the file of a digest. kit marks the packs of a replay kit. acquired maps
    the sha256 of each source the records may name to its (id, url); None means any. tick is called as workers'
    results are taken. With path, cited collects the source_sha256 of every row in the records that were read.
    under, with path, is replayer(contract): every record of a "lab" claim must then follow from its rows
    (check_held).
    """

    entries: Sequence[Mapping[str, Any]]
    load: Callable[[str], Any]
    path: Callable[[str], Path] | None = None
    kit: bool = False
    acquired: Mapping[str, tuple[str, str]] | None = None
    tick: Callable[[], object] = lambda: None
    workers: Workers = field(default_factory=Workers)
    cited: set[str] = field(default_factory=set)
    under: "Replayer | None" = None

    def __iter__(self) -> Iterator[list[Any]]:
        for entry in self.entries:
            digest = entry["sha256"]
            found = self.load(digest)
            yield found if self.path is None else _parsed(self.path(digest), found, self.kit, checked=False)


def checked_packs(
    packs: Iterable[Sequence[Mapping[str, Any]]],
    *,
    contract: Mapping[str, Any] | None = None,
    listed: Sequence[Mapping[str, Any]] | None = None,
    need: Literal["records", "counts", "rows", "replay"] = "records",
    again: bool = False,
    population: Iterator[tuple[str, str, int]] | None = None,
) -> Iterator[tuple[dict[str, Any], Sequence[Any]]]:
    """Yield (entry, records) for each pack of evidence, in order, after checking it. Nothing else reads evidence.

    packs are lists of sealed records, each checked in full every time. entry is what an index says of a pack:
    claim_id, first and last (unit_refs), records, and sha256, of the records as canonical JSON lines; it is
    computed here, from the records given. contract is the one every record must be made under (None: that of
    the first record). listed are the entries the packs must give, no more and no fewer.

    packs may also be Packs with a path, which Bettong reads from disk itself. Such a pack is checked in full once for packs.workers,
    in one of them, and remembered there by the SHA-256 of its bytes: a later pass reads and hashes the bytes
    again and compares entry, contract, sources, listed and the order across packs. Its records hold only what
    need names: "counts" verdict, subject and source; "rows" also reported and recomputed; "records" everything.
    With packs.under, the full check also holds every "lab" record against its rows (check_held).
    "replay", only for such packs, also replays offline every declared record and every record of a "linear"
    claim, and gives each as (unit_ref, digest, recorded verdict, ReplayResult or the BettongError of its
    replay, or of packs.under.second, the contract's checker, which one process asks about the pack's declared
    records when it is set). Any other record is given whole, for the caller to replay; with again, so is one
    whose replay rests on a solver's word. population, with "replay", gives for each pack in turn the pack of
    rows that its records come from, as (path, sha256, bytes): every record's rows must be exactly the unit's
    rows of its claim's tables there, also for a "lab" claim; else its outcome is that error (evidence_mismatch),
    unless its own replay already gave one.

    Raises ValidationError: the codes of check_evidence; contract_mismatch; duplicate_unit (a claim and unit twice
    in a row); and evidence_mismatch (a pack without records or with two claims, records out of the order of
    (claim_id, unit_ref), a source that is not in packs.acquired, or packs other than listed). The last can come
    after the last pack, so read to the end. Messages give positions only. The errors of iterating or reading
    packs pass through, and those of the workers. No side effects, except that a pack read from disk that passes
    is remembered.
    """
    identity = None
    if contract is not None:
        identity = (contract["investigation"], contract["version"], contract_content_sha256(contract))
    previous: tuple[str, str] | None = None
    number = 0
    found: Iterator[tuple[Any, Any, BettongError | None, Any]]
    if isinstance(packs, Packs) and packs.path is not None:
        found = _read_packs(packs, packs.path, identity, need, again, population)
    elif isinstance(packs, Iterable):
        # identity is read when each pack is taken: by then the first record may have set it.
        found = (
            (*_check_pack(records, at, identity, schema=True), records) for at, records in enumerate(packs)
        )
    else:  # junk given to a gate must be refused, not crash it
        raise _refused("evidence_mismatch", "the evidence is not packs of records")
    # What holds across packs is checked here: a pack by itself cannot show it. first is None when the pack's
    # first record did not pass its own checks.
    for first, entry, error, records in found:
        if first is not None:
            made_under, pair = first
            identity = identity or made_under
            if made_under != identity:
                raise _refused("contract_mismatch", f"pack {number}, record 0: made under another contract")
            if pair == previous:
                raise _refused("duplicate_unit", f"pack {number}, record 0: repeats a claim and unit")
            if previous is not None and pair < previous:
                raise _refused(
                    "evidence_mismatch", f"pack {number}, record 0: out of order, or of another claim"
                )
        if error is not None:
            raise error
        previous = (entry["claim_id"], entry["last"])
        if listed is not None and (number >= len(listed) or listed[number] != entry):
            raise _refused("evidence_mismatch", f"pack {number} is not the one the index lists")
        yield entry, records
        number += 1
    if listed is not None and number != len(listed):
        raise _refused("evidence_mismatch", f"the index lists {len(listed)} packs, and {number} are given")


def _check_pack(
    records: Any,
    number: int,
    identity: tuple[Any, ...] | None,
    *,
    schema: bool,
    held: "Replayer | None" = None,
) -> tuple[tuple[tuple[Any, ...], tuple[str, str]] | None, dict[str, Any] | None, BettongError | None]:
    """The full check of one pack by itself: return (first, entry, error).

    first is (contract, (claim_id, unit_ref)) of record 0 once that passed, so that the caller can hold it
    against the pack before even when a later record is refused. error is returned rather than raised for that
    reason. schema False only for records that were just checked against it. held, the contract's replayer, holds
    every "lab" record against its rows.
    """
    if not isinstance(records, list | tuple):
        return None, None, _refused("evidence_mismatch", f"pack {number} is not a list of records")
    first = None
    try:
        hasher = hashlib.sha256()
        for record in records:
            hasher.update(canonical_json_bytes(record))
            hasher.update(b"\n")
        claim_id = None
        previous: tuple[str, str] | None = None
        for at, record in enumerate(records):
            _check_record(record, schema=schema)
            pair = (record["subject"]["grain"]["claim_id"], record["subject"]["ref"])
            made = made_under(record)
            identity = identity or made
            if made != identity:
                raise _refused(
                    "contract_mismatch", f"pack {number}, record {at}: made under another contract"
                )
            if pair == previous:
                raise _refused("duplicate_unit", f"pack {number}, record {at}: repeats a claim and unit")
            if (previous is not None and pair < previous) or claim_id not in (None, pair[0]):
                raise _refused(
                    "evidence_mismatch", f"pack {number}, record {at}: out of order, or of another claim"
                )
            previous, claim_id = pair, pair[0]
            first = first or (made, pair)
            # A claim the contract lacks is refused by what holds the records against the frame.
            if held is not None and claim_id in held.rules.claims and not _is_declared(record, held):
                check_lab(record, held.rules)
        if previous is None:
            raise _refused("evidence_mismatch", f"pack {number} has no records")
    except BettongError as error:
        return first, None, error
    entry = {
        "claim_id": claim_id,
        "first": records[0]["subject"]["ref"],
        "last": previous[1],
        "records": len(records),
        "sha256": hasher.hexdigest(),
    }
    return first, entry, None


def _read_packs(
    packs: Packs,
    file_of: Callable[[str], Path],
    identity: tuple[Any, ...] | None,
    need: str,
    again: bool,
    population: Iterator[tuple[str, str, int]] | None,
) -> Iterator[tuple[Any, Any, BettongError | None, Any]]:
    """Yield (first, entry, error, records) for each of packs, as _check_pack and checked_packs take them.

    This process reads and hashes every pack before it is used, and only that digest finds or fills
    packs.workers.remembered. A worker reads the file again and refuses other bytes.

    What is remembered of a pack that passed the full check depends only on those bytes: the entry, the contract
    (investigation, version, content hash), each source with the first record that names it, the same for the
    sources of the rows, and whether the rows were held against the records. Never stored.
    """
    keys, remembered = _NEEDED[need], packs.workers.remembered
    under = None if packs.under is None else packs.under.sent()
    replay = again if need == "replay" else None
    asked: deque[tuple[str, str, Any]] = deque()  # (stated digest, digest of the bytes, what was remembered)

    def jobs() -> Iterator[Any]:
        for number, entry in enumerate(packs.entries):
            data = packs.load(entry["sha256"])
            digest = sha256_hex(data)
            known = remembered.get(digest)
            if known is not None and under is not None and not known[4]:
                known = None  # checked without the rules: once more, with them
            if known is not None and packs.acquired is not None:
                _require_acquired(known[2], known[3], packs.acquired)
            asked.append((entry["sha256"], digest, known))
            if known is not None and not keys and replay is None:
                yield None  # nothing for a worker to do
            else:
                path = str(file_of(entry["sha256"]))
                yield (path, digest, len(data), packs.kit, known is not None, keys, number, identity,
                       packs.acquired, under, replay, population and next(population))  # fmt: skip

    # When only records are wanted, a remembered pack is no work for a worker. The stated digests decide only how
    # many processes are started.
    work = sum(entry["sha256"] not in remembered for entry in packs.entries)
    if keys or replay is not None:
        work = len(packs.entries)
    for found in packs.workers.run("check_pack", jobs(), packs=work):
        stated, digest, known = asked.popleft()
        checked: Any
        checked, records, replayed = found or (None, None, None)
        if known is not None:
            entry, made, _, cited, _ = known
            first, error = (made, (entry["claim_id"], entry["first"])), None
        else:
            first, entry, error, sources, cited = checked
            # Bytes that are not the canonical lines of their records are never remembered.
            if error is None and entry["sha256"] == digest:
                if len(remembered) >= MAX_CHECKED:
                    del remembered[next(iter(remembered))]
                remembered[digest] = (entry, first[0], sources, cited, under is not None)
        packs.cited.update(cited)
        # The records stay in this process: parsed here, and not sent.
        if not keys and error is None and (replayed is None or None in replayed):
            data = packs.load(stated)
            if sha256_hex(data) != digest:
                raise _changed(file_of(stated), packs.kit)
            records = _parsed(file_of(stated), data, packs.kit, checked=True)
            if replayed is not None:
                records = [records[at] if item is None else item for at, item in enumerate(replayed)]
        elif replayed is not None:
            records = replayed
        yield first, None if entry is None else dict(entry), error, records
        # Only once the pack is accepted: a refusal that is in hand wins over a budget that has just run out.
        if packs.workers.count > 1:
            packs.tick()


def _check_pack_task(state: Any, job: Any) -> Any:
    """The task "check_pack" of bettong.worker: read one pack, and check it in full unless this is done.

    Returns None for no job, else (what the full check found, or None; the records cut down to keys, or None;
    for replay, one outcome or None per record, else None). Writes nothing.
    """
    if job is None:
        return None
    path, digest, size, kit, checked, keys, number, identity, acquired, sent, replay, population = job
    under = None if sent is None else received(sent)
    try:
        with open(path, "rb") as handle:
            data = handle.read(size + 1)
    except OSError as failure:
        if not kit and isinstance(failure, FileNotFoundError):
            raise _missing_pack(Path(path)) from failure
        raise read_failure(Path(path), failure) from failure
    if sha256_hex(data) != digest:
        raise _changed(Path(path), kit)
    records = _parsed(Path(path), data, kit, checked=checked)
    found = None
    if not checked:
        if acquired is not None:  # before the records are checked
            _require_acquired(
                ((at, r.get("source") if isinstance(r, dict) else None) for at, r in enumerate(records)),
                _cited(records),
                acquired,
            )
        first, entry, error = _check_pack(records, number, identity, schema=not kit, held=under)
        sources: dict[tuple[str, str, str], int] = {}
        if error is None:
            for at, record in enumerate(records):
                source = record["source"]
                sources.setdefault((source["id"], source["url"], source["sha256"]), at)
        named = [(at, {"id": key[0], "url": key[1], "sha256": key[2]}) for key, at in sources.items()]
        found = (first, entry, error, named, _cited(records) if error is None else {})
        if error is not None:
            return found, None, None
    if replay is not None:
        assert under is not None  # checked_packs replays only packs that have it
        outcomes: list[Any] = []
        deadline = under.second[2] if under.second is not None else None

        def check_time() -> None:
            if deadline is not None and time.monotonic() >= deadline:
                raise out_of_time()

        try:
            for record in records:
                check_time()
                outcomes.append(_replay_here(record, under, replay))
            check_time()
            if population is not None:
                for at in _other_rows(records, under.rules, *population):
                    # What a record's own replay already refuses is said first.
                    if (own := outcomes[at]) is None or not isinstance(own[3], BettongError):
                        outcomes[at] = _outcome(records[at], _rows_not_read(at))
            if under.second is not None:
                passed = {
                    at: record
                    for at, (record, own) in enumerate(zip(records, outcomes, strict=True))
                    if _is_declared(record, under) and not (own and isinstance(own[3], BettongError))
                }
                check_time()
                for at, refusal in ask_second(passed, under).items():
                    outcomes[at] = _outcome(records[at], refusal)
        except PolicyDeniedError as expired:
            if expired.code == "budget_exceeded":
                # Only inspect completed results. Starting another replay would exceed the budget.
                completed = (own[3] for own in outcomes if own and isinstance(own[3], BettongError))
                if reported := preferred_failure(completed):
                    raise reported from expired
            raise
        return found, None, outcomes
    return found, [{key: record[key] for key in keys} for record in records] if keys else None, None


def _replay_here(record: Mapping[str, Any], under: "Replayer", again: bool) -> tuple[Any, ...] | None:
    """Return the outcome of one record of a pack that a worker replays, or None to leave it to the caller."""
    if not _is_declared(record, under):
        return None
    result: ReplayResult | BettongError
    try:
        result = replay_declared(record, under, timeout_seconds=None)
    except BettongError as error:
        result = error
    if again and isinstance(result, ReplayResult) and result.unproven:
        return None
    return _outcome(record, result)


def _outcome(record: Mapping[str, Any], result: ReplayResult | BettongError) -> tuple[Any, ...]:
    """Return what a worker says of a record that it replayed."""
    return record["subject"]["ref"], record["digest"], record["verdict"], result


def _other_rows(records: Sequence[Any], rules: "Rules", path: str, digest: str, size: int) -> Iterator[int]:
    """Yield the position of each record whose rows are not, exactly, every row of its unit and claim's tables in
    the pack of rows at path, whose lines are [unit_ref, table, source_sha256, ref, values].
    """
    try:
        with open(path, "rb") as handle:
            data = handle.read(size + 1)
    except OSError as failure:
        if isinstance(failure, FileNotFoundError):
            raise _missing_pack(Path(path)) from failure
        raise read_failure(Path(path), failure) from failure
    if sha256_hex(data) != digest:
        raise _changed(Path(path), False)
    units: dict[str, list[list[Any]]] = {}
    for line in pack_values(Path(path), data):
        units.setdefault(line[0], []).append(line)
    for at, record in enumerate(records):
        held: dict[str, list[dict[str, Any]]] = {
            table: [] for table in rules.claim_tables(record["subject"]["grain"]["claim_id"])
        }
        for _, table, sha256, ref, values in units.get(record["subject"]["ref"], ()):
            if table in held:
                named = dict(zip(rules.tables[table].fields, values, strict=True))
                held[table].append({"ref": ref, "source_sha256": sha256, "values": named})
        if record["rows"] != held:
            yield at


def _rows_not_read(at: int) -> ValidationError:
    return ValidationError(
        f"record {at} of a pack does not hold the rows that the run read",
        code="evidence_mismatch",
        next_action="Run check_population and every phase after it again.",
    )


def _cited(records: Sequence[Any]) -> dict[str, int]:
    """Return the source_sha256 of every row in records, each with the position of the first record that has it.
    What is no record or row is left to the full check.
    """
    found: dict[str, int] = {}
    for at, record in enumerate(records):
        rows = record.get("rows") if isinstance(record, dict) else None
        for table in rows.values() if isinstance(rows, dict) else ():
            for row in table if isinstance(table, list) else ():
                if isinstance(row, dict) and isinstance(sha256 := row.get("source_sha256"), str):
                    found.setdefault(sha256, at)
    return found


def _parsed(path: Path, data: bytes, kit: bool, *, checked: bool) -> list[Any]:
    """Return the records of a pack's bytes. checked: these very bytes have passed the full check."""
    if not kit:
        return pack_values(path, data, canonical=not checked)
    records = []
    for line in data.split(b"\n")[:-1]:  # the kit's reader refused what is no pack
        record = loads_strict(line)
        if not checked:  # before the next line is parsed: what is no record must not add up
            validate_instance("evidence", record)
        records.append(record)
    return records


def _require_acquired(
    sources: Iterable[tuple[int, Any]], cited: Mapping[str, int], acquired: Mapping[str, tuple[str, str]]
) -> None:
    """Refuse the first (position of a record, its source) that names a source the run did not acquire, and then
    the first such source_sha256 of a row, as _cited gives them.
    """
    for at, source in sources:  # what is no source at all is for the full check to refuse
        if not isinstance(source, dict) or not isinstance(sha256 := source.get("sha256"), str):
            continue
        if acquired.get(sha256) != (source.get("id"), source.get("url")):
            raise _not_acquired(at)
    for sha256, at in cited.items():
        if sha256 not in acquired:
            raise _not_acquired(at)


def _not_acquired(at: int) -> ValidationError:
    return ValidationError(
        f"record {at} of a pack names a source that the run did not acquire",
        code="evidence_mismatch",
        next_action="Run check_population and every phase after it again.",
    )


def _missing_pack(path: Path) -> PreconditionError:
    return PreconditionError(
        f"object is not in the store: {path}",
        code="object_missing",
        next_action="Ingest the object again, or correct the digest.",
    )


def _changed(path: Path, kit: bool) -> ValidationError:
    """The refusal of a pack whose file no longer holds the bytes that were read before."""
    return ValidationError(
        f"{path.name} changed while it was read",
        code="kit_digest_mismatch" if kit else "object_corrupt",
        next_action="Keep other processes away from the folder, then run again.",
    )


def public_url(url: str) -> str:
    """Return url in the only two forms that may be recorded, without its query and fragment.

    Accepts an https URL whose authority is a plain ASCII host name with an optional port 443, and the
    label "local:<source id>" for a file supplied from disk, which is returned as it is. The path is kept,
    so it must not hold a secret.

    Raises ValidationError (source_invalid) for anything else, without repeating url. No side effects.
    """
    if isinstance(url, str):
        if _LOCAL_SOURCE.fullmatch(url):
            return url
        if match := _HTTPS_URL.fullmatch(url):
            return match[1]
    raise _source_invalid("source url is neither a plain https URL nor a local source label")


def _after_counts(verdict: Verdict, population: Mapping[str, int]) -> Verdict:
    """Return UNKNOWN for a SAT, UNSAT or TIMEOUT whose expected and observed counts differ."""
    differ = population["expected"] != population["observed"]
    return Verdict.UNKNOWN if differ and verdict in (*DECISIVE, Verdict.TIMEOUT) else verdict


def after_rules(claim: Mapping[str, Any], data: UnitData) -> Verdict:
    """Return what a checker's verdict becomes under the rules, in their order.

    Real data, golden units, negative controls and synthetic cases all go through this: ERROR stays; then
    UNAVAILABLE by the data; then UNKNOWN by the data; then the population counts; then a SAT or UNSAT without
    any recomputed value is UNAVAILABLE. Raises KeyError or ValueError on a claim that is no ClaimResult.
    """
    verdict = Verdict(claim["verdict"])
    if verdict == Verdict.ERROR:
        return verdict
    if data.unavailable:
        return Verdict.UNAVAILABLE
    if data.reason:
        return Verdict.UNKNOWN
    verdict = _after_counts(verdict, claim["population"])
    if verdict in DECISIVE and not any(claim["recomputed"].values()):
        return Verdict.UNAVAILABLE  # only a decision needs values to show
    return verdict


def build_evidence(
    *,
    contract: Mapping[str, Any],
    claim: ClaimResult,
    reported: Mapping[str, str | None],
    source: Mapping[str, Any],
    subject: Mapping[str, Any],
    rows: Rows | None = None,
) -> dict[str, Any]:
    """Return a new sealed, schema-valid evidence record for one checked claim. A record does not say who made
    it: two sessions that reach the same result write the same record.

    Params: contract supplies the version, content hash and claims; claim is the checker's result; reported
    holds the published values as Bettong read them, "table.field" to value or None; source holds id, url, sha256 and ref; subject holds ref (equal to claim's unit_ref) and grain;
    rows are the unit's rows that the checker saw: by table, each {"ref", "source_sha256", "values"} with every
    value as the source's text; none by default.

    The query and fragment of source's url are dropped, because they may carry secrets. When the population
    counts differ, a "population" subclaim records both counts, and SAT, UNSAT and TIMEOUT become UNKNOWN.
    The claim is recorded as "claim_id" in the subject's grain.

    Raises ValidationError: claim_invalid (malformed result, a field ClaimResult does not have, an extra key in
    derivation or a subclaim, unknown claim,
    bad counts, reserved subclaim, a grain that is no object or names another claim, decisive verdict on an
    empty population or without a payload, a claim whose check is "linear" or derivation kind "declared", which
    only Bettong records, rows that are no mapping),
    source_invalid (source is no mapping, or its url is refused by public_url), schema_invalid,
    not_canonical, and the codes of validate_contract. No side effects; no argument is changed
    or shared with the record.
    """
    validate_contract(contract)
    record = partial(
        build_checked_evidence,
        contract=contract,
        content_sha256=contract_content_sha256(contract),
        claim=claim,
        reported=reported,
        source=source,
        subject=subject,
        rows=rows,
    )
    made = record()  # the claim and the rows are checked first
    rules = compile_contract(contract)
    if not rows or made["subject"]["grain"]["claim_id"] not in rules.dates:
        return made
    return record(out=left_out(rules, made["subject"]["grain"]["claim_id"], made["rows"])[0])


def build_checked_evidence(
    *,
    contract: Mapping[str, Any],
    content_sha256: str,
    claim: ClaimResult,
    reported: Mapping[str, str | None],
    source: Mapping[str, Any],
    subject: Mapping[str, Any],
    rows: Rows | None = None,
    validate: bool = True,
    out: list[str] | None = None,
    late: Sequence[str] = (),
    dropped: Sequence[str] = (),
) -> dict[str, Any]:
    """Return what build_evidence returns, for a contract that has passed validate_contract and has
    content_sha256 as its contract_content_sha256. Both are taken as given, so that a run validates once.
    out is what left_out says of a dated claim's rows, which the record names; None for an undated one.
    With validate False the record is not checked against its schema: for a draft, whose final record is.

    Raises the errors of build_evidence, without those of validate_contract. No side effects.
    """
    if not isinstance(source, Mapping):
        raise _source_invalid("source is not a mapping")
    if rows is not None and not isinstance(rows, Mapping):
        raise _claim_invalid("rows is not a mapping")
    claim, reported, source, subject, rows = loads_strict(
        canonical_json_bytes([claim, reported, source, subject, {} if rows is None else rows])
    )
    check_claim(claim, contract, subject)
    verdict, subclaims, population = claim["verdict"], claim["subclaims"], claim["population"]
    if population["expected"] != population["observed"]:
        detail = f"expected {population['expected']}, observed {population['observed']}"
        subclaims = [*subclaims, {"id": "population", "verdict": Verdict.UNKNOWN.value, "detail": detail}]
        verdict = _after_counts(Verdict(verdict), population).value
    with_late = verdict
    verdict = _lab_headline(verdict, late, dropped)
    payload = claim["derivation"]["payload"]
    record = seal_record(
        {
            "schema": "bettong.evidence/6",
            "investigation": contract["investigation"],
            "contract": {
                "version": contract["version"],
                "content_sha256": content_sha256,
            },
            "source": {**source, "url": public_url(source.get("url", ""))},
            "subject": {**subject, "grain": {**subject["grain"], "claim_id": claim["claim_id"]}},
            "reported": reported,
            "recomputed": claim["recomputed"],
            "verdict": verdict,
            "with_late": with_late,
            "late": sorted(late),
            "dropped": sorted(dropped),
            "subclaims": subclaims,
            "assumptions": claim["assumptions"],
            "derivation": {**claim["derivation"], "payload_ref": sha256_hex(payload.encode("utf-8"))},
            "rows": rows,
            **({} if out is None else {"left_out": out}),
        }
    )
    if validate:
        validate_instance("evidence", record)
    return record


def check_evidence(record: Mapping[str, Any]) -> None:
    """Check a record's integrity without deriving its verdict again.

    Checks, in order: the evidence schema, the seal, derivation.payload_ref against the payload, the claim
    named in subject.grain, and that a decisive record has no population subclaim and a non-blank payload.
    Raises ValidationError: schema_invalid, not_canonical, seal_mismatch, payload_mismatch and
    evidence_inconsistent. No side effects.
    """
    _check_record(record, schema=True)


def _check_record(record: Mapping[str, Any], *, schema: bool) -> None:
    """check_evidence; schema False only for a record that was just checked against it."""
    if schema:
        validate_instance("evidence", record)
    if not verify_seal(record):
        raise _refused("seal_mismatch", "evidence digest does not match its content")
    payload = record["derivation"]["payload"]
    if record["derivation"]["payload_ref"] != sha256_hex(payload.encode("utf-8")):
        raise _refused("payload_mismatch", "derivation.payload_ref does not match the payload")
    if not record["subject"]["grain"].get("claim_id"):
        raise _refused("evidence_inconsistent", "subject.grain does not name the claim")
    if any(Verdict(record[key]) in DECISIVE for key in ("verdict", "with_late")) and (
        not payload.strip() or any(item["id"] == "population" for item in record["subclaims"])
    ):
        raise _refused(
            "evidence_inconsistent", "a decisive record has a population mismatch or no derivation payload"
        )


def made_under(record: Mapping[str, Any]) -> tuple[str, int, str]:
    """Return the investigation, version and content hash of the contract that a record was made under."""
    contract = record["contract"]
    return record["investigation"], contract["version"], contract["content_sha256"]


class Replayer(NamedTuple):
    """A contract as the replay of its declared records needs it. Made by replayer, once per session."""

    rules: Rules
    made_under: tuple[str, int, str]  # investigation, version and content hash of the contract
    linear: frozenset[str]  # the ids of the claims whose check is "linear"
    timeout: float  # solver.timeout_seconds of the contract
    packed: bytes  # rules pickled, once, for the workers
    # The contract's checker, when qualification or attestation set it: command, timeout, and when the runtime
    # budget ends by time.monotonic, which every process of the machine reads alike.
    second: tuple[tuple[str, ...], float, float] | None = None

    def sent(self) -> tuple[Any, ...]:
        """Return what a job holds of this, for received in a worker."""
        return self.made_under, self.linear, self.timeout, self.packed, self.second


_KEPT: dict[tuple[str, int, str], Rules] = {}  # in a process that has taken jobs: rules by contract, a few


def received(sent: tuple[Any, ...]) -> Replayer:
    """Return the Replayer of a job, loading each contract's rules once in this process."""
    made_under, linear, timeout, packed, second = sent
    rules = _KEPT.get(made_under)
    if rules is None:
        if len(_KEPT) >= 4:
            del _KEPT[next(iter(_KEPT))]
        rules = _KEPT[made_under] = loads_plain(packed)
    return Replayer(rules, made_under, linear, timeout, packed, second)


def replayer(contract: Mapping[str, Any]) -> Replayer:
    """Compile a contract that has passed validate_contract for replay. No side effects."""
    rules = compile_contract(contract)
    return Replayer(
        rules,
        (contract["investigation"], contract["version"], contract_content_sha256(contract)),
        frozenset(claim["id"] for claim in contract["claims"] if claim["check"] == "linear"),
        contract["solver"]["timeout_seconds"],
        pickle.dumps(rules, pickle.HIGHEST_PROTOCOL),
    )


# Dates: of a claim in rules.dates, only the readings whose documents cover the days of a unit's rows apply.


def left_out(rules: Rules, claim_id: str, rows: Rows) -> tuple[list[str] | None, bool]:
    """Return the readings of a claim that do not apply to one unit's rows, and whether that is because it cannot
    be told (no dated row, or a date that cannot be read), when all are left out. (None, False) for an undated claim.

    The one reading of a "lab" claim is "lab". Raises ValidationError (rule_not_effective: every date is readable and
    no reading applies) and KeyError for rows without a date column. No side effects.
    """
    if claim_id not in rules.dates:
        return None, False
    columns, days = rules.dates[claim_id]
    names = applying(
        rules,
        claim_id,
        ((table, name, row["values"][name]) for table, name in columns for row in rows.get(table, ())),
    )
    every = [reading for reading, _, _ in days]
    if names is None:
        return every, True
    if not names:
        raise not_effective(claim_id, "the dates of one unit's rows")
    return [reading for reading in every if reading not in names], False


def not_effective(claim_id: str, dates: str) -> ValidationError:
    return ValidationError(
        f"no reading of claim {claim_id} applies on {dates}",
        code="rule_not_effective",
        next_action="Leave these units out of the population, or make a new contract version with the documents "
        "that were in force then.",
    )


def dated_rules(rules: Rules, claim_id: str, out: list[str] | None) -> Rules:
    """Return rules in which a "linear" claim has only the readings not left out, of which there is at least one."""
    if not out:
        return rules
    return only_readings(rules, claim_id, [r.id for r in rules.claims[claim_id].readings if r.id not in out])


# The decision of a "linear" claim whose dates cannot be told: no reading is decided.
NO_DATE: dict[str, Any] = {"verdict": "UNKNOWN", "reason": "no_date", "review": [], "readings": []}


def read_rows(rules: Rules, claim_id: str, rows: Rows, *, entries: bool = True) -> UnitData:
    """Return what rules.read_unit makes of rows as a record holds them. Raises what read_unit raises."""
    return read_unit(
        rules,
        claim_id,
        {
            table: [{"ref": row["ref"], "values": row["values"]} for row in found]
            for table, found in rows.items()
        },
        entries=entries,
    )


def check_held(record: Mapping[str, Any], rules: Rules) -> UnitData:
    """Refuse a record that does not follow from the rows it holds, and return what those rows say.

    The grain names the claim and nothing else, the rows are of exactly the claim's tables, one of them holds a
    row of a reported table, reported is what they say, and the source is that of the published row. What the data allow a verdict to be is after_rules' for a "lab" record, and declared_verdict's
    for a declared one: the caller's to compare.

    A record of a dated claim names in "left_out" the readings that its rows' dates leave out, and no other record
    has it. With no readable date the data returned have a reason, "no_date" if no other.

    Raises ValidationError: rows_invalid, evidence_inconsistent (grain, published row, source, left_out),
    verdict_mismatch (reported), claim_unknown, unit_too_large and rule_not_effective.
    """
    claim_id, rows = record["subject"]["grain"]["claim_id"], record["rows"]
    if record["subject"]["grain"] != {"claim_id": claim_id}:  # nobody checks what else it might say
        raise _refused("evidence_inconsistent", "the grain holds more than the claim")
    if set(rows) != set(rules.claim_tables(claim_id)):
        raise _refused("rows_invalid", "the rows are not of the tables that the claim uses")
    if not any(found and rules.tables[table].reported for table, found in rows.items()):
        raise _refused("evidence_inconsistent", "no reported table has a row, so nothing was published")
    data = read_rows(rules, claim_id, rows, entries=False)
    published = published_row(rules, rows)
    assert published is not None  # there is a row
    source = record["source"]
    if (source["sha256"], source["ref"]) != (published["source_sha256"], published["ref"]):
        raise _refused("evidence_inconsistent", "the source is not that of the record's rows")
    if record["reported"] != data.reported:
        raise _refused("verdict_mismatch", "the record does not follow from its rows")
    out, undated = left_out(rules, claim_id, rows)
    allowed = {r.id for r in rules.claims[claim_id].readings} or {"lab"}
    if (
        record["late"] != sorted(set(record["late"]))
        or record["dropped"] != sorted(set(record["dropped"]))
        or not set(record["late"]) <= allowed
    ):
        raise _refused("evidence_inconsistent", "invalid lateness sets")
    if record.get("left_out") != out:
        raise _refused("evidence_inconsistent", "left_out is not what the dates of the record's rows say")
    return replace(data, reason=data.reason or "no_date") if undated else data


def _lab_headline(verdict: str, late: Sequence[str], dropped: Sequence[str]) -> str:
    if late and verdict in ("SAT", "UNSAT", "TIMEOUT"):
        return "UNKNOWN"
    if dropped and verdict == "UNSAT":
        return "UNKNOWN"
    return verdict


def check_lab(record: Mapping[str, Any], rules: Rules) -> None:
    """check_held for a record of a "lab" claim, and its verdict, which the rules must leave as it is
    (verdict_mismatch).
    """
    data, verdict = check_held(record, rules), Verdict(record["with_late"])
    # The same rules as the check's. A record holds no population: a mismatch is in its subclaims, which
    # check_evidence does not let stand beside a decisive verdict.
    claim = {**record, "verdict": record["with_late"], "population": {"expected": 0, "observed": 0}}
    if after_rules(claim, data) != verdict or record["verdict"] != _lab_headline(
        record["with_late"], record["late"], record["dropped"]
    ):
        raise _refused("verdict_mismatch", "the record does not follow from its rows")


def preferred_failure(errors: Iterable[BettongError]) -> BettongError | None:
    """A completed contradiction invalidates an attestation. Otherwise keep the first substantive failure."""
    first = None
    for error in errors:
        if error.code == "verdict_mismatch":
            return error
        if first is None and error.code not in NOT_JUDGED:
            first = error
    return first


def out_of_time() -> PolicyDeniedError:
    """The refusal of work that the runtime budget cut short: what is left undone is not UNKNOWN."""
    return PolicyDeniedError(
        "the runtime budget ran out while units were decided",
        code="budget_exceeded",
        next_action="Stop, or raise budgets.max_runtime_seconds in a new contract version.",
    )


def published_row(rules: Rules, rows: Rows) -> Mapping[str, Any] | None:
    """Return the row whose source a record names: the first of a reported table, else the first; None without
    rows. Tables are taken in the order of their ids.
    """
    tables = sorted(rows, key=lambda table: (not rules.tables[table].reported, table))
    return next((row for table in tables for row in rows[table]), None)


def declared_verdict(data: UnitData, decision: Mapping[str, Any]) -> Verdict:
    """Return the verdict of a "linear" claim: UNAVAILABLE when a number the claim needs is not there, else that
    of the decision. check_population, golden units, controls and every replay take it from here.
    """
    return Verdict.UNAVAILABLE if data.unavailable else Verdict(decision["verdict"])


def _values(rows: Rows) -> dict[str, list[Mapping[str, str]]]:
    return {table: [row["values"] for row in found] for table, found in rows.items()}


def _overall_decision(decision: Mapping[str, Any]) -> str:
    entries = decision["readings"]
    if any(entry["result"] == "fits" for entry in entries):
        return "SAT"
    if any(entry["result"] == "undecided" for entry in entries):
        return "UNKNOWN"
    return "UNSAT"


def _timely_data(rules: Rules, claim_id: str, rows: Rows, data: UnitData, late: Sequence[str]) -> UnitData:
    if not late:
        return data
    subset = timely_rules(rules, claim_id, late)
    if subset is None:
        return replace(data, unavailable=False)
    return read_rows(subset, claim_id, rows, entries=False)


def decide_record(
    under: Replayer,
    claim_id: str,
    unit_ref: str,
    rows: Rows,
    sources: Mapping[str, Mapping[str, str]],
    *,
    timeout_seconds: float,
    late: Sequence[str] = (),
    dropped: Sequence[str] = (),
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Decide one "linear" claim for one unit and return (its sealed evidence record, the decision).

    rows holds the rows of each table of the claim, one of them at least, and sources the id, url and sha256 of
    each source they name. No lab code runs. timeout_seconds below the contract's is what the runtime budget
    leaves: a solver that times out then is budget_exceeded. Raises the errors of rules.decide and read_unit, and
    BettongError (internal) when check_decision refuses the decision, which is a defect.
    """
    data = read_rows(under.rules, claim_id, rows, entries=False)
    out, undated = left_out(under.rules, claim_id, rows)
    if undated:
        decision = dict(NO_DATE)
        timely_data = data
    else:
        rules = dated_rules(under.rules, claim_id, out)
        applicable_late = [name for name in late if name not in (out or ())]
        timely_data = _timely_data(under.rules, claim_id, rows, data, late)
        decision = decide(
            rules,
            claim_id,
            _values(rows),
            timeout_seconds=timeout_seconds,
            late=applicable_late,
            dropped=dropped,
        )
        if timeout_seconds < under.timeout and solver_work(decision)[1]:
            raise out_of_time()
        if not check_decision(
            rules, claim_id, _values(rows), decision, late=applicable_late, dropped=dropped
        ):
            raise BettongError(
                "a decision did not pass its own check",
                code="internal",
                next_action="Report this as a fault.",
            )
    published = published_row(under.rules, rows)
    assert published is not None
    source = sources[published["source_sha256"]]
    investigation, version, content_sha256 = under.made_under
    payload = canonical_json_bytes(decision).decode("utf-8")
    record = seal_record(
        {
            "schema": "bettong.evidence/6",
            "investigation": investigation,
            "contract": {"version": version, "content_sha256": content_sha256},
            "source": {**source, "url": public_url(source["url"]), "ref": published["ref"]},
            "subject": {"ref": unit_ref, "grain": {"claim_id": claim_id}},
            "reported": data.reported,
            "recomputed": {},
            "verdict": declared_verdict(timely_data, decision).value,
            "with_late": (
                "UNAVAILABLE"
                if data.unavailable
                else (_overall_decision(decision) if not undated else "UNKNOWN")
            ),
            "late": sorted(late),
            "dropped": sorted(dropped),
            "subclaims": [],
            "assumptions": [],
            "derivation": {
                "kind": "declared",
                "payload": payload,
                "payload_ref": sha256_hex(payload.encode("utf-8")),
            },
            "rows": {
                table: [{key: row[key] for key in _ROW} for row in found] for table, found in rows.items()
            },
            **({} if out is None else {"left_out": out}),
        }
    )
    validate_instance("evidence", record)
    return record, decision


def ask_second(records: Mapping[int, Mapping[str, Any]], under: Replayer) -> dict[int, BettongError]:
    """Give under.second, the contract's checker, every certificate of declared records that replayed without a
    refusal. records maps any number to a record. It runs as few processes as the batch limits allow.

    Returns the refusal of each record that did not pass: verdict_mismatch (a certificate is not accepted), or the
    errors of leanbridge.check_lines for every record of a process that gave no answers. A process gets at most the
    runtime left: raises PolicyDeniedError (budget_exceeded) when none is left, or it gave no answers in less than
    the contract's timeout.
    """
    assert under.second is not None
    command, timeout_seconds, ends = under.second
    refused: dict[int, BettongError] = {}
    lines: list[bytes] = []
    owners: list[int] = []
    size = 0

    def ask() -> None:
        limit = min(timeout_seconds, ends - time.monotonic())
        if limit <= 0:
            raise preferred_failure(refused.values()) or out_of_time()
        try:
            answers = check_lines(command, limit, lines)
        except BettongError as error:
            if error.code == "redecider_failed" and limit < timeout_seconds and time.monotonic() >= ends:
                raise (preferred_failure(refused.values()) or out_of_time()) from error
            for at in owners:
                refused.setdefault(at, error)  # an earlier batch may already have disproved this record
        else:
            for at, accepted in zip(owners, answers, strict=True):
                if not accepted:
                    refused[at] = _refused(
                        "verdict_mismatch",
                        "the re-decider does not accept a certificate of a declared record",
                    )
        lines.clear()
        owners.clear()

    for at, record in records.items():
        if time.monotonic() >= ends:
            raise preferred_failure(refused.values()) or out_of_time()
        claim_id = record["subject"]["grain"]["claim_id"]
        decision = loads_strict(record["derivation"]["payload"])
        for line in checker_questions(under.rules, claim_id, _values(record["rows"]), decision):
            lines.append(line)
            owners.append(at)
            size += len(line)
            if len(lines) >= _BATCH_LINES or size >= _BATCH_BYTES:
                ask()
                size = 0
    if lines:
        ask()
    return refused


def _is_declared(record: Mapping[str, Any], under: Replayer | None) -> bool:
    """Tell whether Bettong has to replay a record itself: a declared one, or one of a "linear" claim."""
    if record["derivation"]["kind"] == "declared":
        return True
    return under is not None and record["subject"]["grain"]["claim_id"] in under.linear


def replay_declared(
    record: Mapping[str, Any],
    under: Replayer,
    *,
    timeout_seconds: float | None,
    spent: list[int] | None = None,
) -> ReplayResult:
    """Replay a record that has passed check_evidence and is declared, or of a "linear" claim.

    Everything it states is derived again from its rows under the contract's rules: the decision is checked
    (rules.replay_decision, which with timeout_seconds decides again what rests on a solver's word, and without it
    imports no solver), and the verdict, the reported values and the source must be what the rows say.
    "verified" only for SAT and UNSAT. The detail is "" or "unproven" (some result is only a solver's word) for a
    verified one, and for an inconclusive one the reason of an UNKNOWN, "unproven" or "missing_data"; the result's
    unproven says whether some result is only a solver's word, also where the detail says something else.

    Raises ValidationError: contract_mismatch (made under another contract), evidence_inconsistent (not declared,
    not a "linear" claim, or a source that is not that of its rows), rows_invalid (not the tables and fields of
    the claim) and verdict_mismatch (verdict, reported values, decision or a list that a declared record leaves
    empty do not follow from the rows, or a payload that is not the canonical JSON of its decision). Raises the
    errors of rules.decide when it decides again, and PolicyDeniedError (budget_exceeded) as decide_record does.
    spent, a list, receives the number of problems that deciding again gave the solver.
    """
    claim_id = record["subject"]["grain"]["claim_id"]
    if made_under(record) != under.made_under:
        raise _refused("contract_mismatch", "the record was made under another contract")
    if record["derivation"]["kind"] != "declared" or claim_id not in under.linear:
        raise _refused(
            "evidence_inconsistent",
            'a claim whose check is "linear" has declared records, and no other claim has them',
        )
    data, rows = check_held(record, under.rules), record["rows"]
    payload, decision = record["derivation"]["payload"], None
    if len(payload) <= MAX_DECISION_BYTES:  # before it is parsed
        try:
            decision = loads_strict(payload)
        except ValidationError:
            pass  # no decision at all, which the check below refuses
    redone: list[dict[str, Any]] = []
    out = record.get("left_out")  # check_held has held it against the rows
    if out is not None and len(out) == len(under.rules.dates[claim_id][1]):  # no date: nothing is decided
        status, reason = ("inconclusive", "no_date") if decision == NO_DATE else ("mismatch", "")
        timely_data = data
    else:
        rules = dated_rules(under.rules, claim_id, out)
        applicable_late = [name for name in record["late"] if name not in (out or ())]
        timely_data = _timely_data(under.rules, claim_id, rows, data, record["late"])
        status, reason = replay_decision(
            rules,
            claim_id,
            _values(rows),
            decision,
            timeout_seconds=timeout_seconds,
            redone=redone,
            late=applicable_late,
            dropped=record["dropped"],
        )
    if redone:
        calls, slow = solver_work(redone[0])
        if spent is not None:
            spent.append(calls)
        assert timeout_seconds is not None
        if slow and timeout_seconds < under.timeout:
            raise out_of_time()
    unfounded = _refused("verdict_mismatch", "the record does not follow from its rows")
    if status == "mismatch":
        raise unfounded
    assert isinstance(decision, dict)  # nothing else passes the check
    if canonical_json_bytes(decision).decode("utf-8") != payload:
        raise unfounded
    if (
        record["verdict"] != declared_verdict(timely_data, decision).value
        or record["with_late"]
        != (
            "UNAVAILABLE"
            if data.unavailable
            else ("UNKNOWN" if decision == NO_DATE else _overall_decision(decision))
        )
        or record["recomputed"]
        or record["subclaims"]
        or record["assumptions"]
    ):
        raise unfounded
    word = rests_on_a_solver(decision)
    if timely_data.unavailable:  # shown by the timely data, whatever the decision rests on
        return ReplayResult("inconclusive", Verdict.UNAVAILABLE, "missing_data", word)
    outcome: Literal["verified", "inconclusive"] = "verified" if status == "verified" else "inconclusive"
    return ReplayResult(outcome, Verdict(record["verdict"]), reason, word)


def replay_evidence(
    record: Mapping[str, Any],
    *,
    solver: Solver | None = None,
    adapter: ReplayAdapter | None = None,
    timeout_seconds: float = 30,
    contract: Mapping[str, Any] | None = None,
) -> ReplayResult:
    """Check a record's integrity with check_evidence, then derive its verdict again from its payload.

    Params: solver re-runs "smtlib" payloads, with timeout_seconds; adapter is the lab's re-decider for
    "lean-input" and "exact" payloads and receives a copy of the whole record. contract is the record's contract,
    which a "declared" record needs: without it the result is inconclusive. Such a record is checked against its
    own rows (replay_declared), with no solver and no adapter. With contract, a record made under another contract
    is refused, a record of a "linear" claim that is not declared too, and a "lab" record must follow from its rows
    (check_held). Whether source, subject.ref and each row's ref and source_sha256 are those of the source, a record
    alone cannot tell: a run compares them with its sources and rows.

    Returns "verified" only when a decisive verdict was derived again and equals the recorded one. The
    result is "inconclusive" when the record is not decisive, the needed solver or adapter is absent, it
    returned no decisive Verdict, or it raised a non-Bettong exception (only its type name is kept).

    Raises ValidationError: invalid_timeout, schema_invalid, not_canonical, seal_mismatch, payload_mismatch,
    evidence_inconsistent (no claim_id in the grain, or a decisive record with a population mismatch or no
    payload) and verdict_mismatch; for a declared record, those of replay_declared; with contract, those of
    validate_contract, contract_mismatch and check_held. Bettong errors from the solver or adapter pass through.
    No side effects of its own.
    """
    check_timeout(timeout_seconds)
    check_evidence(record)
    under = None
    if contract is not None:
        validate_contract(contract)
        under = replayer(contract)
        if made_under(record) != under.made_under:
            raise _refused("contract_mismatch", "the record was made under another contract")
        if not _is_declared(record, under):
            check_lab(record, under.rules)
    return replay_checked(
        record, solver=solver, adapter=adapter, timeout_seconds=timeout_seconds, under=under
    )


def replay_checked(
    record: Mapping[str, Any],
    *,
    solver: Solver | None = None,
    adapter: ReplayAdapter | None = None,
    timeout_seconds: float = 30,
    under: Replayer | None = None,
    again: bool = False,
    spent: list[int] | None = None,
    raw_lab: bool = False,
) -> ReplayResult:
    """replay_evidence for a record that has just passed check_evidence, as those of checked_packs have. under is
    replayer(contract). again decides once more what a declared record takes on a solver's word, and spent is
    replay_declared's. A "lab" record is not held against its rows here: checked_packs and replay_evidence do.
    raw_lab returns a verified with_late verdict for lab records, for internal gates only.
    """
    if _is_declared(record, under):
        if under is None:
            return ReplayResult("inconclusive", Verdict.UNAVAILABLE, "declared replay needs the contract")
        limit = timeout_seconds if again else None
        return replay_declared(record, under, timeout_seconds=limit, spent=spent)
    derivation = record["derivation"]
    kind, payload = derivation["kind"], derivation["payload"]
    if record["verdict"] != _lab_headline(record["with_late"], record["late"], record["dropped"]):
        raise _refused("verdict_mismatch", "the headline does not follow from lateness")
    headline = Verdict(record["verdict"])
    recorded = Verdict(record["with_late"])
    if recorded not in DECISIVE:
        return ReplayResult("inconclusive", headline, "the record holds no decisive verdict")

    detail = ""
    try:
        if kind == "smtlib":
            if solver is None:
                return ReplayResult("inconclusive", Verdict.UNAVAILABLE, "smtlib replay needs a solver")
            result = solver(payload, timeout_seconds)
            verdict, detail = result.verdict, result.detail
        else:
            if adapter is None:
                return ReplayResult(
                    "inconclusive", Verdict.UNAVAILABLE, f"{kind} replay needs the lab's adapter"
                )
            verdict = adapter(deepcopy(record))  # lab code must not alter the record being checked
    except BettongError:
        raise
    except Exception as error:  # lab code may raise anything, and its message may hold data
        return ReplayResult("inconclusive", Verdict.ERROR, f"{kind} replay raised {type(error).__name__}")
    if not isinstance(verdict, Verdict):
        return ReplayResult("inconclusive", Verdict.ERROR, f"{kind} replay did not return a Verdict")
    if verdict not in DECISIVE:
        return ReplayResult("inconclusive", verdict, detail)
    if verdict != recorded:
        raise _refused("verdict_mismatch", f"record says {recorded}, but replay derived {verdict}")
    if headline not in DECISIVE and not raw_lab:
        return ReplayResult("inconclusive", headline, "the headline holds no decisive verdict")
    return ReplayResult("verified", verdict, detail)


def check_claim(claim: Any, contract: Mapping[str, Any], subject: Any) -> None:
    """Refuse a checker's result that is not a ClaimResult of the subject, a claim of the contract.

    Raises ValidationError (claim_invalid), naming fields and positions only. No side effects.
    """
    fields = claim if isinstance(claim, dict) else {}
    wrong = [name for name, kind in _CLAIM_TYPES.items() if not isinstance(fields.get(name), kind)]
    if wrong:
        raise _claim_invalid(f"missing or wrongly typed fields: {', '.join(wrong)}")
    problems = []
    if claim.keys() - _CLAIM_TYPES.keys():  # not named: a checker could put data in a name
        raise _claim_invalid("it has fields that a ClaimResult does not have")
    if claim["verdict"] not in Verdict:
        problems.append("$.verdict: unknown verdict")
    population = claim["population"]
    # type() rather than isinstance, because True is an int
    counts_ok = all(type(count) is int and count >= 0 for count in population.values())
    if set(population) != {"expected", "observed"} or not counts_ok:
        problems.append("$.population: needs exactly expected and observed, as non-negative integers")
    if not isinstance(claim["derivation"].get("payload"), str):
        problems.append("$.derivation.payload: must be a string")
    if claim["derivation"].keys() - {"kind", "payload"}:  # not named, here and below: a name could be data
        problems.append("$.derivation: has a field other than kind and payload")
    if any(
        isinstance(item, dict) and item.keys() - {"id", "verdict", "detail"} for item in claim["subclaims"]
    ):
        problems.append("$.subclaims: has a field other than id, verdict and detail")
    # By position: the schema would name the keys inside such a value, and a name could be data.
    if not isinstance(claim["derivation"].get("kind", ""), str):
        problems.append("$.derivation.kind: must be a string")
    problems.extend(
        f"$.subclaims[{at}]: has a value that is not text"
        for at, item in enumerate(claim["subclaims"])
        if isinstance(item, dict) and not all(isinstance(value, str) for value in item.values())
    )
    problems.extend(
        f"$.assumptions[{at}]: not text"
        for at, item in enumerate(claim["assumptions"])
        if not isinstance(item, str)
    )
    declared = next((item for item in contract["claims"] if item["id"] == claim["claim_id"]), None)
    if declared is None:
        problems.append("$.claim_id: not a claim of the contract")
    elif declared.get("check") == "linear":
        problems.append('$.claim_id: Bettong decides a claim whose check is "linear", not a checker')
    if claim["derivation"].get("kind") == "declared":
        problems.append('$.derivation.kind: "declared" is what Bettong records itself')
    if any(isinstance(item, dict) and item.get("id") == "population" for item in claim["subclaims"]):
        problems.append('$.subclaims: the id "population" is reserved')
    if not isinstance(subject, dict) or subject.get("ref") != claim["unit_ref"]:
        problems.append("$.unit_ref: differs from the subject ref")
    grain = subject.get("grain") if isinstance(subject, dict) else None
    if not isinstance(grain, dict) or grain.get("claim_id", claim["claim_id"]) != claim["claim_id"]:
        problems.append("$.claim_id: the subject grain is not an object, or names another claim")
    raise_problems("claim result", problems, code="claim_invalid", next_action=_FIX_CHECKER)
    decisive = _after_counts(Verdict(claim["verdict"]), population) in DECISIVE
    if decisive and not claim["derivation"]["payload"].strip():
        raise _claim_invalid("a decisive verdict needs a derivation payload")
    if decisive and population["expected"] == 0:
        raise _claim_invalid("an empty population cannot decide a claim: use UNAVAILABLE")


def checker_missing() -> BlockedError:
    """Return the refusal of a "lab" claim without a checker."""
    return BlockedError(
        'the contract has a claim whose check is "lab", and no checker is supplied',
        code="checker_missing",
        next_action="Supply Adapters.checker, then run the phase again.",
    )


def _claim_invalid(problem: str) -> ValidationError:
    return ValidationError(
        f"claim result is invalid: {problem}", code="claim_invalid", next_action=_FIX_CHECKER
    )


def _source_invalid(problem: str) -> ValidationError:
    return ValidationError(
        problem,
        code="source_invalid",
        next_action='Supply a plain https URL without credentials, or "local:<source id>" for a local file.',
    )


def _refused(code: str, message: str) -> ValidationError:
    return ValidationError(
        message, code=code, next_action="Do not use this record. Rebuild the evidence from its source."
    )
