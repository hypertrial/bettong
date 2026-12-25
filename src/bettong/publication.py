"""Publication manifests: evidence rows and CSV, derived text, figure and claim digest."""

import re
import tempfile
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any, Protocol

from bettong.canonical import digest_of, read_failure, sha256_hex
from bettong.contracts import contract_content_sha256, validate_contract
from bettong.errors import PreconditionError, ValidationError, call_adapter
from bettong.evidence import check_evidence, public_url
from bettong.schemas import validate_instance

FIELDS: tuple[str, ...] = ("subject", "result", "example", "figure_alt", "limitation")

_CSV = "evidence.csv"
_UNAVAILABLE = "unavailable"
_NOT_CLAIMED = ("status", "attestation", "claim_digest")
_NOT_EVIDENCE = ("digest", "validator")  # they name the session, and two sessions must reach the same claim
# The rest names session records.
_AUDITED = ("investigation", "contract_content_sha256", "frame", "counts", "claims")
_FIGURE_NAME = re.compile(r"figure\.[a-z0-9]+")
# What a spreadsheet may read as a formula. A leading apostrophe is included so that escaping can be undone.
_FORMULA = re.compile(r"[\t\r\n']|[\s\x00-\x1f\ufeff]*[=+\-@\uff1d\uff0b\uff0d\uff20]")
_NEGATIVE_NUMBER = re.compile(r"-[0-9]+(?:[./][0-9]+)?")
_NEEDS_QUOTES = re.compile(r"[,;\"\x00-\x1f\x85\u2028\u2029]")


class FormatterAdapter(Protocol):
    """A lab's publication formatter. It must be deterministic: its output is derived again and compared.

    A lab that publishes a figure also sets the attribute figure_name to "figure.<extension>" in lower case.
    Both methods receive a fresh copy of evidence_rows().
    """

    def derive_fields(self, evidence_rows: list[dict[str, str]], /) -> dict[str, str | None]:
        """Return the manifest text for any of FIELDS. A field left out is published as null."""
        ...

    def regenerate_figure(self, out_path: Path, evidence_rows: list[dict[str, str]], /) -> None:
        """Write the figure to out_path. Called only when figure_name is set."""
        ...


def evidence_rows(evidence: Sequence[Mapping[str, Any]]) -> list[dict[str, str]]:
    """Return one flat row per evidence record, sorted by (claim_id, unit_ref) and independent of the input
    order.

    Columns are claim_id, unit_ref, verdict, then reported.<field> and recomputed.<field> for every field
    that any record has. A column that no record of the row's claim has is "not used". Any other value that is
    null, blank or absent from a record becomes "unavailable".
    Raises the ValidationError codes of check_evidence. No side effects.
    """
    for record in evidence:
        check_evidence(record)
    fields = sorted(
        {(side, f) for record in evidence for side in ("reported", "recomputed") for f in record[side]}
    )
    used = {
        (record["subject"]["grain"]["claim_id"], side, f)
        for record in evidence
        for side, f in fields
        if f in record[side]
    }
    rows = [
        {
            "claim_id": record["subject"]["grain"]["claim_id"],
            "unit_ref": record["subject"]["ref"],
            "verdict": record["verdict"],
            **{
                f"{side}.{field}": _shown(record[side].get(field))
                if (record["subject"]["grain"]["claim_id"], side, field) in used
                else "not used"
                for side, field in fields
            },
        }
        for record in evidence
    ]
    return sorted(rows, key=lambda row: tuple(row.values()))


def build_evidence_csv(rows: Sequence[Mapping[str, str | None]], columns: Sequence[str]) -> bytes:
    r"""Return rows as UTF-8 CSV: a header, then the given columns in order, each line ending in "\n".

    A null, blank or absent value is written as "unavailable". A cell that a spreadsheet could run as a
    formula, or that starts with an apostrophe, gets one leading apostrophe; remove it to recover the value.
    Plain negative numbers ("-3", "-3/4", "-0.5") are left alone. Cells with separators, quotes, line breaks
    or control characters are quoted, so a line break inside a value cannot start a new record.

    A reported.<table>.<field> column that no row has is "not used": every pair that would use it is missing.
    Raises ValidationError csv_column_unknown for any other column that no row has. With no rows the columns
    cannot be checked and only the header is returned. No side effects.
    """
    have = {name for row in rows for name in row}
    absent = {name for name in columns if name.startswith("reported.") and name.count(".") == 2} - have
    unknown = set(columns) - have - absent if rows else set()
    if unknown:
        raise ValidationError(
            f"no evidence row has the columns: {', '.join(sorted(unknown))}",
            code="csv_column_unknown",
            next_action="Use claim_id, unit_ref, verdict, reported.<table>.<field> or recomputed.<field>.",
        )
    lines = [
        columns,
        *(["not used" if name in absent else _shown(row.get(name)) for name in columns] for row in rows),
    ]
    return "".join(",".join(map(_cell, line)) + "\n" for line in lines).encode("utf-8")


