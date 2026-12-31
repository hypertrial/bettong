"""Replay kits: a folder that lets anyone check an investigation's evidence offline."""

import re
import stat
import tempfile
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass, replace
from functools import partial
from pathlib import Path
from typing import Any

from bettong import native
from bettong.audit import Checked, Joins, ReaderCounts, gate_failures, recount
from bettong.canonical import (
    canonical_json_bytes,
    digest_of,
    loads_strict,
    read_failure,
    sha256_hex,
    write_atomic,
)
from bettong.contracts import contract_content_sha256, reading_fields, validate_contract
from bettong.errors import BettongError, PolicyDeniedError, PreconditionError, ValidationError
from bettong.evidence import (
    MAX_RECORD_BYTES,
    Packs,
    ReplayAdapter,
    Replayer,
    ReplayResult,
    checked_packs,
    replay_checked,
    replayer,
)
from bettong.headline import Headline
from bettong.ledger import verify_attestation
from bettong.privacy import document_restrictions, private_directory
from bettong.publication import require_public_urls, validate_manifest
from bettong.schemas import validate_instance
from bettong.solver import DECISIVE, Solver, Verdict, check_timeout
from bettong.store import guard_git_destination
from bettong.worker import Workers, worker_count

_SUMS = "SHA256SUMS"
_REQUIRED = ("audit.json", "contract.json")
_QUALIFIED = ("attested", "promoted", "retired")  # the manifest statuses that only a passing audit can reach
_PRIVATE = "PRIVATE"
_PRIVATE_BYTES = b"Bettong private replay kit\n"
_VERDICTS = ("SAT", "UNSAT", "UNKNOWN", "TIMEOUT", "ERROR", "UNAVAILABLE")
_NATIVE_FILES = {"frame.parquet", "rows.parquet"}
_NAME = r"(?:frame|rows)\.parquet|(?:contract|audit|manifest|attestation)\.json|PRIVATE|evidence/[0-9a-f]{64}\.jsonl"
_SUMS_LINE = re.compile(rf"([0-9a-f]{{64}})  ({_NAME})\n")
# A kit comes from anyone: what is over these is refused before it is parsed.
MAX_LINE_BYTES = MAX_RECORD_BYTES  # one record, or one of the kit's other files
MAX_PACK_BYTES = 1 << 30
MAX_PACK_LINES = 1_000_000
_UNVERIFIED = 20  # pairs that a result lists


@dataclass(frozen=True)
class KitResult:
    """Outcome of verify_replay_kit. Only the records counted in verified had their verdict derived again.

    claims holds the eight counts of each claim, recounted from the packs, and its "check", "linear" or "lab":
    whose word its verdicts are. unproven holds, for each "linear" claim, the records in which some result is
    undecided for a solver's reason, which nothing here can show: no solver is run for them. inconclusive is the records that were
    not verified. unverified holds the first 20 of them, in the order of (claim_id, unit_ref): claim_id, unit_ref,
    digest, recorded (the verdict in the record), status, verdict and detail, the last three as in ReplayResult.
    blocking is the first record with a recorded SAT or UNSAT that was not verified, in the same form, or None.
    A kit is fully replayed only when at least one record is "verified" and every record with a recorded SAT or
    UNSAT is. The other recorded verdicts decide nothing and are always inconclusive.

    headline is recounted from the records; its history is as stated, not checked (history_checked is False).
    private is True when the audit is restricted and the checksummed private marker is valid.
    second_reader is the audit's: what the second reader agreed on, checked against the contract and the manifest,
    or why there was none. The kit holds the hashes of the program's files (in contract.json), not the program,
    and nothing here runs it.

    join_failures holds join_undecided and join_contradicted where a tested_by table fails them. Only a kit without
    an attested manifest can hold one, and fully_replayed says nothing about it.

    claim_digest and status are those of the kit's manifest, or None without one. They say what the evidence is
    bound to, and the replay does not vouch for it: anyone can make a kit that replays. To know that it is the
    published claim, compare both with the publication or the ledger.
    """

    claim_digest: str | None
    status: str | None
    claims: dict[str, dict[str, Any]]
    verified: int
    inconclusive: int
    unverified: tuple[dict[str, str], ...]
    blocking: dict[str, str] | None
    unproven: dict[str, int]
    second_reader: dict[str, Any]
    headline: dict[str, Any]
    history_checked: bool
    private: bool = False
    replay_engine: str | None = None
    join_failures: tuple[str, ...] = ()

    @property
    def fully_replayed(self) -> bool:
        """Return whether every record with a recorded SAT or UNSAT was verified, and at least one was."""
        return self.verified > 0 and self.blocking is None


