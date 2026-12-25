"""Evidence records: building sealed ones from a checker's result, and replaying them offline (SPEC 7.3)."""

import re
from collections.abc import Callable, Mapping, Sequence
from copy import deepcopy
from dataclasses import dataclass
from typing import Any, Literal, TypedDict, get_origin, get_type_hints

import bettong
from bettong.canonical import canonical_json_bytes, loads_strict, seal_record, sha256_hex, verify_seal
from bettong.contracts import contract_content_sha256, validate_contract
from bettong.errors import BettongError, ValidationError
from bettong.ledger import Actor
from bettong.schemas import raise_problems, validate_instance
from bettong.solver import DECISIVE, Solver, Verdict, check_timeout


class ClaimResult(TypedDict):
    """What a lab's checker returns for one claim about one unit.

    reported and recomputed map field names to strings, or to None when the value is unavailable.
    subclaims hold id, verdict and detail; the id "population" is reserved. derivation holds kind
    ("smtlib", "lean-input" or "exact") and payload. population holds the counts expected and observed.
    """

    unit_ref: str
    claim_id: str
    verdict: str
    reported: dict[str, str | None]
    recomputed: dict[str, str | None]
    subclaims: list[dict[str, str]]
    assumptions: list[str]
    tolerances_applied: list[str]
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


def build_evidence(
    *,
    contract: Mapping[str, Any],
    claim: ClaimResult,
    source: Mapping[str, Any],
    subject: Mapping[str, Any],
    actor: Actor,
    git_revision: str,
    refs: Sequence[str] = (),
) -> dict[str, Any]:
    """Return a new sealed, schema-valid evidence record for one checked claim.

    Params: contract supplies the version, content hash, claims and tolerances; claim is the checker's
    result; source holds id, url, sha256 and ref; subject holds ref (equal to claim's unit_ref) and grain;
    git_revision is the consumer's revision; refs are digests of related evidence or assets.

    The query and fragment of source's url are dropped, because they may carry secrets. When the population
    counts differ, a "population" subclaim records both counts and any verdict but ERROR becomes UNKNOWN.
    The claim is recorded as "claim_id" in the subject's grain.

    Raises ValidationError: claim_invalid (malformed result, unknown claim, tolerance of no or another claim,
    bad counts, reserved subclaim, a grain that is no object or names another claim, decisive verdict on an
    empty population or without a payload, refs that are no sequence of strings),
    source_invalid (source is no mapping, or its url is refused by public_url), schema_invalid,
    not_canonical, and the codes of validate_contract. No side effects; no argument is changed
    or shared with the record.
    """
    validate_contract(contract)
    if not isinstance(source, Mapping):
        raise _source_invalid("source is not a mapping")
    if isinstance(refs, str) or not isinstance(refs, Sequence) or not all(isinstance(r, str) for r in refs):
        raise _claim_invalid("refs is not a sequence of strings")
    claim, source, subject, refs = loads_strict(canonical_json_bytes([claim, source, subject, list(refs)]))
    _check_claim(claim, contract, subject)
    verdict, subclaims, population = claim["verdict"], claim["subclaims"], claim["population"]
    if population["expected"] != population["observed"]:
        counts = f"expected {population['expected']}, observed {population['observed']}"
        detail = f"{counts}; the checker returned {verdict}"
        subclaims = [*subclaims, {"id": "population", "verdict": Verdict.UNKNOWN.value, "detail": detail}]
        if verdict != Verdict.ERROR:  # an error must keep the unit blocked, not merely inconclusive
            verdict = Verdict.UNKNOWN.value
    payload = claim["derivation"]["payload"]
    if verdict in DECISIVE and not payload.strip():
        raise _claim_invalid("a decisive verdict needs a derivation payload")
    if verdict in DECISIVE and population["expected"] == 0:
        raise _claim_invalid("an empty population cannot decide a claim: use UNAVAILABLE")
    record = seal_record(
        {
            "schema": "bettong.evidence/1",
            "investigation": contract["investigation"],
            "contract": {
                "version": contract["version"],
                "content_sha256": contract_content_sha256(contract),
            },
            "validator": {
                "package": "bettong",
                "version": bettong.__version__,
                "git_revision": git_revision,
                "actor": actor.to_dict(),
            },
            "source": {**source, "url": public_url(source.get("url", ""))},
            "subject": {**subject, "grain": {**subject["grain"], "claim_id": claim["claim_id"]}},
            "reported": claim["reported"],
            "recomputed": claim["recomputed"],
            "verdict": verdict,
            "subclaims": subclaims,
            "assumptions": claim["assumptions"],
            "tolerances_applied": claim["tolerances_applied"],
            "derivation": {**claim["derivation"], "payload_ref": sha256_hex(payload.encode("utf-8"))},
            "refs": refs,
        }
    )
    validate_instance("evidence", record)
    return record


def check_evidence(record: Mapping[str, Any]) -> None:
    """Check a record's integrity without deriving its verdict again.

    Checks, in order: the evidence schema, the seal, derivation.payload_ref against the payload, the claim
    named in subject.grain, and that a decisive record has no population subclaim and a non-blank payload.
    Raises ValidationError: schema_invalid, not_canonical, seal_mismatch, payload_mismatch and
    evidence_inconsistent. No side effects.
    """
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


def _check_claim(claim: Any, contract: Mapping[str, Any], subject: Any) -> None:
    fields = claim if isinstance(claim, dict) else {}
    wrong = [name for name, kind in _CLAIM_TYPES.items() if not isinstance(fields.get(name), kind)]
    if wrong:
        raise _claim_invalid(f"missing or wrongly typed fields: {', '.join(wrong)}")
    problems = []
    if claim["verdict"] not in Verdict:
        problems.append("$.verdict: unknown verdict")
    population = claim["population"]
    # type() rather than isinstance, because True is an int
    counts_ok = all(type(count) is int and count >= 0 for count in population.values())
    if set(population) != {"expected", "observed"} or not counts_ok:
        problems.append("$.population: needs exactly expected and observed, as non-negative integers")
    if not isinstance(claim["derivation"].get("payload"), str):
        problems.append("$.derivation.payload: must be a string")
    if claim["claim_id"] not in [item["id"] for item in contract["claims"]]:
        problems.append("$.claim_id: not a claim of the contract")
    allowed = [item["id"] for item in contract["tolerances"] if item["claim_id"] == claim["claim_id"]]
    for index, tolerance_id in enumerate(claim["tolerances_applied"]):
        if tolerance_id not in allowed:
            problems.append(f"$.tolerances_applied[{index}]: not a tolerance of this claim")
    if any(isinstance(item, dict) and item.get("id") == "population" for item in claim["subclaims"]):
        problems.append('$.subclaims: the id "population" is reserved')
    if not isinstance(subject, dict) or subject.get("ref") != claim["unit_ref"]:
        problems.append("$.unit_ref: differs from the subject ref")
    grain = subject.get("grain") if isinstance(subject, dict) else None
    if not isinstance(grain, dict) or grain.get("claim_id", claim["claim_id"]) != claim["claim_id"]:
        problems.append("$.claim_id: the subject grain is not an object, or names another claim")
    raise_problems("claim result", problems, code="claim_invalid", next_action=_FIX_CHECKER)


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