def derive_publication(
    rows: Sequence[Mapping[str, str]], columns: Sequence[str], formatter: FormatterAdapter | None = None
) -> tuple[dict[str, str | None], dict[str, bytes]]:
    """Return the manifest fields and the published files ({name: bytes}) that rows and formatter give.

    The files are evidence.csv, and the figure when formatter has a figure_name. Without a formatter every
    field is None. The formatter gets fresh copies of rows, and draws in a temporary directory.

    Raises ValidationError: csv_column_unknown, and formatter_invalid (a bad figure_name, a result that is not
    text for FIELDS, or no figure written). Raises BettongError (adapter_failed) naming only the type of any
    other exception from the formatter; its Bettong errors keep their kind and code, not their message. Raises PreconditionError
    (write_failed, file_unreadable) when the temporary directory fails. No lasting side effects.
    """
    files = {_CSV: build_evidence_csv(rows, columns)}
    fields: dict[str, str | None] = dict.fromkeys(FIELDS)
    if formatter is None:
        return fields, files
    derived = call_adapter(
        "formatter's derive_fields", lambda: formatter.derive_fields([dict(row) for row in rows])
    )
    if (
        not isinstance(derived, dict)
        or not derived.keys() <= set(FIELDS)
        or not all(value is None or isinstance(value, str) for value in derived.values())
    ):
        raise _formatter_invalid(f"derive_fields must return text or None for: {', '.join(FIELDS)}")
    name = getattr(formatter, "figure_name", None)
    if name is not None:
        if not isinstance(name, str) or not _FIGURE_NAME.fullmatch(name):
            raise _formatter_invalid('figure_name must be "figure.<extension>" in lower case')
        files[name] = _draw(formatter, name, rows)
    return {**fields, **derived}, files


def build_manifest(
    *,
    contract: Mapping[str, Any],
    status: str,
    fields: Mapping[str, str | None],
    sources: Sequence[Mapping[str, Any]],
    files: Mapping[str, str],
    evidence: Sequence[Mapping[str, Any]] | None = None,
    audit: Mapping[str, Any] | None = None,
    attestation: str | None = None,
    supersedes: str | None = None,
) -> dict[str, Any]:
    """Return a manifest for contract that validate_manifest(manifest, contract=contract) accepts.

    Params: fields gives text for any of FIELDS, the rest are null; sources each hold id, url and sha256, and
    are stored sorted, with the query and fragment of url dropped; files maps published names to SHA-256;
    evidence and audit are the records and the audit report that the manifest is about, needed for every status
    but draft, which may have neither; evidence_content_sha256 covers each record except its digest and
    validator, in any order, and audit_content_sha256 the audit's investigation, contract hash, frame, counts and
    claims;
    attestation is the digest of the attestation; supersedes is the claim digest of the edition replaced.
    Not checked: that the audit's rows and counts agree with the evidence, as the pipeline and verify_replay_kit do.
    Raises ValidationError: field_unknown (fields has a name outside FIELDS), source_invalid, contract_mismatch
    (also for a record or an audit of another contract), and the other codes of validate_manifest, check_evidence
    and validate_contract. No side effects.
    """
    if not fields.keys() <= set(FIELDS):
        raise ValidationError(
            "fields has a name that is not a manifest text field",
            code="field_unknown",
            next_action=f"Use only: {', '.join(FIELDS)}.",
        )
    validate_contract(contract)
    contract_sha256 = contract_content_sha256(contract)
    for record in evidence or ():
        check_evidence(record)
    manifest = {
        **dict.fromkeys(FIELDS),
        **fields,
        "schema": "bettong.manifest/3",
        "investigation": contract.get("investigation"),
        "status": status,
        "contract_content_sha256": contract_sha256,
        "evidence_content_sha256": None
        if evidence is None
        else _evidence_content_sha256(evidence, contract_sha256),
        "audit_content_sha256": None if audit is None else _audit_content_sha256(audit, contract_sha256),
        "sources": sorted(
            ({**source, "url": public_url(source.get("url", ""))} for source in sources), key=digest_of
        ),
        "files": dict(files),
        "attestation": attestation,
        "supersedes": supersedes,
    }
    manifest["claim_digest"] = claim_digest_for(manifest)
    validate_manifest(manifest, contract=contract)
    return manifest