def build_replay_kit(
    out_dir: Path,
    *,
    contract: Mapping[str, Any],
    audit: Mapping[str, Any],
    evidence: Iterable[Sequence[Mapping[str, Any]]],
    manifest: Mapping[str, Any] | None = None,
    attestation: Mapping[str, Any] | None = None,
    workers: int | None = None,
    allow_private: bool = False,
) -> dict[str, str]:
    """Write a replay kit to out_dir and return {file name: SHA-256} for every file SHA256SUMS lists.

    evidence gives the packs of records, read once, one at a time. The kit holds contract.json, audit.json,
    evidence/<sha256>.jsonl for each pack, manifest.json and attestation.json when given, and SHA256SUMS. Its
    bytes depend only on the arguments. Everything verify_replay_kit checks, except the replay itself, is checked
    before the first write to out_dir, on a copy in the system's temporary directory. workers is as in
    verify_replay_kit, and checks that copy; it changes no byte of the kit. Restricted kits require
    allow_private=True and a mode-0700 parent outside Git. Audits with pipeline history require a pipeline export.

    Raises PreconditionError: kit_not_empty (out_dir is not absent or an empty real directory), write_failed
    file_unreadable and git_check_failed. Raises PolicyDeniedError (restricted_source, ledger_required,
    git_destination_unsafe). Raises ValidationError (not_canonical, kit_audit_mismatch for a pack given twice) and
    the codes of verify_replay_kit.
    Side effects: creates out_dir and its parents, and writes the files. SHA256SUMS is written last, so a
    build that fails leaves a folder that does not verify; delete it before trying again.
    """
    if audit.get("restricted") and not allow_private:
        raise _private_denied("restricted_source")
    if audit.get("ledger_bound") or audit.get("headline", {}).get("history"):
        raise _private_denied("ledger_required")
    return _build_replay_kit(
        out_dir,
        contract=contract,
        audit=audit,
        evidence=evidence,
        manifest=manifest,
        attestation=attestation,
        workers=workers,
        allow_private=allow_private,
        guard=nullcontext,
    )


def _build_replay_kit(
    out_dir: Path,
    *,
    contract: Mapping[str, Any],
    audit: Mapping[str, Any],
    evidence: Iterable[Sequence[Mapping[str, Any]]],
    manifest: Mapping[str, Any] | None = None,
    attestation: Mapping[str, Any] | None = None,
    workers: int | None = None,
    allow_private: bool = False,
    guard: Callable[[], AbstractContextManager[Any]],
    native_files: Mapping[str, bytes] | None = None,
) -> dict[str, str]:
    guard_git_destination(out_dir)
    private = audit.get("restricted") is True
    if private and not allow_private:
        raise _private_denied("restricted_source")
    payloads: dict[str, Any] = {"contract.json": contract, "audit.json": audit}
    payloads |= {} if manifest is None else {"manifest.json": manifest}
    payloads |= {} if attestation is None else {"attestation.json": attestation}
    documents = {name: canonical_json_bytes(payload) for name, payload in payloads.items()}
    if native_files is not None:
        native.require(native_files.keys() == _NATIVE_FILES)
        documents.update(native_files)
    if private:
        documents[_PRIVATE] = _PRIVATE_BYTES
    digests = {name: sha256_hex(data) for name, data in documents.items()}
    processes = Workers(worker_count(workers))
    try:
        with tempfile.TemporaryDirectory() as folder:
            staged = Path(folder)
            (staged / "evidence").mkdir()
            for pack in evidence:
                data = b"".join(canonical_json_bytes(record) + b"\n" for record in pack)
                digest = sha256_hex(data)
                name = f"evidence/{digest}.jsonl"
                if name in digests:
                    raise _refused("kit_audit_mismatch", "a pack of evidence is given twice")
                (staged / name).write_bytes(data)
                digests[name] = digest
            _check_content(staged, documents, digests, processes)
            if native.active(contract):
                _recompute_native(staged, documents, contract, audit, processes)
            processes.close()
            with guard():
                if private:
                    private_directory(out_dir.parent)
                    if out_dir.exists() or out_dir.is_symlink():
                        raise _private_denied("restricted_source")
                    out_dir.mkdir(mode=0o700)
                    out_dir.chmod(0o700)
                _write_kit(out_dir, staged, documents, digests)
    except OSError as error:
        raise PreconditionError(
            "cannot write the replay kit" if private else f"cannot write {out_dir}: {error.strerror}",
            code="write_failed",
            next_action="Check that the parent directory and the system temporary directory are writable and "
            "have free space.",
        ) from error
    finally:
        processes.close()
    return dict(sorted(digests.items()))


