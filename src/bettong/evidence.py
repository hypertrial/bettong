"""Evidence records and packs: building sealed records from a checker's result, reading them, replaying them."""

import hashlib
import re
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from copy import deepcopy
from dataclasses import dataclass
from typing import Any, Literal, TypedDict, get_origin, get_type_hints

from bettong.canonical import canonical_json_bytes, loads_strict, seal_record, sha256_hex, verify_seal
from bettong.contracts import contract_content_sha256, validate_contract
from bettong.errors import BettongError, ValidationError
from bettong.rules import UnitData
from bettong.schemas import raise_problems, validate_instance
from bettong.solver import DECISIVE, Solver, Verdict, check_timeout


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
# Digests of the packs whose records passed the schema, the one slow check. Never stored. A changed record changes
# the digest of its pack, so it is checked again.
SCHEMA_CHECKED: set[str] = set()


@dataclass(frozen=True)
class Packs:
    """The packs an index lists, loaded one at a time, as often as they are iterated.

    entries are those of an index, each with sha256. load returns the records of the pack with that digest, after
    hashing its bytes, as Store.get_pack does.
    """

    entries: Sequence[Mapping[str, Any]]
    load: Callable[[str], list[Any]]

    def __iter__(self) -> Iterator[list[Any]]:
        return (self.load(entry["sha256"]) for entry in self.entries)


def checked_packs(
    packs: Iterable[Sequence[Mapping[str, Any]]],
    *,
    contract: Mapping[str, Any] | None = None,
    listed: Sequence[Mapping[str, Any]] | None = None,
) -> Iterator[tuple[dict[str, Any], Sequence[Mapping[str, Any]]]]:
    """Yield (entry, records) for each pack of evidence, in order, after checking it. Nothing else reads evidence.

    packs are lists of sealed records. entry is what an index says of a pack: claim_id, first and last (unit_refs),
    records, and sha256, of the records as canonical JSON lines; it is computed here, from the records given.
    contract is the one every record must be made under (None: that of the first record). listed are the entries
    the packs must give, no more and no fewer.

    Raises ValidationError: the codes of check_evidence; contract_mismatch; duplicate_unit (a claim and unit twice
    in a row); and evidence_mismatch (a pack without records or with two claims, records out of the order of
    (claim_id, unit_ref), or packs other than listed). The last can come after the last pack, so read to the end.
    Messages give positions only. The errors of iterating packs pass through. No side effects, except that the
    digest of a pack that passes the schema is remembered in SCHEMA_CHECKED.
    """
    identity = None
    if contract is not None:
        identity = (contract["investigation"], contract["version"], contract_content_sha256(contract))
    previous: tuple[str, str] | None = None
    number = 0
    if not isinstance(packs, Iterable):  # junk given to a gate must be refused, not crash it
        raise _refused("evidence_mismatch", "the evidence is not packs of records")
    for records in packs:
        if not isinstance(records, list | tuple):
            raise _refused("evidence_mismatch", f"pack {number} is not a list of records")
        hasher = hashlib.sha256()
        for record in records:
            hasher.update(canonical_json_bytes(record))
            hasher.update(b"\n")
        digest = hasher.hexdigest()
        schema = digest not in SCHEMA_CHECKED
        claim_id = None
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
        if previous is None or claim_id is None:
            raise _refused("evidence_mismatch", f"pack {number} has no records")
        SCHEMA_CHECKED.add(digest)
        entry = {
            "claim_id": claim_id,
            "first": records[0]["subject"]["ref"],
            "last": previous[1],
            "records": len(records),
            "sha256": digest,
        }
        if listed is not None and (number >= len(listed) or listed[number] != entry):
            raise _refused("evidence_mismatch", f"pack {number} is not the one the index lists")
        yield entry, records
        number += 1
    if listed is not None and number != len(listed):
        raise _refused("evidence_mismatch", f"the index lists {len(listed)} packs, and {number} are given")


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
    """check_evidence; schema False only for a record of a pack in SCHEMA_CHECKED."""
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
