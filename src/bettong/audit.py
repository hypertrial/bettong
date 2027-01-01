"""Audit reports: verdict tallies recounted from evidence packs, and coverage gates."""

from collections import Counter
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from fractions import Fraction
from itertools import pairwise
from typing import Any, Literal

from bettong.canonical import digest_of
from bettong.contracts import contract_content_sha256
from bettong.documents import compile_contract
from bettong.errors import BettongError, ValidationError
from bettong.evidence import checked_packs
from bettong.exact import parse_rational
from bettong.headline import Headline
from bettong.rules import tested_numbers
from bettong.schemas import validate_instance
from bettong.second import listed_sha256

Checked = Iterable[tuple[Mapping[str, Any], Sequence[Mapping[str, Any]]]]  # what checked_packs yields

COUNT_FOR: dict[str, str] = {
    "SAT": "compatible",
    "UNSAT": "contradictory",
    "UNKNOWN": "inconclusive",
    "TIMEOUT": "inconclusive",
    "UNAVAILABLE": "unavailable",
    "ERROR": "blocked",
}
FRAME_KIND: dict[str, str] = {  # the audit frame kind that belongs to each contract mode
    "exploratory": "discovery",
    "frozen": "confirmation",
    "prospective": "prospective",
}
COUNT_NAMES = (
    "expected",
    "processed",
    "compatible",
    "contradictory",
    "inconclusive",
    "unavailable",
    "missing",
    "blocked",
)


class ReaderCounts:
    """Recount the raw lab verdicts and rows required for each timely decision, independently of coverage."""

    def __init__(self, contract: Mapping[str, Any]):
        self.rules = compile_contract(contract)
        self.lab: Counter[str] = Counter()
        self.excluded: Counter[tuple[str, str]] = Counter()

    def add(self, key: str, record: Mapping[str, Any]) -> None:
        claim = self.rules.claims[key]
        if not claim.readings:
            self.lab[key] += int(record["with_late"] in ("SAT", "UNSAT"))
        elif record["late"] and record["verdict"] in ("SAT", "UNSAT"):
            required = {
                table
                for reading in claim.readings
                if reading.id not in record["late"]
                for table in reading.tables
            }
            for table in claim.tables:
                if table not in required:
                    self.excluded[key, table] += 1


