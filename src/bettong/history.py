"""Which readings were known before each unit's first exposure to results.

An attempt is identified by its marker in the ledger. Only events before that marker enter its history, so a
later investigation phase cannot retrospectively change an edition. The row and frame indexes hold pack
boundaries, never one entry per pair.
"""

from bisect import bisect_right
from collections import Counter, defaultdict
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from functools import cached_property, lru_cache
from heapq import merge
from itertools import batched, groupby
from operator import itemgetter
from typing import Any, Protocol

from bettong import native
from bettong.canonical import digest_of
from bettong.contracts import contract_content_sha256, reading_bases, reading_fields
from bettong.corrections import validate_replacements
from bettong.errors import BettongError, BlockedError, ValidationError
from bettong.store import Store

type Document = Mapping[str, Any]
type Marks = tuple[list[str], list[str]]


def mismatch() -> ValidationError:
    return ValidationError(
        "the readings or the start of the decisions differ from the ledger",
        code="lateness_mismatch",
        next_action="Restore the original results and ledger, then run check_population and later phases again.",
    )


def _missing() -> BlockedError:
    return BlockedError(
        "this investigation is missing an earlier result or its inputs",
        code="earlier_results_missing",
        next_action="Restore the original store, including earlier frames, observations and checked records.",
    )


def marker_outputs(contract: Document, inputs: Mapping[str, str], started: str) -> dict[str, str]:
    """The immutable inputs to a decision, shared across identical attempts."""
    result = {
        "started": started,
        **{key: inputs[key] for key in ("frame", "observations", "units")},
        **{
            f"{claim}/{name}": sha
            for claim, readings in reading_bases(contract).items()
            for name, sha in readings.items()
        },
    }
    if native.active(contract):
        result.update({key: inputs[key] for key in ("sources", "native_columns")})
        result["plan"] = native.plan_for(contract)["digest"]
    return result


def _check_native_marker(
    store: Store, events: Sequence[Document], marker: Document, contract: Document
) -> None:
    """Bind each native attempt to its frozen inputs and the latest comparison generation."""
    pins = marker["outputs"]
    started = store.get_asset(pins["started"])
    if (
        started["contract"] != contract
        or started["sources"] != pins["sources"]
        or marker["inputs"].get("contract") != contract_content_sha256(contract)
        or pins != marker_outputs(contract, pins, pins["started"])
        or marker.get("engine") != contract["extensions"]["x_native"]["binary"]
    ):
        raise _missing()
    sources = store.get_asset(pins["sources"])
    for source in sources:
        store.raw_path(source["sha256"])
    columns = store.get_asset(pins["native_columns"])
    files = columns["files"]
    if set(files) != {"frame.parquet", "rows.parquet"}:
        raise _missing()
    for digest in files.values():
        store.get_asset_bytes(digest)
    generation = {
        "register_sources",
        "acquire_sources",
        "decode_population",
        "validate_population",
        "compare_readers",
    }
    comparisons = [
        e
        for e in events
        if e.get("status") == "ok"
        and e.get("phase") in generation
        and e.get("inputs", {}).get("contract") == marker["inputs"]["contract"]
    ]
    if not comparisons:
        raise _missing()
    last = comparisons[-1]
    if (
        last["phase"] != "compare_readers"
        or last.get("engine") != marker.get("engine")
        or last["outputs"].get("native_columns") != pins["native_columns"]
        or any(last["inputs"].get(key) != pins[key] for key in ("frame", "units", "observations", "sources"))
    ):
        raise _missing()
    store.check_asset(last["outputs"]["second"])