def _write_kit(
    out_dir: Path, staged: Path, documents: Mapping[str, bytes], digests: Mapping[str, str]
) -> None:
    if out_dir.is_symlink() or (out_dir.exists() and (not out_dir.is_dir() or any(out_dir.iterdir()))):
        raise PreconditionError(
            f"the kit needs a new or empty directory: {out_dir}",
            code="kit_not_empty",
            next_action="Choose a path that does not exist yet, or an empty directory.",
        )
    (out_dir / "evidence").mkdir(parents=True)
    try:
        for name in sorted(digests):
            data = documents[name] if name in documents else (staged / name).read_bytes()
            write_atomic(out_dir / name, data)
        write_atomic(out_dir / _SUMS, _sums(digests))
    except BaseException:
        (out_dir / _SUMS).unlink(missing_ok=True)  # its own directory fsync may be what failed
        raise


def verify_replay_kit(
    kit_dir: Path,
    *,
    solver: Solver | None = None,
    adapter: ReplayAdapter | None = None,
    workers: int | None = None,
    trusted_digest: str | None = None,
) -> KitResult:
    """Check a kit using its folder and replay every evidence record.

    trusted_digest is an independently obtained claim digest. Required for native column kits.
    Raises ValidationError (trusted_digest_mismatch) for an absent required or incorrect digest, and (join_mismatch)
    when a tested_by table does not hold exactly the tested rows, with or without a manifest.

    Memory: this process holds the records of one pack at a time and, with workers, what is kept of the records of
    the packs that wait their turn (at most 2 * workers). Each worker holds one pack too. workers=1 limits it to
    the one pack.

    Params: solver replays "smtlib" payloads, within the contract's timeout; adapter replays the lab's
    "lean-input" and "exact" payloads. A record whose solver or adapter is absent is inconclusive. A "declared"
    record needs neither, and imports no solver: it is checked against its own rows (evidence.replay_declared),
    in the workers. workers is
    the number of processes that check the packs (None: the usable CPUs less two, bounded to 1 through 256; with few packs,
    none are started). They import Bettong only: solver and adapter run in this process. The result and the
    errors are the same for any number.

    Checks: no line over MAX_LINE_BYTES (a record, or one of the other files), no pack over MAX_PACK_BYTES or
    MAX_PACK_LINES, refused before parsing; only regular files, all listed in SHA256SUMS with the right digest;
    the packs are those audit.packs lists, no more and no fewer, each named by its digest, and pass
    checked_packs under the kit's one contract; the audit's counts, total and per claim, against a recount from
    the packs; public source urls; the manifest, whose claim digest covers the audit without made_by and inputs,
    which must cite the id, url and sha256 of every evidence source, with evidence.csv rebuilt from the evidence;
    when there is an attestation, or the manifest is attested, promoted or retired, that the contract is not
    exploratory and the audit passes the gates, so that every claim is covered; the attestation, which must be
    about that manifest and from a session other than that of audit.made_by.
    The kit cannot verify the document copies, quotes, session independence or worked example.
    Not checked, because the kit cannot show it: which units are missing (only how many), the manifest's
    text and figure (they need the lab's formatter), the ledger event the attestation names, and what the claim
    digest leaves out: the audit's made_by and inputs, the manifest's status and the attestation itself. So
    made_by, which names the session that made the evidence, is as the kit gives it. A bare kit, without a
    manifest, binds nothing to a claim, and nor does a draft. So a kit that passes is the published claim only if
    claim_digest and status in the result are those published.

    Raises ValidationError: kit_too_large, kit_path_unsafe (a symlink or special file), kit_sums_invalid,
    kit_missing_file, kit_unlisted_file, kit_digest_mismatch, invalid_json, contract_mismatch,
    kit_audit_mismatch, duplicate_unit, kit_not_qualified, kit_source_uncited, source_invalid,
    attestation_mismatch, usage_invalid (workers), and the codes of validate_contract, check_evidence,
    validate_manifest, verify_attestation (also PolicyDeniedError) and replay_evidence, replay_declared among
    them. kit_source_uncited also covers the source of any row in a record.
    Raises BlockedError (worker_failed, retryable) when a worker process ends without an answer.
    Raises PreconditionError: file_missing (no kit_dir) and file_unreadable. No side effects.
    """
    processes = Workers(worker_count(workers))
    try:
        return _verify(kit_dir, solver, adapter, processes, trusted_digest)
    finally:
        processes.close()