class Joins:
    """Hold every row of each "tested_by" table against the rows that its member claim tested.

    A member unit belongs to the unit of the total claim whose unit_ref, followed by "/", starts its own. Per link,
    one digest for each member unit and for each joined row is kept. The result does not depend on the order of the
    records.
    """

    def __init__(self, contract: Mapping[str, Any]):
        self.links: list[_Link] = []
        linked = [table for table in contract["tables"] if "tested_by" in table]
        if not linked:
            return
        rules = compile_contract(contract)
        for table in linked:
            member = table["tested_by"]
            (reported,) = (name for name in rules.claim_tables(member) if rules.tables[name].reported)
            # A "linear" member pins its numbers by its readings; a "lab" member's record has to show them, under
            # "table.field", or under "field" when no other table of its fields has one of that name.
            claim = rules.claims[member]
            numbers = tuple(
                (
                    name,
                    (f"{reported}.{name}",)
                    if any(other != reported and field == name for other, field in claim.fields)
                    else (f"{reported}.{name}", name),
                    rules.tables[reported].fields[name].missing,
                )
                for name in (() if claim.readings else sorted(tested_numbers(rules, table["id"])))
            )
            self.links += [
                _Link(total, table["id"], member, reported, numbers)
                for total, claim in rules.claims.items()
                if table["id"] in claim.tables
            ]

    def add(self, claim_id: str, record: Mapping[str, Any]) -> None:
        unit = record["subject"]["ref"]
        for link in self.links:
            if claim_id == link.member:
                rows = record["rows"].get(link.reported, ())
                digest = _row_digest(rows[0]) if len(rows) == 1 else None
                link.odd += digest is None
                verdict = record["verdict"]
                # A matched joined row has the values of this row: both have one digest.
                if (
                    verdict == "SAT"
                    and len(rows) == 1
                    and not all(
                        _recomputed_as_row(record["recomputed"], keys, rows[0]["values"][name], missing)
                        for name, keys, missing in link.numbers
                    )
                ):
                    verdict = "UNKNOWN"
                link.members[unit] = digest, verdict
            elif claim_id == link.total:
                held = [_row_digest(row) for row in record["rows"].get(link.table, ())]
                link.repeated += len(held) - len(set(held))
                link.totals[unit] = set(held), record["verdict"] == "SAT"

    def failures(self) -> list[dict[str, str]]:
        failures = []
        for link in self.links:
            name = f"table {link.table!r} of claim {link.total!r}, tested by claim {link.member!r}"
            digests = [digest for digest, _ in link.members.values() if digest is not None]
            shared = len(digests) - len(set(digests))
            matched: set[tuple[str, str]] = set()  # (total unit, row digest)
            orphans = absent = 0
            under_sat = []
            for unit, (digest, verdict) in link.members.items():
                owners = [
                    unit[:at] for at, mark in enumerate(unit) if mark == "/" and unit[:at] in link.totals
                ]
                if len(owners) != 1:
                    orphans += 1
                elif digest is not None:
                    rows, sat = link.totals[owners[0]]
                    if digest not in rows:
                        absent += 1
                        continue
                    matched.add((owners[0], digest))
                    if sat:
                        under_sat.append(verdict)
            unmatched = sum(len(rows) for rows, _ in link.totals.values()) - len(matched)
            if unmatched or absent or orphans or shared or link.repeated or link.odd:
                action = (
                    f"Make {name}, hold exactly the tested rows: {unmatched} rows match no member of their unit, "
                    f"{link.repeated} rows are repeated, {shared} member units repeat a row, {absent} member rows "
                    f"are absent, {orphans} member units are under no unit or several of the total and "
                    f"{link.odd} do not hold one row."
                )
                failures.append({"code": "join_mismatch", "next_action": action})
                continue
            if undecided := sum(found not in ("SAT", "UNSAT") for found in under_sat):
                action = f"Decide the members of {name}: {undecided} are undecided under a compatible total."
                failures.append({"code": "join_undecided", "next_action": action})
            if contradicted := under_sat.count("UNSAT"):
                action = f"Do not rely on {name}: {contradicted} members are contradicted under a compatible total."
                failures.append({"code": "join_contradicted", "next_action": action})
        return failures


def _recomputed_as_row(
    recomputed: Mapping[str, Any], keys: tuple[str, ...], text: str, missing: frozenset[str]
) -> bool:
    """Whether a "lab" record recomputed the number that its row holds as text, under one of keys, and every value
    it gives under them is exactly that number.
    """
    found = [recomputed[key] for key in keys if key in recomputed]
    try:
        held = parse_rational(text)
        return text not in missing and bool(found) and all(parse_rational(value) == held for value in found)
    except ValidationError:  # null or not a number
        return False


@dataclass
class _Link:
    total: str
    table: str
    member: str
    reported: str
    numbers: tuple[tuple[str, tuple[str, ...], frozenset[str]], ...]  # name, keys, missing codes
    members: dict[str, tuple[str | None, str]] = field(default_factory=dict)  # unit: row digest, verdict
    totals: dict[str, tuple[set[str], bool]] = field(default_factory=dict)  # unit: row digests, whether SAT
    repeated: int = 0
    odd: int = 0


def _row_digest(row: Mapping[str, Any]) -> str:
    return digest_of([row["source_sha256"], row["ref"], row["values"]])  # the text, never its numbers


def recount(
    contract: Mapping[str, Any],
    packs: Checked,
    expected: Mapping[str, int],
    *,
    reader_counts: ReaderCounts | None = None,
    joins: Joins | None = None,
) -> dict[str, dict[str, Any]]:
    """Return the eight counts of each claim of contract, in the contract's order, counted from the packs.

    packs are those of checked_packs, and expected the number of pairs each claim has to cover. Each record counts
    once under COUNT_FOR. missing is expected less the records, negative when there are more records than that.
    Each claim also has "check", the contract's "linear" or "lab": whose word its verdicts are.
    If supplied, reader_counts counts decisive lab outputs before filtering out late readings, and joins is fed
    every record, whose rows it needs.
    Raises ValidationError (out_of_frame: a pack of a claim that the contract does not have) and the errors of
    checked_packs. No side effects.
    """
    claims: dict[str, dict[str, Any]] = {
        claim["id"]: {**dict.fromkeys(COUNT_NAMES, 0), "check": claim["check"]}
        for claim in contract["claims"]
    }
    for entry, records in packs:
        counts = claims.get(entry["claim_id"])
        if counts is None:
            raise _out_of_frame("a record is for a claim that the contract does not have")
        for record in records:
            if reader_counts is not None:
                reader_counts.add(entry["claim_id"], record)
            if joins is not None:
                joins.add(entry["claim_id"], record)
            counts[COUNT_FOR[record["verdict"]]] += 1
            counts["processed"] += 1
    for claim_id, counts in claims.items():
        counts["expected"] = expected.get(claim_id, 0)
        counts["missing"] = counts["expected"] - counts["processed"]
    return claims