def _earlier(events: Sequence[Document], store: Store) -> Iterator[tuple[Document, str | None]]:
    """Only a matching, unique terminal with proof of zero completed decisions exempts an attempt."""
    terminals: defaultdict[str, list[Document]] = defaultdict(list)
    for event in events:
        if event["phase"] == "check_population" and (start := event["inputs"].get("results_started")):
            terminals[start].append(event)
    for marker in events:
        if marker["phase"] != "results_started" or marker["status"] != "ok":
            continue
        records = terminals[marker["hash"]]
        evidence = None
        if len(records) == 1:
            end = records[0]
            linked = (
                end["seq"] > marker["seq"]
                and end["actor"] == marker["actor"]
                and end["inputs"].get("contract") == marker["inputs"].get("contract")
                and all(
                    end["inputs"].get(key) == marker["outputs"].get(key)
                    for key in ("frame", "units", "observations")
                )
            )
            if "native_columns" in marker["outputs"]:
                linked = (
                    linked
                    and end.get("engine") == marker.get("engine")
                    and all(
                        end["inputs"].get(key) == marker["outputs"].get(key)
                        for key in ("sources", "native_columns")
                    )
                )
            if linked and end["status"] == "ok":
                evidence = end["outputs"].get("evidence")
            elif linked and end["outputs"].get("decided") == digest_of({"decided": 0}):
                store.check_asset(end["outputs"]["decided"])
                continue
        yield marker, evidence


def _best(
    claim: str, bases: Mapping[str, str], available: Sequence[str], earlier: Mapping[str, dict[str, str]]
) -> str:
    """Match one claim, preferring the greatest number of shared readings, the same id, then lexical order."""
    current = Counter(bases.values())

    def rank(other: str) -> tuple[int, bool, str]:
        common = (current & Counter(earlier[other].values())).total()
        return -common, claim != other, other

    return min(available, key=rank)


class _Frame:
    """Search the sorted pair packs with a bounded cache of their contents."""

    def __init__(self, store: Store, digest: str) -> None:
        self.store = store
        self.packs = store.get_asset(digest)["packs"]
        # Never keep an entire frame just because it has many claims.
        self.read = lru_cache(maxsize=8)(self._read)

    def _read(self, sha: str) -> list[tuple[str, str]]:
        try:
            return [(claim, unit) for claim, unit, _ in self.store.get_pack(sha)]
        except BettongError:
            raise _missing() from None

    @cached_property
    def first(self) -> list[tuple[str, str]]:
        return [self.read(sha)[0] for sha in self.packs]

    def has(self, claim: str, unit: str) -> bool:
        key = (claim, unit)
        at = bisect_right(self.first, key) - 1
        if at < 0:
            return False
        pack = self.read(self.packs[at])
        return pack[bisect_right(pack, key) - 1] == key

    def units(self, claim: str) -> Iterator[str]:
        at = max(0, bisect_right(self.first, (claim, "")) - 1)
        for index in range(at, len(self.packs)):
            if self.first[index][0] > claim:
                return
            for key, unit in self.read(self.packs[index]):
                if key == claim:
                    yield unit


@dataclass
class _Snapshot:
    contract: Document
    pins: Document
    frame: _Frame
    evidence: str | None

    @cached_property
    def bases(self) -> dict[str, dict[str, str]]:
        return reading_bases(self.contract)

    @cached_property
    def fields(self) -> dict[str, dict[str, set[str]]]:
        return {key: reading_fields(self.contract, key) for key in self.bases}

    @property
    def timeout(self) -> int:
        return int(self.contract["solver"]["timeout_seconds"])

    def candidates(self, unit: str) -> tuple[str, ...]:
        golden = self.contract["regression"]["expected"]
        return tuple(key for key in self.bases if unit in golden.get(key, {}) or self.frame.has(key, unit))


@dataclass(frozen=True)
class Match:
    late: list[str]
    dropped: list[str]
    earlier: int = -1
    claim: str = ""
    added: bool = False


class ReadingBasis(Protocol):
    """The reading bases and timeout needed to compare attempts."""

    @property
    def bases(self) -> dict[str, dict[str, str]]: ...

    @property
    def timeout(self) -> int: ...