def claim_digest_for(manifest: Mapping[str, Any]) -> str:
    """Return the digest of everything in manifest except status, attestation and claim_digest.

    It therefore stays the same from candidate to promoted. Raises ValidationError (not_canonical).
    """
    return digest_of({key: value for key, value in manifest.items() if key not in _NOT_CLAIMED})


def _evidence_content_sha256(evidence: Sequence[Mapping[str, Any]], contract_sha256: str) -> str:
    """Return the digest of records that pass check_evidence. Raises ValidationError (contract_mismatch)."""
    if any(record["contract"]["content_sha256"] != contract_sha256 for record in evidence):
        raise _refused("contract_mismatch", "an evidence record was made under another contract")
    records = [{k: v for k, v in record.items() if k not in _NOT_EVIDENCE} for record in evidence]
    return digest_of(sorted(records, key=digest_of))


def _audit_content_sha256(audit: Mapping[str, Any], contract_sha256: str) -> str:
    """Return the digest of an audit's claim. Raises ValidationError (schema_invalid, contract_mismatch)."""
    validate_instance("audit-report", audit)
    if audit["contract_content_sha256"] != contract_sha256:
        raise _refused("contract_mismatch", "the audit was made under another contract")
    return digest_of({name: audit[name] for name in _AUDITED})