def recount_frame(
    contract: Mapping[str, Any], packs: Checked, expected_refs: Collection[tuple[str, str]]
) -> dict[str, dict[str, Any]]:
    """Return what recount returns, against the frame expected_refs, of (claim_id, unit_ref) pairs.

    missing is the expected pairs with no record, so expected equals compatible + contradictory + inconclusive +
    unavailable + missing + blocked by construction. Raises ValidationError: duplicate_unit (a pair repeated in
    expected_refs), out_of_frame (a record, or an expected pair, that the frame or the contract does not have),
    and the errors of checked_packs. No side effects.
    """
    frame = sorted(expected_refs)
    if any(first == second for first, second in pairwise(frame)):
        raise ValidationError(
            "expected units repeat",
            code="duplicate_unit",
            next_action="List each expected unit exactly once.",
        )
    expected = Counter(claim_id for claim_id, _ in frame)
    if not expected.keys() <= {claim["id"] for claim in contract["claims"]}:
        raise _out_of_frame("an expected pair names a claim that the contract does not have")
    return recount(contract, _within(packs, frame), expected)


def _within(packs: Checked, frame: Sequence[tuple[str, str]]) -> Checked:
    """Pass the packs on, after checking that each record is for a pair of the sorted frame."""
    pairs = iter(frame)  # walked once: the records are strictly increasing
    for entry, records in packs:
        for record in records:
            pair = (entry["claim_id"], record["subject"]["ref"])
            if next((found for found in pairs if found >= pair), None) != pair:
                raise _out_of_frame("a record is for a unit outside the expected frame")
        yield entry, records


def build_audit(
    *,
    contract: Mapping[str, Any],
    frame: Mapping[str, Any],
    evidence: Iterable[Sequence[Mapping[str, Any]]],
    expected_refs: Collection[tuple[str, str]],
    inputs: Mapping[str, str],
    made_by: Mapping[str, Any],
    second_reader: Mapping[str, Any] | Callable[[], Mapping[str, Any]],
    example: Mapping[str, Any] | None = None,
    history: Mapping[str, Any] | None = None,
    restrictions: Sequence[Mapping[str, Any]] = (),
    inspect_pack: Callable[[Sequence[Mapping[str, Any]]], None] | None = None,
) -> dict[str, Any]:
    """Return an audit report built from packs of sealed evidence records.

    evidence gives the packs in the order of their index, read once; checked_packs says what each must be. made_by
    says who made them: package, version, git_revision and actor. frame gives kind and window; expected is set to
    the number of expected_refs of each claim. counts is the total over all pairs, claims the counts of each
    claim, and packs the index entry of each pack. second_reader is what the second reader agreed on:
    {"program_sha256", "rows" by table, "pairs" by claim, "verdicts": by "lab" claim agreed, second_decides and
    first_decides}, or {"none_because"}; or a function that returns it, called once the evidence has been counted.
    It is not checked here; gate_failures holds it against the contract. documents are the contract's, without
    their files' names. example is what the ledger and compare_readers know of the worked example: {"sha256"} with
    cases, reviewers, no_near_miss and, for a pinned version, other_session and refused; None: what the contract
    says alone. gate_failures holds its sha256 or none_because against the contract.
    restrictions lists the effective licences and disclosure rules. verdict_totals separates all six statuses.
    history supplies ledger-derived facts copied into the headline after counting; None gives an empty map.
    inspect_pack, if given, runs once for each fully checked pack as it is counted.
    The result is validated against the audit-report schema.
    Raises ValidationError: the errors of recount_frame and schema_invalid. No side effects.
    """
    entries: list[Mapping[str, Any]] = []
    headline = Headline(contract)
    totals = dict.fromkeys(COUNT_FOR, 0)

    def listed() -> Checked:
        for entry, records in checked_packs(evidence, contract=contract, need="records"):
            entries.append(entry)
            if inspect_pack is not None:
                inspect_pack(records)
            for record in records:
                totals[record["verdict"]] += 1
                headline.add(entry["claim_id"], record)
            yield entry, records

    claims = recount_frame(contract, listed(), expected_refs)
    audit = {
        "schema": "bettong.audit-report/7",
        "headline": headline.result(history),
        "ledger_bound": history is not None,
        "restricted": bool(restrictions),
        "restrictions": list(restrictions),
        "verdict_totals": totals,
        "investigation": contract["investigation"],
        "contract_content_sha256": contract_content_sha256(contract),
        "frame": {**frame, "expected": {claim_id: counts["expected"] for claim_id, counts in claims.items()}},
        "counts": _total(claims),
        "claims": claims,
        "packs": entries,
        "made_by": dict(made_by),
        "inputs": dict(inputs),
        "second_reader": dict(second_reader() if callable(second_reader) else second_reader),
        "documents": _documents(contract),
        "example": dict(_example_of(contract) if example is None else example),
    }
    validate_instance("audit-report", audit)
    return audit