@dataclass(frozen=True)
class _Edition:
    contract: dict[str, Any]
    manifest: dict[str, Any]
    columns: dict[str, Any]
    results: list[dict[str, Any]]


def _verify(
    kit_dir: Path,
    solver: Solver | None,
    adapter: ReplayAdapter | None,
    workers: Workers,
    trusted_digest: str | None,
    *,
    editions: list[_Edition] | None = None,
    trusted_edition: str | None = None,
) -> KitResult:
    documents, digests = _read_kit(kit_dir)
    contract, audit, manifest, claims, join_failures = _check_content(kit_dir, documents, digests, workers)
    replay_engine = None
    if trusted_digest is not None or native.active(contract):
        if not trusted_digest or not manifest or trusted_digest != manifest["claim_digest"]:
            raise _refused("trusted_digest_mismatch", "Supply the independently recorded claim digest.")
    if native.active(contract):
        replay_engine = native.binding(contract, offline=True)
        if editions is not None:
            native.require(
                manifest is not None and digest_of(manifest) == trusted_edition, "trusted_digest_mismatch"
            )
        columns, results = _recompute_native(kit_dir, documents, contract, audit, workers)
        if editions is not None:
            assert manifest is not None
            editions.append(_Edition(contract, manifest, columns, results))
        native.require(native.binding(contract, offline=True) == replay_engine)
    timeout = contract["solver"]["timeout_seconds"]
    check_timeout(timeout)
    verified = inconclusive = 0
    unverified: list[dict[str, str]] = []
    blocking: dict[str, str] | None = None
    under = replayer(contract)
    unproven = {claim["id"]: 0 for claim in contract["claims"] if claim["id"] in under.linear}
    packs = checked_packs(
        kit_packs(kit_dir, audit, workers, under),
        contract=contract,
        listed=audit["packs"],
        need="replay",
    )
    for entry, items in packs:
        claim_id = entry["claim_id"]
        for found in items:
            unchecked_lab = False
            if isinstance(found, dict):  # a lab record: its solver and adapter run here
                result = replay_checked(
                    found,
                    solver=solver,
                    adapter=adapter,
                    timeout_seconds=timeout,
                    under=under,
                    raw_lab=True,
                )
                unchecked_lab = found["with_late"] in DECISIVE and result.status != "verified"
                if result.status == "verified" and found["verdict"] not in DECISIVE:
                    result = ReplayResult(
                        "inconclusive", Verdict(found["verdict"]), "only a late lab result was verified"
                    )
                unit, digest, recorded = found["subject"]["ref"], found["digest"], found["verdict"]
            else:
                unit, digest, recorded, result = found
                if isinstance(result, BettongError):
                    raise result
            if claim_id in unproven and result.unproven:
                unproven[claim_id] += 1
            if result.status == "verified":
                verified += 1
                continue
            inconclusive += 1
            item = {
                "claim_id": claim_id,
                "unit_ref": unit,
                "digest": digest,
                "recorded": recorded,
                "status": result.status,
                "verdict": result.verdict.value,
                "detail": result.detail,
            }
            if len(unverified) < _UNVERIFIED:
                unverified.append(item)
            if blocking is None and (recorded in DECISIVE or unchecked_lab):
                blocking = item
    return KitResult(
        claim_digest=None if manifest is None else manifest["claim_digest"],
        status=None if manifest is None else manifest["status"],
        claims=claims,
        verified=verified,
        inconclusive=inconclusive,
        unverified=tuple(unverified),
        blocking=blocking,
        unproven=unproven,
        second_reader=audit["second_reader"],
        headline=audit["headline"],
        history_checked=False,
        private=audit["restricted"],
        replay_engine=replay_engine.sha256 if replay_engine else None,
        join_failures=join_failures,
    )


