"""Replay kits: a folder that lets anyone check an investigation's evidence offline."""

import re
import stat
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from bettong.audit import audit_failures
from bettong.canonical import (
    canonical_json_bytes,
    digest_of,
    loads_strict,
    read_failure,
    sha256_hex,
    write_atomic,
)
from bettong.contracts import contract_content_sha256, validate_contract
from bettong.errors import PreconditionError, ValidationError
from bettong.evidence import ReplayAdapter, check_evidence, replay_evidence
from bettong.ledger import required_statements, verify_attestation
from bettong.publication import require_public_urls, validate_manifest
from bettong.schemas import validate_instance
from bettong.solver import DECISIVE, Solver

_SUMS = "SHA256SUMS"
_REQUIRED = ("audit.json", "contract.json")
_QUALIFIED = ("attested", "promoted", "retired")  # the manifest statuses that only a passing audit can reach
_NAME = r"(?:contract|audit|manifest|attestation)\.json|evidence/[0-9a-f]{64}\.json"
_SUMS_LINE = re.compile(rf"([0-9a-f]{{64}})  ({_NAME})\n")


@dataclass(frozen=True)
class KitResult:
    """Outcome of verify_replay_kit. Only the records counted in verified had their verdict derived again.

    records holds one dict per evidence record, sorted by (claim_id, unit_ref): claim_id, unit_ref, digest, recorded (the verdict in
    the record), status ("verified" or "inconclusive"), verdict and detail, the last three as in ReplayResult.
    A kit is fully replayed only when at least one record is "verified" and every record with a recorded SAT or UNSAT
    is. The other recorded verdicts decide nothing and are always inconclusive.

    claim_digest and status are those of the kit's manifest, or None without one. They say what the evidence is
    bound to, and the replay does not vouch for it: anyone can make a kit that replays. To know that it is the
    published claim, compare both with the publication or the ledger.
    """

    claim_digest: str | None
    status: str | None
    verified: int
    inconclusive: int
    records: tuple[dict[str, str], ...]

    @property
    def fully_replayed(self) -> bool:
        """Return whether every record with a recorded SAT or UNSAT was verified, and at least one was."""
        return self.verified > 0 and all(
            item["status"] == "verified" for item in self.records if item["recorded"] in DECISIVE
        )


def build_replay_kit(
    out_dir: Path,
    *,
    contract: Mapping[str, Any],
    audit: Mapping[str, Any],
    evidence: Sequence[Mapping[str, Any]],
    manifest: Mapping[str, Any] | None = None,
    attestation: Mapping[str, Any] | None = None,
) -> dict[str, str]:
    """Write a replay kit to out_dir and return {file name: SHA-256} for every file SHA256SUMS lists.

    The kit holds contract.json, audit.json, evidence/<digest>.json, manifest.json and attestation.json when
    given, and SHA256SUMS. Its bytes depend only on the arguments, not on the order of evidence. Everything
    verify_replay_kit checks, except the replay itself, is checked before the first write.

    Raises PreconditionError: kit_not_empty (out_dir is not absent or an empty real directory), write_failed
    and file_unreadable. Raises ValidationError (not_canonical) and the codes of verify_replay_kit.
    Side effects: creates out_dir and its parents, and writes the files. SHA256SUMS is written last, so a
    build that fails leaves a folder that does not verify; delete it before trying again.
    """
    payloads: dict[str, Any] = {"contract.json": contract, "audit.json": audit}
    payloads |= {f"evidence/{record.get('digest')}.json": record for record in evidence}
    payloads |= {} if manifest is None else {"manifest.json": manifest}
    payloads |= {} if attestation is None else {"attestation.json": attestation}
    files = {name: canonical_json_bytes(payload) for name, payload in sorted(payloads.items())}
    _check_content(files)
    digests = {name: sha256_hex(data) for name, data in files.items()}
    try:
        if out_dir.is_symlink() or (out_dir.exists() and (not out_dir.is_dir() or any(out_dir.iterdir()))):
            raise PreconditionError(
                f"the kit needs a new or empty directory: {out_dir}",
                code="kit_not_empty",
                next_action="Choose a path that does not exist yet, or an empty directory.",
            )
        (out_dir / "evidence").mkdir(parents=True)
    except OSError as error:
        raise PreconditionError(
            f"cannot write {out_dir}: {error.strerror}",
            code="write_failed",
            next_action="Check that the parent directory is writable and has free space.",
        ) from error
    try:
        for name, data in files.items():
            write_atomic(out_dir / name, data)
        write_atomic(out_dir / _SUMS, _sums(digests))
    except BaseException:
        (out_dir / _SUMS).unlink(missing_ok=True)  # its own directory fsync may be what failed
        raise
    return digests