def _documents(contract: Mapping[str, Any]) -> list[dict[str, Any]]:
    kept = ("id", "title", "sha256", "text_sha256", "from", "to")
    return [{name: entry[name] for name in kept} for entry in contract["documents"]]


def _example_of(contract: Mapping[str, Any]) -> dict[str, Any]:
    return {name: value for name, value in contract["example"].items() if name != "file"}


def check_coverage(
    audit: Mapping[str, Any],
    contract: Mapping[str, Any],
    evidence: Iterable[Sequence[Mapping[str, Any]]],
    expected_refs: Collection[tuple[str, str]],
) -> None:
    """Hard-fail an audit that does not cover its frame, or has a claim covered below the contract minimum.

    Counts are recomputed from the packs of evidence, which must be those that audit.packs lists, with
    recount_frame, and all stored counts must equal them. Checks, in order: the errors of recount_frame,
    count_mismatch (counts, claims or frame.expected), contract_mismatch (contract_content_sha256, or
    investigation) and claim_coverage_below_minimum (a claim without a decided unit, or below
    promotion.min_coverage on its own). Raises ValidationError with the first code that fails. The audit should
    already pass validate_instance. No side effects.
    """
    packs = checked_packs(evidence, contract=contract, listed=audit["packs"], need="counts")
    claims = recount_frame(contract, packs, expected_refs)
    for problem in _coverage_problems(audit, contract, claims):
        raise problem


def audit_failures(
    audit: Mapping[str, Any], contract: Mapping[str, Any], evidence: Iterable[Sequence[Mapping[str, Any]]]
) -> list[dict[str, str]]:
    """Return every gate that the audit fails under contract, as {"code", "next_action"}; empty when it passes.

    Params: an audit that passes validate_instance, a contract that passes validate_contract, and the packs that
    audit.packs lists. Everything is counted from the packs, never read from the stored counts. Without the real
    unit list, frame.expected says how many pairs each claim has to cover.

    Evidence that cannot be counted gives only one failure, with the code of recount or checked_packs. Otherwise
    the failures are those of gate_failures. No failed gate is raised, and what stops the reading of the packs
    without judging them (object_corrupt, and any error that is no ValidationError) passes through. No side effects.
    """
    try:
        joins = Joins(contract)
        need: Literal["records", "counts"] = "records" if joins.links else "counts"  # a join reads the rows
        packs = checked_packs(evidence, contract=contract, listed=audit["packs"], need=need)
        reader_counts = ReaderCounts(contract)
        claims = recount(
            contract, packs, audit["frame"]["expected"], reader_counts=reader_counts, joins=joins
        )
    except ValidationError as error:
        if error.code == "object_corrupt":  # a damaged store is no finding about the evidence
            raise
        return [failure_from(error)]
    return gate_failures(audit, contract, claims, reader_counts=reader_counts, joins=joins)