def kit_packs(
    kit_dir: Path,
    audit: Mapping[str, Any],
    workers: Workers | None = None,
    under: Replayer | None = None,
) -> Packs:
    """Return the packs that a kit's audit, which passes validate_instance, lists, for checked_packs to read from
    the kit one at a time, checking them in workers (None: in this process). Reading them raises ValidationError
    (kit_too_large, kit_path_unsafe, kit_digest_mismatch, kit_audit_mismatch for a file that is no pack,
    invalid_json, schema_invalid) and PreconditionError (file_missing, file_unreadable).
    """
    path = partial(_pack_path, kit_dir)
    read = partial(_pack_data, kit_dir)
    return Packs(audit["packs"], read, path, kit=True, workers=workers or Workers(), under=under)


def _pack_path(folder: Path, digest: str) -> Path:
    return folder / "evidence" / f"{digest}.jsonl"


def _pack_data(folder: Path, digest: str) -> bytes:
    """Return the bytes of one pack, within the limits of a kit and hashed again at every read."""
    path = _pack_path(folder, digest)
    data = _read_file(path, MAX_PACK_BYTES)
    if sha256_hex(data) != digest:
        raise _refused("kit_digest_mismatch", f"{path.name} does not hold the pack it is named after")
    if data.count(b"\n") > MAX_PACK_LINES:
        raise _refused("kit_too_large", f"{path.name} has more than {MAX_PACK_LINES} lines")
    lines = data.split(b"\n")
    if max(map(len, lines)) > MAX_LINE_BYTES:
        raise _refused("kit_too_large", f"{path.name} has a line of more than {MAX_LINE_BYTES} bytes")
    if lines.pop() or not lines or not all(lines):
        raise _refused("kit_audit_mismatch", f"{path.name} is not a pack of records")
    return data


def _read_file(path: Path, limit: int) -> bytes:
    """Return the bytes of a regular file of at most limit bytes."""
    try:
        status = path.lstat()
        if not stat.S_ISREG(status.st_mode):
            raise _refused("kit_path_unsafe", f"{path.name!r} is a symlink or not a regular file")
        if status.st_size > limit:
            raise _refused("kit_too_large", f"{path.name!r} is larger than {limit} bytes")
        return path.read_bytes()
    except OSError as error:
        raise read_failure(Path(path.name), error) from None


def _read_kit(kit_dir: Path) -> tuple[dict[str, bytes], dict[str, str]]:
    """Return the documents and the listed digests, after checking that the folder holds exactly the listed
    files, with those digests. Packs are hashed here and hashed again whenever they are read.
    """
    try:
        found = _find_files(kit_dir)
    except OSError as error:
        raise read_failure(Path("kit"), error) from None
    if _SUMS not in found:
        raise _refused("kit_missing_file", f"the kit has no {_SUMS}")
    sums = _read_file(kit_dir / _SUMS, MAX_LINE_BYTES)
    listed = {name: digest for digest, name in _SUMS_LINE.findall(sums.decode("utf-8", "replace"))}
    if _sums(listed) != sums:  # also refuses repeated, unsorted, malformed and out-of-kit entries
        raise _refused("kit_sums_invalid", f"{_SUMS} is not a sorted list of kit files")
    if missing := sorted({*listed, *_REQUIRED} - found) or sorted(set(_REQUIRED) - listed.keys()):
        raise _refused("kit_missing_file", f"the kit lacks {missing[0]}, or does not list it")
    if unlisted := sorted(found - listed.keys() - {_SUMS}):
        raise _refused("kit_unlisted_file", f"{_SUMS} does not list {unlisted[0]!r}")
    documents = {}
    for name, digest in listed.items():
        if name.startswith("evidence/"):
            if name != f"evidence/{digest}.jsonl":
                raise _refused("kit_audit_mismatch", "an evidence file is not named after its pack")
            _pack_data(kit_dir, digest)
        else:
            documents[name] = _read_file(kit_dir / name, MAX_LINE_BYTES)
            if sha256_hex(documents[name]) != digest:
                raise _refused("kit_digest_mismatch", f"{name} does not match its digest in {_SUMS}")
    return documents, listed