def match_readings(
    claim: str,
    candidates: tuple[tuple[str, ...], ...],
    current: tuple[str, ...],
    *,
    before: Sequence[ReadingBasis],
    now: ReadingBasis,
    corrections: Mapping[str, Mapping[str, str]],
) -> Match:
    """Match a claim's reading bases against the first exposure of its unit."""
    prior = next((i for i, names in enumerate(candidates) if names), -1)
    if prior < 0:
        return Match([], [])
    first = before[prior]
    # A unit added with the correction was first exposed to the corrected rule itself.
    # Substitute an original basis only for units that had not yet seen the replacement.
    seen = {base for key in candidates[prior] for base in first.bases[key].values()}
    adapted = {
        key: {
            name: base if base in seen else corrections.get(key, {}).get(name, base)
            for name, base in values.items()
        }
        for key, values in now.bases.items()
    }
    current_basis = adapted[claim]
    previous = _best(claim, current_basis, candidates[prior], first.bases)
    earlier = first.bases[previous]
    shared = set(earlier.values()) & set(current_basis.values())
    # A renamed claim keeps its place. A second copy must not count as another prediction.
    owner = _best(previous, earlier, current, adapted)
    added = owner != claim or (not shared and claim not in candidates[prior])
    highest = max(s.timeout for s, names in zip(before, candidates, strict=True) if names)
    remaining = Counter(earlier.values())
    late = []
    for name, base in sorted(current_basis.items()):
        if remaining[base]:
            remaining[base] -= 1
            if not added and now.timeout >= highest:
                continue
        late.append(name)
    return Match(late, sorted(+remaining), prior, previous, added)