def gate_failures(
    audit: Mapping[str, Any],
    contract: Mapping[str, Any],
    claims: Mapping[str, Mapping[str, int]],
    *,
    reader_counts: ReaderCounts | None = None,
    readers_checked: bool = True,
    joins: Joins | None = None,
) -> list[dict[str, str]]:
    """Return what audit_failures returns, given claims as recount counted them from the audit's packs.

    Codes: those of check_coverage after its recount; missing_units (also an audit without records);
    blocked_units; inconclusive_overrun (against promotion.max_inconclusive); contract_mismatch, also for a frame
    kind that is not FRAME_KIND of the contract's mode, and for a second_reader that is not the contract's: the
    reason it gives, or the digest of its files, its tables, the expected pairs of each claim and the "lab" claims,
    and for documents or an example that are not the contract's;
    audit_mismatch, for its counts of rows and verdicts that the claims cannot have; and second_reader_undecided
    (unless the contract is exploratory) when a "lab" pair was decided by one reader only.

    A contract with a "tested_by" table also has join_mismatch, join_undecided and join_contradicted, from joins,
    which recount fed; without joins it has join_unchecked, unless readers_checked is False, which only a caller
    that fails anyway passes. Contradictory units never fail a gate, except as join_contradicted. No side effects.
    """
    counts = _total(claims)
    failures = [failure_from(problem) for problem in _coverage_problems(audit, contract, claims)]
    kind, limit = FRAME_KIND[contract["mode"]], contract["promotion"]["max_inconclusive"]
    if audit["frame"]["kind"] != kind:
        failures.append(
            {"code": "contract_mismatch", "next_action": f"Rebuild the audit with frame kind {kind!r}."}
        )
    stated = _example_of(contract)
    kept = {name: audit["example"].get(name) for name in stated}
    example = audit["example"]
    incomplete = contract["mode"] != "exploratory" and (
        example.get("other_session") is not True
        or not example.get("cases")
        or not {"reviewers", "no_near_miss", "refused"} <= example.keys()
    )
    if audit["documents"] != _documents(contract) or kept != stated or incomplete:
        action = "Rebuild the audit with the contract's documents and worked example."
        failures.append({"code": "contract_mismatch", "next_action": action})
    if all(failure["code"] != "count_mismatch" for failure in failures):  # else its pairs say nothing
        failures += _second_failures(audit["second_reader"], contract, claims, reader_counts, readers_checked)
    if joins is not None:
        failures += joins.failures()
    elif readers_checked and any("tested_by" in table for table in contract["tables"]):
        action = "Check the audit with its packs: the rows of a tested_by table were not compared."
        failures.append({"code": "join_unchecked", "next_action": action})
    if any(found["missing"] > 0 for found in claims.values()) or not counts["processed"]:
        failures.append(
            {
                "code": "missing_units",
                "next_action": f"Audit every expected unit. Only {counts['processed']} have a record.",
            }
        )
    if counts["blocked"]:
        failures.append(
            {
                "code": "blocked_units",
                "next_action": f"Fix the errors of {counts['blocked']} units and check them again.",
            }
        )
    if counts["inconclusive"] > limit:
        failures.append(
            {
                "code": "inconclusive_overrun",
                "next_action": f"Decide more units: {counts['inconclusive']} are inconclusive, "
                f"above the maximum of {limit}.",
            }
        )
    return failures


def failure_from(error: BettongError) -> dict[str, str]:
    """Return error as a gate failure. It has no message field, so next_action carries the message too."""
    return {"code": error.code, "next_action": f"{error.next_action} ({error.message})"}