def _find_files(kit_dir: Path) -> set[str]:
    if not stat.S_ISDIR(kit_dir.lstat().st_mode):
        raise _refused("kit_path_unsafe", "the kit is a symlink or not a directory")
    found = set()
    for parent, folders, names in kit_dir.walk(on_error=_raise):  # lists a symlinked folder among the names
        for name in names:
            if not stat.S_ISREG((parent / name).lstat().st_mode):
                raise _refused("kit_path_unsafe", f"{name!r} is a symlink or not a regular file")
            found.add((parent / name).relative_to(kit_dir).as_posix())
        for name in folders:
            if parent != kit_dir or name != "evidence":
                raise _refused("kit_unlisted_file", f"the kit has an unexpected folder {name!r}")
    return found


def _check_content(
    folder: Path, files: Mapping[str, bytes], digests: Mapping[str, str], workers: Workers
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any] | None, dict[str, dict[str, Any]], tuple[str, ...]]:
    """Check that the kit's documents and the packs in folder are valid and agree. Return the contract, the
    audit, the manifest, the counts of each claim, recounted from the packs, and the join gates that fail.
    """
    for name, data in files.items():
        if len(data) > MAX_LINE_BYTES:
            raise _refused("kit_too_large", f"{name} is larger than {MAX_LINE_BYTES} bytes")
    documents = {
        name: loads_strict(data)
        for name, data in files.items()
        if name != _PRIVATE and name not in _NATIVE_FILES
    }
    if None in documents.values():  # it would pass for an absent file below
        raise _refused("schema_invalid", "a file in the kit holds only null")
    contract, audit = documents["contract.json"], documents["audit.json"]
    manifest, attestation = documents.get("manifest.json"), documents.get("attestation.json")
    validate_contract(contract)
    validate_instance("audit-report", audit)
    if native.active(contract):
        native.require(_NATIVE_FILES <= files.keys() and "native" in audit, "native_binding_invalid")
        native.require(
            manifest is not None and attestation is not None and manifest["status"] in _QUALIFIED,
            "native_binding_invalid",
        )
    elif (
        _NATIVE_FILES & files.keys()
        or "native" in audit
        or (type(attestation) is dict and "native" in attestation)
    ):
        raise _refused("kit_unlisted_file", "Unexpected native assets.")
    private = audit["restricted"]
    if (files.get(_PRIVATE) == _PRIVATE_BYTES) != private or (_PRIVATE in files and not private):
        raise _refused("kit_audit_mismatch", "the private marker does not match the audit")
    restrictions = audit["restrictions"]
    if private != bool(restrictions):
        raise _refused("kit_audit_mismatch", "the audit restrictions are inconsistent")
    if any(item not in restrictions for item in document_restrictions(contract.get("documents", []))):
        raise _refused("kit_audit_mismatch", "the audit omits a document restriction")
    if manifest is not None:
        validate_instance("manifest", manifest)
    if manifest is not None and (
        manifest.get("restricted") != private or manifest.get("restrictions") != restrictions
    ):
        raise _refused("kit_audit_mismatch", "the manifest and audit restrictions differ")
    if (audit["investigation"], audit["contract_content_sha256"]) != (
        contract["investigation"],
        contract_content_sha256(contract),
    ):
        raise _refused("contract_mismatch", "the audit was made under another contract")
    held = sorted(name for name in digests if name.startswith("evidence/"))
    if held != sorted(f"evidence/{entry['sha256']}.jsonl" for entry in audit["packs"]):
        raise _refused("kit_audit_mismatch", "the kit does not hold exactly the packs that the audit lists")

    packs = kit_packs(folder, audit, workers, replayer(contract))
    headline = Headline(contract)
    totals = dict.fromkeys(_VERDICTS, 0)
    cited: set[tuple[str, str, str]] = set()  # the sources the records use

    def checked() -> Checked:
        for entry, records in checked_packs(packs, contract=contract, listed=audit["packs"], need="records"):
            for record in records:
                headline.add(entry["claim_id"], record)
                totals[record["verdict"]] += 1
            require_public_urls([record["source"] for record in records])
            cited.update(_source_key(record["source"]) for record in records)
            yield entry, records

    try:
        reader_counts = ReaderCounts(contract)
        joins = Joins(contract)
        claims = recount(
            contract, checked(), audit["frame"]["expected"], reader_counts=reader_counts, joins=joins
        )
    except ValidationError as error:
        if error.code not in ("evidence_mismatch", "out_of_frame"):
            raise
        raise _refused("kit_audit_mismatch", f"the audit and the packs differ: {error.message}") from None
    if totals != audit["verdict_totals"]:
        raise _refused("kit_audit_mismatch", "the audit verdict totals do not match its packs")
    if headline.claims != audit["headline"]["claims"]:
        raise _refused("kit_audit_mismatch", "the audit headline does not match its packs")
    gates = gate_failures(audit, contract, claims, reader_counts=reader_counts, joins=joins)
    failed = sorted({failure["code"] for failure in gates})
    if contract["mode"] == "exploratory":
        failed.append("exploratory_not_promotable")
    if "count_mismatch" in failed:
        raise _refused("kit_audit_mismatch", "the audit's counts do not match its packs")
    if "join_mismatch" in failed:
        raise _refused("join_mismatch", "a tested_by table does not hold exactly the tested rows")
    if "audit_mismatch" in failed:
        raise _refused("audit_mismatch", "the second reader's counts in the audit do not fit its claims")
    if "contract_mismatch" in failed:
        raise _refused(
            "contract_mismatch",
            "the audit's frame, second reader, documents or worked example do not match the contract",
        )

    join_failures = tuple(code for code in failed if code.startswith("join_"))
    if manifest is not None:
        validate_manifest(manifest, contract=contract, evidence=packs, audit=audit)
        if failed and (attestation is not None or manifest["status"] in _QUALIFIED):
            raise _refused(
                "kit_not_qualified", f"the publication is attested, but fails the gates: {', '.join(failed)}"
            )
        uncited_rows = packs.cited - {source["sha256"] for source in manifest["sources"]}
        if uncited_rows or not cited <= {_source_key(source) for source in manifest["sources"]}:
            raise _refused("kit_source_uncited", "the manifest does not cite a source that the evidence uses")
    # inputs names the digest of the evidence index, whose made_by and packs the audit repeats.
    inputs = audit["inputs"]
    index = {"made_by": audit["made_by"], "observations": inputs.get("observations"), "packs": audit["packs"]}
    if inputs.get("evidence") != digest_of(index):
        raise _refused(
            "kit_audit_mismatch", "the audit's made_by and packs are not those of its evidence input"
        )
    if attestation is None:
        if manifest is not None and manifest["attestation"] is not None:
            raise _refused("kit_missing_file", "the manifest names an attestation that the kit lacks")
        return contract, audit, manifest, claims, join_failures
    if manifest is None:
        raise _refused("kit_missing_file", "the kit has an attestation but not the manifest it is about")
    verify_attestation(
        attestation,
        subject_digest=manifest["claim_digest"],
        operator_session_ids={audit["made_by"]["actor"]["session_id"]},
    )
    if attestation["finding_counts"] != manifest["reviews"]["counts"]:
        raise _refused("attestation_mismatch", "the attestation and manifest have different review totals")
    if manifest["attestation"] not in (None, digest_of(attestation)):
        raise _refused("attestation_mismatch", "the manifest names another attestation")
    return contract, audit, manifest, claims, join_failures