class History:
    """The ledger prefix for one check, with one index per distinct frame. There is no cross-phase cache."""

    def __init__(
        self, store: Store, events: Sequence[Document], current: Document, inputs: Mapping[str, str]
    ):
        self.store = store
        self.events = events
        self.corrections = validate_replacements(store, events, current)
        self.before: list[_Snapshot] = []
        frames: dict[str, _Frame] = {}

        def frame(pins: Document) -> _Frame:
            key = pins["units"]
            if key not in frames:
                frames[key] = _Frame(store, key)
            return frames[key]

        self.now = _Snapshot(current, inputs, frame(inputs), None)
        checked: set[str] = set()
        try:
            for position, marker in enumerate(events):
                if marker["phase"] == "results_started" and marker["status"] == "ok":
                    started = store.get_asset(marker["outputs"]["started"])
                    if native.active(started["contract"]):
                        _check_native_marker(store, events[:position], marker, started["contract"])
            for marker, evidence in _earlier(events, store):
                pins = marker["outputs"]
                for key in ("frame", "observations"):
                    if pins[key] not in checked:
                        store.check_asset(pins[key])
                        checked.add(pins[key])
                contract = store.get_asset(pins["started"])["contract"]
                if contract_content_sha256(contract) != marker["inputs"][
                    "contract"
                ] or pins != marker_outputs(contract, pins, pins["started"]):
                    raise _missing()
                self.before.append(_Snapshot(contract, pins, frame(pins), evidence))
        except (BettongError, KeyError, TypeError, ValueError):
            raise _missing() from None
        # Repeated attempts share the lookup only when both the frame and the golden units match.
        self._distinct: list[_Snapshot] = []
        self._slots: list[int] = []
        lookups: dict[tuple[str, str, tuple[str, ...]], int] = {}
        for snapshot in [*self.before, self.now]:
            name = (
                snapshot.pins["units"],
                digest_of(snapshot.contract["regression"]["expected"]),
                tuple(snapshot.bases),
            )
            if name not in lookups:
                lookups[name] = len(self._distinct)
                self._distinct.append(snapshot)
            self._slots.append(lookups[name])
        self._batch: dict[str, list[tuple[str, ...]]] = {}
        self.match = lru_cache(maxsize=2048)(self._match)
        self._by_pack = lru_cache(maxsize=2)(self._records)
        self._rows_in = lru_cache(maxsize=2)(self._rows)
        self._previous = lru_cache(maxsize=32)(self._record_index)
        self._observed = lru_cache(maxsize=32)(self._row_index)

    @classmethod
    def at(
        cls, store: Store, events: Sequence[Document], current: Document, inputs: Mapping[str, str]
    ) -> "History":
        for position, event in enumerate(events):
            if event["hash"] == inputs.get("results_started"):
                try:
                    expected = marker_outputs(current, inputs, event["outputs"].get("started", ""))
                except (KeyError, TypeError, ValueError):
                    raise mismatch() from None
                if (
                    event["phase"] != "results_started"
                    or event["status"] != "ok"
                    or event["inputs"].get("contract") != contract_content_sha256(current)
                    or event["outputs"] != expected
                ):
                    raise mismatch()
                try:
                    if store.get_asset(event["outputs"]["started"])["contract"] != current:
                        raise mismatch()
                    if native.active(current):
                        _check_native_marker(store, events[:position], event, current)
                except BettongError as exc:
                    if exc.code == "lateness_mismatch":
                        raise
                    raise _missing() from None
                except (KeyError, TypeError, ValueError):
                    raise _missing() from None
                return cls(store, events[:position], current, inputs)
        raise mismatch()

    @cached_property
    def uniform(self) -> bool:
        """Identical repetitions carry no new information into the headline or claim digest."""
        return all(
            previous.contract == self.now.contract
            and all(previous.pins[key] == self.now.pins[key] for key in ("frame", "observations", "units"))
            for previous in self.before
        )

    def prepare(self, units: Sequence[str]) -> None:
        """Scan each claim in unit order once per batch, bounding memory independently of the frame size."""
        self._batch = {}
        if self.uniform or all(len(snapshot.bases) <= 8 for snapshot in self._distinct):
            return
        grouped: dict[str, list[tuple[str, ...]]] = {unit: [] for unit in units}
        for snapshot in self._distinct:
            golden = snapshot.contract["regression"]["expected"]
            found: dict[str, list[str]] = {unit: [] for unit in units}
            for key in snapshot.bases:
                prior = golden.get(key, {})
                for unit in units:
                    if unit in prior or snapshot.frame.has(key, unit):
                        found[unit].append(key)
            for unit, names in found.items():
                grouped[unit].append(tuple(names))
        self._batch = grouped

    def for_unit(self, claim: str, unit: str) -> Match:
        if self.uniform:
            return Match([], [])
        candidates = self._batch.get(unit) or [snapshot.candidates(unit) for snapshot in self._distinct]
        return self.match(claim, tuple(candidates[i] for i in self._slots[:-1]), candidates[self._slots[-1]])

    def _match(self, claim: str, candidates: tuple[tuple[str, ...], ...], current: tuple[str, ...]) -> Match:
        return match_readings(
            claim, candidates, current, before=self.before, now=self.now, corrections=self.corrections
        )

    def marks(self, claim: str, unit: str) -> Marks:
        match = self.for_unit(claim, unit)
        return match.late, match.dropped

    def _record_index(self, digest: str) -> dict[str, list[tuple[str, str]]]:
        index: defaultdict[str, list[tuple[str, str]]] = defaultdict(list)
        for pack in self.store.get_asset(digest)["packs"]:
            index[pack["claim_id"]].append((pack["first"], pack["sha256"]))
        return index

    def _records(self, digest: str) -> dict[str, str]:
        return {record["subject"]["ref"]: record["verdict"] for record in self.store.get_pack(digest)}

    def verdict(self, snapshot: _Snapshot, claim: str, unit: str) -> str:
        if not snapshot.evidence:
            return "not_recorded"
        packs = self._previous(snapshot.evidence).get(claim, [])
        at = bisect_right(packs, unit, key=itemgetter(0)) - 1
        return self._by_pack(packs[at][1]).get(unit, "missing") if at >= 0 else "missing"

    def _row_index(self, digest: str) -> list[tuple[str, str]]:
        return [
            (self.store.get_pack(p["names"])[0][0], p["sha256"])
            for p in self.store.get_asset(digest)["packs"]
        ]

    def _rows(self, digest: str) -> dict[str, list[Any]]:
        return {key: list(group) for key, group in groupby(self.store.get_pack(digest), key=itemgetter(0))}

    def changed(self, record: Document, claim: str, unit: str, match: Match) -> bool:
        earlier = self.before[match.earlier]
        digest = earlier.pins["observations"]
        if digest == self.now.pins["observations"]:
            # When the table order changed the same positional bytes can denote different fields.
            if earlier.contract["tables"] == self.now.contract["tables"]:
                return False
        fields = self.now.fields[claim]
        shared = {
            key: sorted(names & fields.get(key, set())) for key, names in earlier.fields[match.claim].items()
        }
        packs = self._observed(digest)
        at = bisect_right(packs, unit, key=itemgetter(0)) - 1
        rows = self._rows_in(packs[at][1]).get(unit, []) if at >= 0 else []
        names = {t["id"]: [f["id"] for f in t["fields"]] for t in earlier.contract["tables"]}
        old = [
            (table, tuple(values[names[table].index(name)] for name in shared[table]))
            for _, table, _, _, values in rows
            if shared.get(table)
        ]
        new = [
            (table, tuple(row["values"][name] for name in shared[table]))
            for table, entries in record["rows"].items()
            if shared.get(table)
            for row in entries
        ]
        return sorted(old) != sorted(new)

    def _aliases(self) -> list[dict[str, str]]:
        """Consolidate renames for the report. Two concurrent claims cannot use the same prior slot."""
        known: dict[str, dict[str, str]] = {}
        result = []
        for study in [*self.before, self.now]:
            bases = study.bases
            aliases: dict[str, str] = {}
            # Resolve by overlap first, including where two claim ids have been exchanged.
            eligible = [
                (-(Counter(values.values()) & Counter(prior.values())).total(), key != old, old, key)
                for key, values in bases.items()
                for old, prior in known.items()
            ]
            taken: set[str] = set()
            for overlap, renamed, old, key in sorted(eligible):
                if key in aliases or old in taken or (not overlap and renamed):
                    continue
                aliases[key] = old
                taken.add(old)
            for key in sorted(bases.keys() - aliases.keys()):
                slot = key
                while slot in taken or slot in known:
                    slot += "-new"
                aliases[key] = slot
                taken.add(slot)
            known.update({aliases[key]: values for key, values in bases.items()})
            result.append(aliases)
        return result

    def _removed(self) -> dict[str, dict[str, int]]:
        aliases = self._aliases()
        if all(
            s.pins["frame"] == self.now.pins["frame"] and old == aliases[-1]
            for s, old in zip(self.before, aliases[:-1], strict=True)
        ):
            return {}
        present = {old: new for new, old in aliases[-1].items()}
        names: defaultdict[str, list[tuple[int, str]]] = defaultdict(list)
        for i, mapping in enumerate(aliases[:-1]):
            for claim, old in mapping.items():
                names[old].append((i, claim))

        def former(i: int, claim: str) -> Iterator[tuple[str, int, str]]:
            for unit in self.before[i].frame.units(claim):
                yield unit, i, claim

        def missing_units(
            name: str, sources: Sequence[Iterator[tuple[str, int, str]]]
        ) -> Iterator[tuple[int, str, str]]:
            for unit, run in groupby(merge(*sources), key=itemgetter(0)):
                if name in present and self.now.frame.has(present[name], unit):
                    continue
                latest = (-1, "", unit)
                for _, i, claim in run:
                    if self.before[i].evidence:
                        latest = (i, claim, unit)
                yield latest

        results: dict[str, dict[str, int]] = {}
        for name, identities in names.items():
            counts: Counter[str] = Counter()
            # Repeated attempts over the same frame need just its latest recorded verdict.
            distinct: dict[tuple[str, str], tuple[int, str]] = {}
            for i, claim in identities:
                prior = self.before[i]
                key = prior.pins["units"], claim
                if prior.evidence or key not in distinct:
                    distinct[key] = i, claim
            sources = [former(i, claim) for i, claim in distinct.values()]
            # Visits to any one prior claim are sequential within a batch, even when the frames interleave.
            for batch in batched(missing_units(name, sources), 4096):
                for i, claim, unit in sorted(batch):
                    verdict = "not_recorded" if i < 0 else self.verdict(self.before[i], claim, unit)
                    counts[verdict] += 1
            if counts:
                results[name] = dict(counts)
        return results

    def _changes(self) -> list[dict[str, Any]]:
        def words(value: Any) -> Any:
            if isinstance(value, dict):
                return sorted(
                    [[k, v] for k, v in value.items() if k in ("description", "meaning")]
                    + [[k, found] for k, v in value.items() if (found := words(v))]
                )
            if isinstance(value, list):
                return sorted(
                    [[v.get("id", ""), found] for v in value if isinstance(v, dict) and (found := words(v))]
                )
            return None

        def settings(study: _Snapshot) -> dict[str, Any]:
            contract = study.contract
            return {
                "promotion": contract["promotion"],
                "golden": contract["regression"]["expected"],
                "descriptions": words(contract["claims"]),
                "meanings": words(contract["tables"]),
            }

        changes = []
        previous: dict[str, Any] | None = None
        for study in [*self.before, self.now]:
            now = settings(study)
            if previous is not None:
                for key in now:
                    if previous[key] != now[key]:
                        changes.append(
                            {
                                "version": study.contract["version"],
                                "field": key,
                                "before": previous[key],
                                "after": now[key],
                            }
                        )
            previous = now
        return changes

    def report(self) -> dict[str, Any]:
        """Initialize the audit's historical counts before streaming this edition's evidence."""
        if self.uniform and not self.corrections:
            return {}
        try:
            removed = self._removed()
        except BettongError as error:
            raise _missing() from error
        changes = self._changes()
        result: dict[str, Any] = {
            "claims": {
                claim: {
                    "added_after_results": 0,
                    "data_changed": 0,
                    "verdict_changed": 0,
                    "verdict_not_recorded": 0,
                }
                for claim in self.now.bases
            },
            "no_longer_expected": removed,
            "changes": changes,
            "change_counts": dict(Counter(change["field"] for change in changes)),
        }
        if self.corrections:
            versions: dict[str, dict[str, Any]] = {}
            for snapshot in self.before:
                version = snapshot.contract["version"]
                if version >= self.now.contract["version"]:
                    continue
                digest = contract_content_sha256(snapshot.contract)
                audits = [
                    event
                    for event in self.events
                    if event["phase"] == "build_audit_report"
                    and event["status"] == "ok"
                    and event["inputs"].get("contract") == digest
                ]
                headline: Any = "unfinished"
                if audits:
                    headline = dict(self.store.get_asset(audits[-1]["outputs"]["audit"])["headline"])
                    if "history" in headline:
                        history = dict(headline["history"])
                        history.pop("corrections", None)
                        headline["history"] = history
                versions[digest] = {"version": version, "headline": headline}
            result["corrections"] = {
                "label": "rule corrected after results",
                "versions": sorted(versions.values(), key=lambda value: value["version"]),
                "replaces": list(self.now.contract["replaces"]),
            }
        return result

    def inspect_pack(self, report: dict[str, Any], verify: bool, records: Sequence[Document]) -> None:
        """Group previous-row lookups by exposure within one evidence pack, even for interleaved histories."""
        if self.uniform:
            for record in records:
                self.inspect(report, verify, record)
            return
        self.prepare([record["subject"]["ref"] for record in records])
        groups: defaultdict[int, list[tuple[Document, Match]]] = defaultdict(list)
        for record in records:
            claim, unit = record["subject"]["grain"]["claim_id"], record["subject"]["ref"]
            if claim in self.now.bases and self.now.frame.has(claim, unit):
                match = self.for_unit(claim, unit)
                groups[match.earlier].append((record, match))
        for group in groups.values():
            for record, match in group:
                self.inspect(report, verify, record, match)

    def inspect(
        self, report: dict[str, Any], verify: bool, record: Document, match: Match | None = None
    ) -> None:
        """Check the sealed sets at every gate and count changed pairs once, even with multiple changed rows."""
        claim, unit = record["subject"]["grain"]["claim_id"], record["subject"]["ref"]
        if self.uniform:
            if verify and (record["late"] or record["dropped"]):
                raise mismatch()
            return
        if match is None:
            if claim not in self.now.bases or not self.now.frame.has(claim, unit):
                return  # recount_frame owns the out_of_frame refusal
            match = self.for_unit(claim, unit)
        if verify and (record["late"], record["dropped"]) != (match.late, match.dropped):
            raise mismatch()
        if match.earlier < 0:
            return
        counts = report["claims"][claim]
        counts["added_after_results"] += int(match.added)
        earlier = self.before[match.earlier]
        try:
            if earlier.frame.has(match.claim, unit) and self.changed(record, claim, unit, match):
                counts["data_changed"] += 1
                previous = self.verdict(earlier, match.claim, unit)
                if previous == "not_recorded":
                    counts["verdict_not_recorded"] += 1
                else:
                    counts["verdict_changed"] += int(previous != record["verdict"])
        except BettongError as error:
            raise _missing() from error
