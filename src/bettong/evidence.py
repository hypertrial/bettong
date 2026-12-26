"""Evidence records and packs: building sealed records from a checker's result, reading them, replaying them."""

import hashlib
import re
from collections import deque
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from copy import deepcopy
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, TypedDict, get_origin, get_type_hints

from bettong.canonical import (
    canonical_json_bytes,
    loads_strict,
    read_failure,
    seal_record,
    sha256_hex,
    verify_seal,
)
from bettong.contracts import contract_content_sha256, validate_contract
from bettong.errors import BettongError, ValidationError
from bettong.rules import UnitData
from bettong.schemas import raise_problems, validate_instance
from bettong.solver import DECISIVE, Solver, Verdict, check_timeout
from bettong.store import pack_values
from bettong.worker import Workers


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
    """

    status: Literal["verified", "inconclusive"]
    verdict: Verdict
    detail: str


ReplayAdapter = Callable[[Mapping[str, Any]], Verdict]

MAX_RECORD_BYTES = 1 << 24  # the line of one record: a replay kit refuses a longer one
# What of a record a pass needs: "records" is all of it.
_NEEDED = {"counts": ("verdict", "subject", "source"), "records": ()}
_NEEDED["rows"] = (*_NEEDED["counts"], "reported", "recomputed")
MAX_CHECKED = 10_000  # packs that a session remembers


@dataclass(frozen=True)
class Packs:
    """The packs an index lists, loaded one at a time, as often as they are iterated.

    entries are those of an index, each with sha256. load returns the records of the pack with that digest, after
    hashing its bytes, as Store.get_pack does.

    With path, the packs are on disk, for checked_packs to check in workers: load then returns the bytes, as
    Store.get_pack_bytes does, and path the file of a digest. kit marks the packs of a replay kit. acquired maps
    the sha256 of each source the records may name to its (id, url); None means any. tick is called as workers'
    results are taken.
    """

    entries: Sequence[Mapping[str, Any]]
    load: Callable[[str], Any]
    path: Callable[[str], Path] | None = None
    kit: bool = False
    acquired: Mapping[str, tuple[str, str]] | None = None
    tick: Callable[[], object] = lambda: None
    workers: Workers = field(default_factory=Workers)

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
    need: Literal["records", "counts", "rows"] = "records",
) -> Iterator[tuple[dict[str, Any], Sequence[Mapping[str, Any]]]]:
    """Yield (entry, records) for each pack of evidence, in order, after checking it. Nothing else reads evidence.

    packs are lists of sealed records, each checked in full every time. entry is what an index says of a pack:
    claim_id, first and last (unit_refs), records, and sha256, of the records as canonical JSON lines; it is
    computed here, from the records given. contract is the one every record must be made under (None: that of
    the first record). listed are the entries the packs must give, no more and no fewer.

    packs may also be Packs with a path, which Bettong reads from disk itself. Such a pack is checked in full once for packs.workers,
    in one of them, and remembered there by the SHA-256 of its bytes: a later pass reads and hashes the bytes
    again and compares entry, contract, sources, listed and the order across packs. Its records hold only what
    need names: "counts" verdict, subject and source; "rows" also reported and recomputed; "records" everything.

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
        found = _read_packs(packs, packs.path, identity, need)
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
    records: Any, number: int, identity: tuple[Any, ...] | None, *, schema: bool
) -> tuple[tuple[tuple[Any, ...], tuple[str, str]] | None, dict[str, Any] | None, BettongError | None]:
    """The full check of one pack by itself: return (first, entry, error).

    first is (contract, (claim_id, unit_ref)) of record 0 once that passed, so that the caller can hold it
    against the pack before even when a later record is refused. error is returned rather than raised for that
    reason. schema False only for records that were just checked against it.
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
            under = record["contract"]
            made_under = (record["investigation"], under["version"], under["content_sha256"])
            identity = identity or made_under
            if made_under != identity:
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
            first = first or (made_under, pair)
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
    packs: Packs, file_of: Callable[[str], Path], identity: tuple[Any, ...] | None, need: str
) -> Iterator[tuple[Any, Any, BettongError | None, Any]]:
    """Yield (first, entry, error, records) for each of packs, as _check_pack and checked_packs take them.

    This process reads and hashes every pack before it is used, and only that digest finds or fills
    packs.workers.remembered. A worker reads the file again and refuses other bytes.

    What is remembered of a pack that passed the full check depends only on those bytes: the entry, the contract
    (investigation, version, content hash) and each source with the first record that names it. Never stored.
    """
    keys, remembered = _NEEDED[need], packs.workers.remembered
    asked: deque[tuple[str, str, Any]] = deque()  # (stated digest, digest of the bytes, what was remembered)

    def jobs() -> Iterator[Any]:
        for number, entry in enumerate(packs.entries):
            data = packs.load(entry["sha256"])
            digest = sha256_hex(data)
            known = remembered.get(digest)
            if known is not None and packs.acquired is not None:
                _require_acquired(known[2], packs.acquired)
            asked.append((entry["sha256"], digest, known))
            if known is not None and not keys:
                yield None  # nothing for a worker to do
            else:
                path = str(file_of(entry["sha256"]))
                yield (path, digest, len(data), packs.kit, known is not None, keys, number, identity,
                       packs.acquired)  # fmt: skip

    # When only records are wanted, a remembered pack is no work for a worker. The stated digests decide only how
    # many processes are started.
    work = len(packs.entries) if keys else sum(entry["sha256"] not in remembered for entry in packs.entries)
    for found in packs.workers.run("check_pack", jobs(), packs=work):
        stated, digest, known = asked.popleft()
        checked: Any
        checked, records = found or (None, None)
        if known is not None:
            entry, under, _ = known
            first, error = (under, (entry["claim_id"], entry["first"])), None
        else:
            first, entry, error, sources = checked
            # Bytes that are not the canonical lines of their records are never remembered.
            if error is None and entry["sha256"] == digest:
                if len(remembered) >= MAX_CHECKED:
                    del remembered[next(iter(remembered))]
                remembered[digest] = (entry, first[0], sources)
        if not keys and error is None:  # the records stay in this process: parsed here, and not sent
            data = packs.load(stated)
            if sha256_hex(data) != digest:
                raise _changed(file_of(stated), packs.kit)
            records = _parsed(file_of(stated), data, packs.kit, checked=True)
        yield first, None if entry is None else dict(entry), error, records
        # Only once the pack is accepted: a refusal that is in hand wins over a budget that has just run out.
        if packs.workers.count > 1:
            packs.tick()


def _check_pack_task(state: Any, job: Any) -> Any:
    """The task "check_pack" of bettong.worker: read one pack, and check it in full unless this is done.

    Returns None for no job, else (what the full check found, or None; the records cut down to keys, or None).
    Writes nothing.
    """
    if job is None:
        return None
    path, digest, size, kit, checked, keys, number, identity, acquired = job
    try:
        with open(path, "rb") as handle:
            data = handle.read(size + 1)
    except OSError as failure:
        raise read_failure(Path(path), failure) from failure
    if sha256_hex(data) != digest:
        raise _changed(Path(path), kit)
    records = _parsed(Path(path), data, kit, checked=checked)
    found = None
    if not checked:
        if acquired is not None:  # before the records are checked
            _require_acquired(
                ((at, r.get("source") if isinstance(r, dict) else None) for at, r in enumerate(records)),
                acquired,
            )
        first, entry, error = _check_pack(records, number, identity, schema=not kit)
        sources: dict[tuple[str, str, str], int] = {}
        if error is None:
            for at, record in enumerate(records):
                source = record["source"]
                sources.setdefault((source["id"], source["url"], source["sha256"]), at)
        named = [(at, {"id": key[0], "url": key[1], "sha256": key[2]}) for key, at in sources.items()]
        found = (first, entry, error, named)
        if error is not None:
            return found, None
    return found, [{key: record[key] for key in keys} for record in records] if keys else None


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


def _require_acquired(sources: Iterable[tuple[int, Any]], acquired: Mapping[str, tuple[str, str]]) -> None:
    """Refuse the first (position of a record, its source) that names a source the run did not acquire."""
    for at, source in sources:  # what is no source at all is for the full check to refuse
        if not isinstance(source, dict) or not isinstance(sha256 := source.get("sha256"), str):
            continue
        if acquired.get(sha256) != (source.get("id"), source.get("url")):
            raise ValidationError(
                f"record {at} of a pack names a source that the run did not acquire",
                code="evidence_mismatch",
                next_action="Run check_population and every phase after it again.",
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
    refs: Sequence[str] = (),
) -> dict[str, Any]:
    """Return a new sealed, schema-valid evidence record for one checked claim. A record does not say who made
    it: two sessions that reach the same result write the same record.

    Params: contract supplies the version, content hash and claims; claim is the checker's result; reported
    holds the published values as Bettong read them, "table.field" to value or None; source holds id, url, sha256 and ref; subject holds ref (equal to claim's unit_ref) and grain;
    refs are digests of related evidence or assets.

    The query and fragment of source's url are dropped, because they may carry secrets. When the population
    counts differ, a "population" subclaim records both counts, and SAT, UNSAT and TIMEOUT become UNKNOWN.
    The claim is recorded as "claim_id" in the subject's grain.

    Raises ValidationError: claim_invalid (malformed result, a field ClaimResult does not have, an extra key in
    derivation or a subclaim, unknown claim,
    bad counts, reserved subclaim, a grain that is no object or names another claim, decisive verdict on an
    empty population or without a payload, refs that are no sequence of strings),
    source_invalid (source is no mapping, or its url is refused by public_url), schema_invalid,
    not_canonical, and the codes of validate_contract. No side effects; no argument is changed
    or shared with the record.
    """
    validate_contract(contract)
    return build_checked_evidence(
        contract=contract,
        content_sha256=contract_content_sha256(contract),
        claim=claim,
        reported=reported,
        source=source,
        subject=subject,
        refs=refs,
    )


def build_checked_evidence(
    *,
    contract: Mapping[str, Any],
    content_sha256: str,
    claim: ClaimResult,
    reported: Mapping[str, str | None],
    source: Mapping[str, Any],
    subject: Mapping[str, Any],
    refs: Sequence[str] = (),
    validate: bool = True,
) -> dict[str, Any]:
    """Return what build_evidence returns, for a contract that has passed validate_contract and has
    content_sha256 as its contract_content_sha256. Both are taken as given, so that a run validates once.
    With validate False the record is not checked against its schema: for a draft, whose final record is.

    Raises the errors of build_evidence, without those of validate_contract. No side effects.
    """
    if not isinstance(source, Mapping):
        raise _source_invalid("source is not a mapping")
    if isinstance(refs, str) or not isinstance(refs, Sequence) or not all(isinstance(r, str) for r in refs):
        raise _claim_invalid("refs is not a sequence of strings")
    claim, reported, source, subject, refs = loads_strict(
        canonical_json_bytes([claim, reported, source, subject, list(refs)])
    )
    check_claim(claim, contract, subject)
    verdict, subclaims, population = claim["verdict"], claim["subclaims"], claim["population"]
    if population["expected"] != population["observed"]:
        detail = f"expected {population['expected']}, observed {population['observed']}"
        subclaims = [*subclaims, {"id": "population", "verdict": Verdict.UNKNOWN.value, "detail": detail}]
        verdict = _after_counts(Verdict(verdict), population).value
    payload = claim["derivation"]["payload"]
    record = seal_record(
        {
            "schema": "bettong.evidence/4",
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
            "subclaims": subclaims,
            "assumptions": claim["assumptions"],
            "derivation": {**claim["derivation"], "payload_ref": sha256_hex(payload.encode("utf-8"))},
            "refs": refs,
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
    if Verdict(record["verdict"]) in DECISIVE and (
        not payload.strip() or any(item["id"] == "population" for item in record["subclaims"])
    ):
        raise _refused(
            "evidence_inconsistent", "a decisive record has a population mismatch or no derivation payload"
        )


def replay_evidence(
    record: Mapping[str, Any],
    *,
    solver: Solver | None = None,
    adapter: ReplayAdapter | None = None,
    timeout_seconds: float = 30,
) -> ReplayResult:
    """Check a record's integrity with check_evidence, then derive its verdict again from its payload.

    Params: solver re-runs "smtlib" payloads, with timeout_seconds; adapter is the lab's re-decider for
    "lean-input" and "exact" payloads and receives a copy of the whole record.

    Returns "verified" only when a decisive verdict was derived again and equals the recorded one. The
    result is "inconclusive" when the record is not decisive, the needed solver or adapter is absent, it
    returned no decisive Verdict, or it raised a non-Bettong exception (only its type name is kept).

    Raises ValidationError: invalid_timeout, schema_invalid, not_canonical, seal_mismatch, payload_mismatch,
    evidence_inconsistent (no claim_id in the grain, or a decisive record with a population mismatch or no
    payload) and verdict_mismatch. Bettong errors from the solver or adapter pass through. No side effects
    of its own.
    """
    check_timeout(timeout_seconds)
    check_evidence(record)
    return replay_checked(record, solver=solver, adapter=adapter, timeout_seconds=timeout_seconds)


def replay_checked(
    record: Mapping[str, Any],
    *,
    solver: Solver | None = None,
    adapter: ReplayAdapter | None = None,
    timeout_seconds: float = 30,
) -> ReplayResult:
    """replay_evidence for a record that has just passed check_evidence, as those of checked_packs have."""
    derivation = record["derivation"]
    kind, payload = derivation["kind"], derivation["payload"]
    recorded = Verdict(record["verdict"])
    if recorded not in DECISIVE:
        return ReplayResult("inconclusive", recorded, "the record holds no decisive verdict")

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
    if claim["claim_id"] not in [item["id"] for item in contract["claims"]]:
        problems.append("$.claim_id: not a claim of the contract")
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