def _source_key(source: Mapping[str, Any]) -> tuple[str, str, str]:
    return source["id"], source["url"], source["sha256"]


def _sums(digests: Mapping[str, str]) -> bytes:
    return "".join(f"{digests[name]}  {name}\n" for name in sorted(digests)).encode("utf-8")


def _raise(error: OSError) -> None:
    raise error


def _refused(code: str, message: str) -> ValidationError:
    return ValidationError(
        message, code=code, next_action="Do not rely on this kit. Get a fresh copy, or have it built again."
    )


def _private_denied(code: str) -> PolicyDeniedError:
    return PolicyDeniedError(
        "the requested replay kit is not permitted",
        code=code,
        next_action="Use an authorized private export when required.",
    )


def _recompute_native(
    folder: Path,
    documents: Mapping[str, bytes],
    contract: Mapping[str, Any],
    audit: Mapping[str, Any],
    workers: Workers,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    from bettong.columns import read_columns

    with tempfile.TemporaryDirectory() as temp:
        for name in _NATIVE_FILES:
            (Path(temp) / name).write_bytes(documents[name])
        try:
            columns = read_columns(Path(temp), keys={t["id"]: t["key"] for t in contract["tables"]})
        except (OSError, ValueError, KeyError, TypeError):
            raise _refused("kit_audit_mismatch", "Invalid native columns.") from None

    def records() -> Iterator[dict[str, Any]]:
        evidence = checked_packs(
            kit_packs(folder, audit, workers, replayer(contract)), contract=contract, listed=audit["packs"]
        )
        for _, pack in evidence:
            yield from pack

    results = native.compute(contract, columns, records(), offline=True)
    native.require(native.roots(contract, columns, results) == audit["native"])
    attestation = loads_strict(documents["attestation.json"])
    native.validate_attestation(contract, columns, results, attestation)
    native.verify_records(contract, columns, results, records(), _evidence_only=True)

    return columns, results


def _correction_history(first: _Edition, second: _Edition) -> dict[str, Any]:
    """Recount the history of one correction under the same contract and fixed frame."""
    native.require(
        first.contract == second.contract
        and first.columns["frame"] == second.columns["frame"]
        and first.columns["rows"] != second.columns["rows"]
        and second.manifest["supersedes"] == first.manifest["claim_digest"],
        "history_mismatch",
    )
    groups = [native.grouped(e.columns) for e in (first, second)]
    fields = {c["id"]: reading_fields(first.contract, c["id"]) for c in first.contract["claims"]}
    counts = {
        name: dict.fromkeys(
            ("added_after_results", "data_changed", "verdict_changed", "verdict_not_recorded"), 0
        )
        for name in fields
    }

    def projected(index: int, name: str, unit: str) -> list[tuple[str, tuple[str, ...]]]:
        return sorted(
            (table, tuple(row["values"][key] for key in sorted(keys)))
            for table, keys in fields[name].items()
            if keys
            for row in groups[index].get(unit, {}).get(table, [])
        )

    for old, new in zip(first.results, second.results, strict=True):
        name, unit = old["claim"], old["unit"]
        native.require((name, unit) == (new["claim"], new["unit"]), "history_mismatch")
        changed = projected(0, name, unit) != projected(1, name, unit)
        verdict = old["verdict"] != new["verdict"]
        native.require(changed or not verdict, "history_mismatch")
        counts[name]["data_changed"] += int(changed)
        counts[name]["verdict_changed"] += int(verdict)
    return {"claims": counts, "no_longer_expected": {}, "changes": [], "change_counts": {}}


def verify_native_history(
    editions: Sequence[tuple[Path, str, str]], *, workers: int | None = None
) -> tuple[KitResult, ...]:
    """Fully replay a native original and optionally one fixed-frame data correction.

    Supply each folder with its independently retained claim digest and promoted
    manifest digest from the ledger. The latter also binds the attestation and
    status. Checks the reported history across these editions, without claiming
    to validate the originating ledger or undisclosed attempts.
    """
    native.require(1 <= len(editions) <= 2, "history_mismatch")
    processes = Workers(worker_count(workers))
    captured: list[_Edition] = []
    checked = []
    try:
        for index, (folder, claim, manifest) in enumerate(editions):
            result = _verify(
                folder, None, None, processes, claim, editions=captured, trusted_edition=manifest
            )
            native.require(
                len(captured) == index + 1
                and result.status == "promoted"
                and result.fully_replayed
                and not any(result.unproven.values()),
                "history_mismatch",
            )
            if index == 0:
                native.require(captured[0].manifest["supersedes"] is None, "history_mismatch")
                history: dict[str, Any] = {}
            else:
                history = _correction_history(captured[0], captured[1])
            native.require(
                canonical_json_bytes(result.headline["history"]) == canonical_json_bytes(history),
                "history_mismatch",
            )
            checked.append(replace(result, history_checked=True))
    finally:
        processes.close()
    return tuple(checked)