def _second_failures(
    found: Mapping[str, Any],
    contract: Mapping[str, Any],
    claims: Mapping[str, Mapping[str, Any]],
    reader_counts: ReaderCounts | None = None,
    readers_checked: bool = True,
) -> list[dict[str, str]]:
    """Return the gates that the audit's second_reader fails: contract_mismatch (not the contract's), audit_mismatch
    (counts that the claims cannot have) and, unless the contract is exploratory, second_reader_undecided (a "lab"
    pair that only one reader decided).
    """
    declared = contract["second_reader"]
    if "none_because" in declared:
        fits = dict(found) == dict(declared)
    else:
        fits = (
            found.get("program_sha256") == listed_sha256(declared["files"])
            and found["rows"].keys() == {table["id"] for table in contract["tables"]}
            and found["pairs"] == {claim_id: counts["expected"] for claim_id, counts in claims.items()}
            and found["verdicts"].keys()
            == {claim_id for claim_id, counts in claims.items() if counts["check"] == "lab"}
        )
    if not fits:
        return [
            {
                "code": "contract_mismatch",
                "next_action": "Rebuild the audit with the contract's second reader.",
            }
        ]
    if "none_because" in declared:
        return []
    rules = reader_counts.rules if reader_counts is not None else compile_contract(contract)
    decided = {
        claim_id: counts["compatible"] + counts["contradictory"] for claim_id, counts in claims.items()
    }
    excluded: Counter[tuple[str, str]] = Counter()
    if reader_counts is not None:
        decided.update(reader_counts.lab)
        excluded = reader_counts.excluded

    impossible = any(
        found["rows"][table] < decided[claim_id] - excluded[claim_id, table]
        for claim_id in claims
        for table in rules.claim_tables(claim_id)
    ) or any(
        said["agreed"] + said["first_decides"] != decided[claim_id]
        or said["second_decides"] > claims[claim_id]["expected"] - decided[claim_id]
        for claim_id, said in found["verdicts"].items()
    )
    if readers_checked and impossible:
        action = "Rebuild the audit: its second reader's counts do not fit its claims."
        return [{"code": "audit_mismatch", "next_action": action}]
    alone = sorted(
        claim_id
        for claim_id, said in found["verdicts"].items()
        if said["first_decides"] or said["second_decides"]
    )
    if contract["mode"] == "exploratory" or not alone:
        return []
    action = f"Find out why only one reader decides pairs of {', '.join(alone)}, then fix that side."
    return [{"code": "second_reader_undecided", "next_action": action}]


def _total(claims: Mapping[str, Mapping[str, int]]) -> dict[str, int]:
    return {name: sum(counts[name] for counts in claims.values()) for name in COUNT_NAMES}


def _out_of_frame(problem: str) -> ValidationError:
    return ValidationError(
        problem,
        code="out_of_frame",
        next_action="Expect only claims of the contract, and keep records of expected units only.",
    )


def _coverage(counts: Mapping[str, int]) -> Fraction:
    if counts["expected"] == 0:
        return Fraction(0)
    return Fraction(counts["compatible"] + counts["contradictory"], counts["expected"])


def _coverage_problems(
    audit: Mapping[str, Any], contract: Mapping[str, Any], claims: Mapping[str, Mapping[str, int]]
) -> Iterator[ValidationError]:
    """Yield what check_coverage raises after its recount, in its order. claims are recomputed, not stored."""
    totals, stored, stated = _total(claims), audit["counts"], audit.get("claims", {})
    differing = sorted(name for name in COUNT_NAMES if stored.get(name) != totals[name])
    differing += [f"claims.{claim_id}" for claim_id in claims if stated.get(claim_id) != claims[claim_id]]
    if stated.keys() - claims.keys():
        differing.append("claims the contract does not have")
    if audit["frame"]["expected"] != {claim_id: counts["expected"] for claim_id, counts in claims.items()}:
        differing.append("frame.expected")
    if differing:
        yield ValidationError(
            f"stored counts do not match the packs: {', '.join(differing)}",
            code="count_mismatch",
            next_action="Rebuild the audit from its evidence records.",
        )
    if (audit["contract_content_sha256"], audit["investigation"]) != (
        contract_content_sha256(contract),
        contract["investigation"],
    ):
        yield ValidationError(
            "the audit was made under another contract",
            code="contract_mismatch",
            next_action="Rebuild the audit under the current contract version.",
        )
    minimum = contract["promotion"]["min_coverage"]
    short = [
        claim_id
        for claim_id, counts in claims.items()
        if not counts["compatible"] + counts["contradictory"] or _coverage(counts) < parse_rational(minimum)
    ]
    if short or not claims:
        yield ValidationError(
            f"claims without a decided unit, or below the minimum coverage {minimum}: {', '.join(short)}",
            code="claim_coverage_below_minimum",
            next_action="Give each named claim at least one unit and process its missing units, or remove it "
            "in a new contract version.",
        )