def validate_manifest(
    manifest: Mapping[str, Any],
    *,
    contract: Mapping[str, Any] | None = None,
    evidence: Sequence[Mapping[str, Any]] | None = None,
    audit: Mapping[str, Any] | None = None,
    formatter: FormatterAdapter | None = None,
    read_file: Callable[[str], bytes] | None = None,
) -> None:
    """Check a manifest, and derive again whatever the given arguments allow.

    Always: the schema; a draft has no figure_alt and no files; only evidence.csv and figure.<extension> are
    listed; every source url is public; the claim digest.
    contract: its own validity, the content hash and investigation, and the status its mode allows
    (exploratory: draft or preliminary; other modes: anything but preliminary).
    read_file (published name -> bytes): the bytes of every listed file match its digest.
    audit (an audit report): its schema, that it was made under the manifest's contract, and that
    audit_content_sha256 is about it.
    evidence (sealed records; needs contract): each passes check_evidence and names that contract, evidence_content_sha256 is about
    exactly these records, and evidence.csv equals a rebuild.
    formatter (needs evidence): every one of FIELDS and the figure equal what the formatter gives now.
    Nothing is derived for a draft, which carries no claims. An attestation is not checked here.

    Raises ValidationError: schema_invalid, draft_has_claims, file_name_invalid, source_invalid,
    claim_digest_mismatch, contract_mismatch, status_not_allowed, file_mismatch, audit_mismatch,
    evidence_mismatch, csv_mismatch, derivation_mismatch, figure_mismatch, and the codes of validate_contract and
    check_evidence. Raises PreconditionError (validation_input_missing) for formatter without evidence or
    evidence without contract, and the errors of derive_publication. Exceptions from read_file pass through. No lasting side effects.
    """
    if (formatter is not None and evidence is None) or (evidence is not None and contract is None):
        raise PreconditionError(
            "a formatter needs evidence, and evidence needs a contract, before anything can be derived again",
            code="validation_input_missing",
            next_action="Pass contract and evidence together with the formatter.",
        )
    validate_instance("manifest", manifest)
    files, draft = manifest["files"], manifest["status"] == "draft"
    if draft and (files or manifest["figure_alt"] is not None):
        raise _refused("draft_has_claims", "a draft manifest has files or figure text")
    if not all(name == _CSV or _FIGURE_NAME.fullmatch(name) for name in files):
        raise _refused("file_name_invalid", f"files may only list {_CSV} and figure.<extension>")
    require_public_urls(manifest["sources"])
    if manifest["claim_digest"] != claim_digest_for(manifest):
        raise _refused("claim_digest_mismatch", "claim_digest does not match the manifest content")
    if contract is not None:
        validate_contract(contract)
        if (manifest["contract_content_sha256"], manifest["investigation"]) != (
            contract_content_sha256(contract),
            contract["investigation"],
        ):
            raise _refused("contract_mismatch", "the manifest was made under another contract")
        if not draft and (manifest["status"] == "preliminary") != (contract["mode"] == "exploratory"):
            raise _refused(
                "status_not_allowed",
                f"a {contract['mode']} contract cannot have a {manifest['status']} manifest",
            )
    if read_file is not None:
        for name, digest in sorted(files.items()):
            if sha256_hex(read_file(name)) != digest:
                raise _refused("file_mismatch", f"{name} does not match its digest in the manifest")
    if draft:
        return
    if audit is not None:
        if manifest["audit_content_sha256"] != _audit_content_sha256(
            audit, manifest["contract_content_sha256"]
        ):
            raise _refused(
                "audit_mismatch", "the manifest was made from an audit with another frame or counts"
            )
    if evidence is None or contract is None:
        return
    rows = evidence_rows(evidence)
    if manifest["evidence_content_sha256"] != _evidence_content_sha256(
        evidence, manifest["contract_content_sha256"]
    ):
        raise _refused("evidence_mismatch", "the manifest was made from other evidence records")
    fields, rebuilt = derive_publication(rows, contract["publication"]["csv_columns"], formatter)
    digests = {name: sha256_hex(data) for name, data in rebuilt.items()}
    if files.get(_CSV) != digests[_CSV]:
        raise _refused("csv_mismatch", f"{_CSV} differs from a rebuild from the evidence rows")
    if formatter is None:
        return
    differing = [name for name in FIELDS if manifest[name] != fields[name]]
    if differing:
        raise _refused("derivation_mismatch", f"text differs from the evidence in: {', '.join(differing)}")
    if files != digests:
        raise _refused(
            "figure_mismatch", "the figure differs from a regeneration, is missing or is unexpected"
        )


def require_public_urls(sources: Sequence[Mapping[str, Any]]) -> None:
    """Check that the url of every source is already in the form public_url records.

    Raises ValidationError (source_invalid) without repeating the url. No side effects.
    """
    if any(public_url(source["url"]) != source["url"] for source in sources):
        raise _refused("source_invalid", "a recorded source url has a query or fragment")


def _shown(value: str | None) -> str:
    return value if value and value.strip() else _UNAVAILABLE


def _cell(value: str) -> str:
    # Quoted by hand: which cells csv.QUOTE_MINIMAL quotes has changed between Python releases.
    if _FORMULA.match(value) and not _NEGATIVE_NUMBER.fullmatch(value):
        value = "'" + value
    return '"' + value.replace('"', '""') + '"' if _NEEDS_QUOTES.search(value) else value


def _draw(formatter: FormatterAdapter, name: str, rows: Sequence[Mapping[str, str]]) -> bytes:
    try:
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / name
            call_adapter(
                "formatter's regenerate_figure",
                lambda: formatter.regenerate_figure(path, [dict(row) for row in rows]),
            )
            if path.is_symlink() or not path.is_file():
                raise _formatter_invalid("regenerate_figure did not write a regular file")
            try:
                return path.read_bytes()
            except OSError as error:
                raise read_failure(path, error) from error
    except OSError as error:
        raise PreconditionError(
            f"cannot use a temporary directory: {error.strerror}",
            code="write_failed",
            next_action="Check that the system temporary directory is writable and has free space.",
        ) from error


def _formatter_invalid(problem: str) -> ValidationError:
    return ValidationError(problem, code="formatter_invalid", next_action="Correct the lab's formatter.")


def _refused(code: str, message: str) -> ValidationError:
    return ValidationError(
        message, code=code, next_action="Do not publish this manifest. Build a new one from the evidence."
    )