def verify_replay_kit(
    kit_dir: Path, *, solver: Solver | None = None, adapter: ReplayAdapter | None = None
) -> KitResult:
    """Check a kit using nothing but its folder, then replay every evidence record.

    Params: solver replays "smtlib" payloads, within the contract's timeout; adapter replays the lab's
    "lean-input" and "exact" payloads. A record whose solver or adapter is absent is inconclusive.

    Checks: only regular files, all listed in SHA256SUMS with the right digest; one contract throughout;
    audit rows and evidence match one to one in claim, unit, source, verdict and digest; the audit's counts, total
    and per claim; public
    source urls; the manifest, whose claim digest covers the evidence and the audit's frame and counts, and which
    must cite the id, url and sha256 of every evidence source, with evidence.csv rebuilt from the evidence; when there is an attestation, or the manifest is attested, promoted
    or retired, that the contract is not exploratory and the audit passes audit_failures, so that every claim is
    covered; the attestation, which must be about that manifest and from a session that made none of the evidence.
    Not checked, because the kit cannot show it: which units are missing (only how many), the manifest's
    text and figure (they need the lab's formatter), the ledger event the attestation names, and what the claim
    digest leaves out: each record's validator, the audit's inputs and generated_by, the manifest's status and the
    attestation itself. A bare kit, without a manifest, binds nothing to a claim, and nor does a draft. So a
    kit that passes is the published claim only if claim_digest and status in the result are those published.

    Raises ValidationError: kit_path_unsafe (a symlink or special file), kit_sums_invalid, kit_missing_file,
    kit_unlisted_file, kit_digest_mismatch, invalid_json, contract_mismatch, kit_audit_mismatch,
    duplicate_unit, kit_not_qualified, kit_source_uncited, source_invalid, attestation_mismatch, and the codes
    of validate_contract, check_evidence, validate_manifest, verify_attestation (also PolicyDeniedError) and
    replay_evidence.
    Raises PreconditionError: file_missing (no kit_dir) and file_unreadable. No side effects.
    """
    files = _read_kit(kit_dir)
    contract, evidence, manifest = _check_content(files)
    records = []
    for record in evidence:
        result = replay_evidence(
            record, solver=solver, adapter=adapter, timeout_seconds=contract["solver"]["timeout_seconds"]
        )
        records.append(
            {
                "claim_id": record["subject"]["grain"]["claim_id"],
                "unit_ref": record["subject"]["ref"],
                "digest": record["digest"],
                "recorded": record["verdict"],
                "status": result.status,
                "verdict": result.verdict.value,
                "detail": result.detail,
            }
        )
    verified = sum(item["status"] == "verified" for item in records)
    return KitResult(
        claim_digest=None if manifest is None else manifest["claim_digest"],
        status=None if manifest is None else manifest["status"],
        verified=verified,
        inconclusive=len(records) - verified,
        records=tuple(records),
    )


def _read_kit(kit_dir: Path) -> dict[str, bytes]:
    """Return the listed files after checking that the folder holds exactly them, with the listed digests."""
    try:
        found = _find_files(kit_dir)
        if _SUMS not in found:
            raise _refused("kit_missing_file", f"the kit has no {_SUMS}")
        sums = (kit_dir / _SUMS).read_bytes()
        listed = {name: digest for digest, name in _SUMS_LINE.findall(sums.decode("utf-8", "replace"))}
        if _sums(listed) != sums:  # also refuses repeated, unsorted, malformed and out-of-kit entries
            raise _refused("kit_sums_invalid", f"{_SUMS} is not a sorted list of kit files")
        if missing := sorted({*listed, *_REQUIRED} - found) or sorted(set(_REQUIRED) - listed.keys()):
            raise _refused("kit_missing_file", f"the kit lacks {missing[0]}, or does not list it")
        if unlisted := sorted(found - listed.keys() - {_SUMS}):
            raise _refused("kit_unlisted_file", f"{_SUMS} does not list {unlisted[0]!r}")
        files = {name: (kit_dir / name).read_bytes() for name in listed}
    except OSError as error:
        raise read_failure(kit_dir, error) from error
    for name, data in files.items():
        if sha256_hex(data) != listed[name]:
            raise _refused("kit_digest_mismatch", f"{name} does not match its digest in {_SUMS}")
    return files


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
    files: Mapping[str, bytes],
) -> tuple[dict[str, Any], list[dict[str, Any]], dict[str, Any] | None]:
    """Check that the kit's documents are valid and agree. Return the contract, the evidence by
    (claim_id, unit_ref), and the manifest.
    """
    documents = {name: loads_strict(data) for name, data in files.items()}
    if None in documents.values():  # it would pass for an absent file below
        raise _refused("schema_invalid", "a file in the kit holds only null")
    contract, audit = documents["contract.json"], documents["audit.json"]
    manifest, attestation = documents.get("manifest.json"), documents.get("attestation.json")
    validate_contract(contract)
    validate_instance("audit-report", audit)
    identity = (contract["investigation"], contract_content_sha256(contract))
    failed = sorted({failure["code"] for failure in audit_failures(audit, contract)})
    if contract["mode"] == "exploratory":
        failed.append("exploratory_not_promotable")
    if "contract_mismatch" in failed:
        raise _refused(
            "contract_mismatch",
            "the audit was made under another contract, or its frame kind is not its mode's",
        )

    evidence = []
    for name, record in documents.items():
        if not name.startswith("evidence/"):
            continue
        check_evidence(record)
        if name != f"evidence/{record['digest']}.json":
            raise _refused("kit_audit_mismatch", "an evidence file is not named after its record")
        made_under = (record["investigation"], record["contract"]["content_sha256"])
        if made_under != identity or record["contract"]["version"] != contract["version"]:
            raise _refused("contract_mismatch", "an evidence record was made under another contract")
        require_public_urls([record["source"]])
        evidence.append(record)
    evidence.sort(key=lambda record: (*_pair(record), record["digest"]))
    _check_audit(audit, evidence, failed)

    if manifest is not None:
        validate_manifest(manifest, contract=contract, evidence=evidence, audit=audit)
        if failed and (attestation is not None or manifest["status"] in _QUALIFIED):
            raise _refused(
                "kit_not_qualified", f"the publication is attested, but fails the gates: {', '.join(failed)}"
            )
        cited = {_source_key(source) for source in manifest["sources"]}
        if any(_source_key(record["source"]) not in cited for record in evidence):
            raise _refused("kit_source_uncited", "the manifest does not cite a source that the evidence uses")
    if attestation is None:
        if manifest is not None and manifest["attestation"] is not None:
            raise _refused("kit_missing_file", "the manifest names an attestation that the kit lacks")
        return contract, evidence, manifest
    if manifest is None:
        raise _refused("kit_missing_file", "the kit has an attestation but not the manifest it is about")
    sessions = {record["validator"]["actor"]["session_id"] for record in evidence}
    verify_attestation(
        attestation,
        subject_digest=manifest["claim_digest"],
        operator_session_ids=sessions,
        statements=required_statements(contract),
    )
    if manifest["attestation"] not in (None, digest_of(attestation)):
        raise _refused("attestation_mismatch", "the manifest names another attestation")
    return contract, evidence, manifest


def _source_key(source: Mapping[str, Any]) -> tuple[str, str, str]:
    return source["id"], source["url"], source["sha256"]


def _check_audit(
    audit: Mapping[str, Any], evidence: Sequence[Mapping[str, Any]], failed: Sequence[str]
) -> None:
    made = [(*_pair(r), r["source"]["sha256"], r["verdict"], r["digest"]) for r in evidence]
    audited = [
        (r["claim_id"], r["unit_ref"], r["source_sha256"], r["verdict"], r["evidence_digest"])
        for r in audit["rows"]
    ]
    if sorted(audited) != sorted(made):
        raise _refused("kit_audit_mismatch", "audit rows and evidence records do not match one to one")
    if "duplicate_unit" in failed:
        raise _refused("duplicate_unit", "a claim has more than one evidence record for a unit")
    if "out_of_frame" in failed:
        raise _refused("kit_audit_mismatch", "the audit has rows for a claim the contract does not have")
    if "count_mismatch" in failed:
        raise _refused("kit_audit_mismatch", "the audit's counts do not match its rows")


def _pair(record: Mapping[str, Any]) -> tuple[str, str]:
    return record["subject"]["grain"]["claim_id"], record["subject"]["ref"]


def _sums(digests: Mapping[str, str]) -> bytes:
    return "".join(f"{digests[name]}  {name}\n" for name in sorted(digests)).encode("utf-8")


def _raise(error: OSError) -> None:
    raise error


def _refused(code: str, message: str) -> ValidationError:
    return ValidationError(
        message, code=code, next_action="Do not rely on this kit. Get a fresh copy, or have it built again."
    )
