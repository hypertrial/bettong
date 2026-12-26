"""Publication manifests: evidence rows and CSV, derived text, figure and claim digest."""

import hashlib
import json
import re
import tempfile
from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from functools import partial
from itertools import batched
from pathlib import Path
from typing import Any, Protocol

from bettong.canonical import digest_of, read_failure, sha256_hex
from bettong.contracts import contract_content_sha256, validate_contract
from bettong.errors import BettongError, PreconditionError, ValidationError, call_adapter
from bettong.evidence import checked_packs, public_url
from bettong.schemas import validate_instance

FIELDS: tuple[str, ...] = ("subject", "result", "example", "figure_alt", "limitation")

_CSV = "evidence.csv"
_UNAVAILABLE = "unavailable"
_NOT_CLAIMED = ("status", "attestation", "claim_digest")
# They name the session and what it stored, and two sessions must reach the same claim.
_NOT_AUDIT_CLAIM = ("made_by", "inputs")
_PIECE = 1000  # CSV rows written at once
_FIGURE_NAME = re.compile(r"figure\.[a-z0-9]+")
# What a spreadsheet may read as a formula. A leading apostrophe is included so that escaping can be undone.
_FORMULA = re.compile(r"[\t\r\n']|[\s\x00-\x1f\ufeff]*[=+\-@\uff1d\uff0b\uff0d\uff20]")
_NEGATIVE_NUMBER = re.compile(r"-[0-9]+(?:[./][0-9]+)?")
_NEEDS_QUOTES = re.compile(r"[,;\"\x00-\x1f\x85\u2028\u2029]")


class FormatterAdapter(Protocol):
    """A lab's publication formatter. It must be deterministic: its output is derived again and compared.

    A lab that publishes a figure also sets the attribute figure_name to "figure.<extension>" in lower case.
    Both methods receive the rows of evidence_rows() as an iterable without length or index. Each walk of it is a
    new, complete pass over fresh copies, reading the evidence as it goes: keep only what is needed.
    """

    def derive_fields(self, evidence_rows: Iterable[dict[str, str]], /) -> dict[str, str | None]:
        """Return the manifest text for any of FIELDS. A field left out is published as null."""
        ...

    def regenerate_figure(self, out_path: Path, evidence_rows: Iterable[dict[str, str]], /) -> None:
        """Write the figure to out_path. Called only when figure_name is set."""
        ...


def evidence_rows(
    evidence: Iterable[Sequence[Mapping[str, Any]]],
    *,
    contract: Mapping[str, Any] | None = None,
    listed: Sequence[Mapping[str, Any]] | None = None,
) -> Iterable[dict[str, str]]:
    """Return one flat row per evidence record, in the order of the evidence, which is (claim_id, unit_ref).

    evidence gives the packs of records in the order of their index, and must be able to do so again: the result
    reads it once now, for the names of the columns, and again each time it is iterated, holding one pack at a
    time. contract and listed are as in checked_packs, which compares them on every pass, and checks a pack in
    full each time it is given as objects, but only once when Bettong reads it from disk itself.

    Columns are claim_id, unit_ref, verdict, then reported.<field> and recomputed.<field> for every field
    that any record has. A column that no record of the row's claim has is "not used". Any other value that is
    null, blank or absent from a record becomes "unavailable".
    Raises the ValidationError codes of checked_packs, and the errors of iterating evidence. No side effects
    beyond those of checked_packs.
    """
    return _Rows(evidence, contract, listed)


class _Rows:
    """The rows of evidence_rows. columns holds every column a row has, and is empty without rows."""

    def __init__(
        self,
        evidence: Iterable[Sequence[Mapping[str, Any]]],
        contract: Mapping[str, Any] | None,
        listed: Sequence[Mapping[str, Any]] | None,
    ) -> None:
        if isinstance(evidence, Iterator):  # it could not be read a second time
            evidence = list(evidence)
        self._packs = partial(checked_packs, evidence, contract=contract, listed=listed, need="rows")
        self._used: set[tuple[str, str, str]] = set()  # (claim_id, side, field)
        self.columns: set[str] = set()
        for entry, records in self._packs():
            self.columns |= {"claim_id", "unit_ref", "verdict"}
            self._used |= {
                (entry["claim_id"], side, name)
                for record in records
                for side in ("reported", "recomputed")
                for name in record[side]
            }
        self._fields = sorted({(side, name) for _, side, name in self._used})
        self.columns |= {f"{side}.{name}" for side, name in self._fields}

    def __iter__(self) -> Iterator[dict[str, str]]:
        for entry, records in self._packs():
            claim_id = entry["claim_id"]
            for record in records:
                yield {
                    "claim_id": claim_id,
                    "unit_ref": record["subject"]["ref"],
                    "verdict": record["verdict"],
                    **{
                        f"{side}.{name}": _shown(record[side].get(name))
                        if (claim_id, side, name) in self._used
                        else "not used"
                        for side, name in self._fields
                    },
                }


def build_evidence_csv(rows: Iterable[Mapping[str, str | None]], columns: Sequence[str]) -> bytes:
    r"""Return rows as UTF-8 CSV: a header, then the given columns in order, each line ending in "\n".

    A null, blank or absent value is written as "unavailable". A cell that a spreadsheet could run as a
    formula, or that starts with an apostrophe, gets one leading apostrophe; remove it to recover the value.
    Plain negative numbers ("-3", "-3/4", "-0.5") are left alone. Cells with separators, quotes, line breaks
    or control characters are quoted, so a line break inside a value cannot start a new record.

    A reported.<table>.<field> column that no row has is "not used": every pair that would use it is missing.
    Raises ValidationError csv_column_unknown for any other column that no row has. With no rows the columns
    cannot be checked and only the header is returned. No side effects.
    """
    rows = list(rows)
    return b"".join(_csv_pieces(rows, columns, {name for row in rows for name in row}))


def _csv_pieces(
    rows: Iterable[Mapping[str, str | None]], columns: Sequence[str], have: set[str]
) -> Iterator[bytes]:
    """Return the pieces of the CSV of build_evidence_csv. have holds the columns of rows, none without rows."""
    absent = {name for name in columns if name.startswith("reported.") and name.count(".") == 2} - have
    unknown = set(columns) - have - absent if have else set()
    if unknown:  # raised here, before the first piece
        raise ValidationError(
            f"no evidence row has the columns: {', '.join(sorted(unknown))}",
            code="csv_column_unknown",
            next_action="Use claim_id, unit_ref, verdict, reported.<table>.<field> or recomputed.<field>.",
        )

    def pieces() -> Iterator[bytes]:
        yield (",".join(map(_cell, columns)) + "\n").encode("utf-8")
        for batch in batched(rows, _PIECE):
            lines = (
                ["not used" if name in absent else _shown(row.get(name)) for name in columns] for row in batch
            )
            yield "".join(",".join(map(_cell, line)) + "\n" for line in lines).encode("utf-8")

    return pieces()


def derive_publication(
    rows: Iterable[Mapping[str, str]],
    columns: Sequence[str],
    formatter: FormatterAdapter | None = None,
    *,
    write: Callable[[Iterable[bytes]], Any] = b"".join,
) -> tuple[dict[str, str | None], dict[str, Any]]:
    """Return the manifest fields and the published files, {name: what write made of its pieces}, that rows and
    formatter give. By default that is the file's bytes.

    rows are those of evidence_rows, which are read again for each file and formatter call, or a sequence of
    rows. The files are evidence.csv, written in pieces, and the figure when formatter has a figure_name. Without
    a formatter every field is None. The formatter gets fresh copies of rows, and draws in a temporary directory.

    Raises ValidationError: csv_column_unknown, and formatter_invalid (a bad figure_name, a result that is not
    text for FIELDS, or no figure written). Raises BettongError (adapter_failed) naming only the type of any
    other exception from the formatter; its Bettong errors keep their kind and code, not their message. What fails
    while the formatter reads the rows, a refusal of the evidence or an interrupt included, is raised, whatever
    the formatter does with it. Raises
    PreconditionError (write_failed, file_unreadable) when the temporary directory fails, and the errors of
    write. No lasting side effects beyond those of write.
    """
    if isinstance(rows, _Rows):
        have = rows.columns
    else:
        rows = list(rows)
        have = {name for row in rows for name in row}
    files = {_CSV: write(_csv_pieces(rows, columns, have))}
    fields: dict[str, str | None] = dict.fromkeys(FIELDS)
    if formatter is None:
        return fields, files
    failed: list[BaseException] = []  # one for all calls: a formatter may keep the rows of an earlier one
    derived = _lent("formatter's derive_fields", formatter.derive_fields, rows, failed)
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
        files[name] = write([_draw(formatter, name, rows, failed)])
    return {**fields, **derived}, files


def _lent(
    what: str,
    use: Callable[[Iterable[dict[str, str]]], Any],
    rows: Iterable[Mapping[str, str]],
    failed: list[BaseException],
) -> Any:
    """Call lab code with copies of rows, which it may walk again. failed takes what stops a walk."""

    class Lent:
        def __iter__(self) -> Iterator[dict[str, str]]:
            try:
                yield from (dict(row) for row in rows)
            except (Exception, KeyboardInterrupt) as error:  # not GeneratorExit: a walk may be left
                failed.append(error)
                raise

    try:
        result = call_adapter(what, lambda: use(Lent()))
    except BettongError:
        if not failed:
            raise
    # The lab's code passed it on or caught it: either way it is not the lab's failure, and what it read is a part.
    if failed:
        raise failed[0]
    return result


def build_manifest(
    *,
    contract: Mapping[str, Any],
    status: str,
    fields: Mapping[str, str | None],
    sources: Sequence[Mapping[str, Any]],
    files: Mapping[str, str],
    audit: Mapping[str, Any] | None = None,
    attestation: str | None = None,
    supersedes: str | None = None,
    reviews: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Return a manifest for contract that validate_manifest(manifest, contract=contract) accepts.

    Params: fields gives text for any of FIELDS, the rest are null; sources each hold id, url and sha256, and
    are stored sorted, with the query and fragment of url dropped; files maps published names to SHA-256;
    audit is the audit report that the manifest is about, needed for every status but draft, which may have none.
    audit_content_sha256 covers all of it but made_by and inputs, so the digests of the packs of evidence too.
    Unless the status is draft, the headline precedes the lab text and result ends with the audit's sentence
    about the second reader (fields gives the
    text before it); attestation is the digest of the attestation; supersedes is the claim digest of the edition replaced.
    reviews gives stable review outcomes, including those cleared. A restricted edition has no lab fields or files.
    Not checked: that the audit agrees with the evidence, as the pipeline and verify_replay_kit do.
    Raises ValidationError: field_unknown (fields has a name outside FIELDS), source_invalid, contract_mismatch
    (also for an audit of another contract), and the other codes of validate_manifest and validate_contract. No
    side effects.
    """
    if not fields.keys() <= set(FIELDS):
        raise ValidationError(
            "fields has a name that is not a manifest text field",
            code="field_unknown",
            next_action=f"Use only: {', '.join(FIELDS)}.",
        )
    validate_contract(contract)
    contract_sha256 = contract_content_sha256(contract)
    audit_sha256 = None if audit is None else _audit_content_sha256(audit, contract_sha256)
    restrictions = [] if audit is None else audit["restrictions"]
    if restrictions and (files or any(v is not None for v in fields.values())):
        raise _refused("restricted_source", "a private edition cannot include formatter output or files")
    manifest = {
        "restricted": bool(restrictions),
        "restrictions": restrictions,
        "reviews": dict(reviews)
        if reviews is not None
        else {"counts": {}, "history": [], "digest": digest_of([])},
        **dict.fromkeys(FIELDS),
        **fields,
        "schema": "bettong.manifest/6",
        "headline": None if audit is None or status == "draft" else audit["headline"],
        "investigation": contract.get("investigation"),
        "status": status,
        "contract_content_sha256": contract_sha256,
        "audit_content_sha256": audit_sha256,
        "sources": sorted(
            ({**source, "url": public_url(source.get("url", ""))} for source in sources), key=digest_of
        ),
        "files": dict(files),
        "attestation": attestation,
        "supersedes": supersedes,
    }
    if audit is not None and status != "draft":
        manifest["result"] = _with_second(fields.get("result"), audit)
    manifest["claim_digest"] = claim_digest_for(manifest)
    validate_manifest(manifest, contract=contract)
    return manifest


def lab_result(result: str | None, audit: Mapping[str, Any]) -> str | None:
    """Return result without the sentences about the second methods that build_manifest adds: the lab's own text."""
    return (result or "").removeprefix(_headline_text(audit) + " ").removesuffix(_added(audit)).removesuffix(
        " "
    ) or None


def _with_second(text: str | None, audit: Mapping[str, Any]) -> str:
    prefix = _headline_text(audit)
    return f"{prefix} {text} {_added(audit)}" if text else f"{prefix} {_added(audit)}"


def _headline_text(audit: Mapping[str, Any]) -> str:
    prefix = ""
    if correction := audit["headline"]["history"].get("corrections"):

        def counts(headline: Mapping[str, Any]) -> str:
            return ", ".join(
                f"{name} {item['units']} units, {item['fits']} fits, {item['contradicts']} contradiction"
                f"{'' if item['contradicts'] == 1 else 's'}, {item['undecided']} undecided, {item['unavailable']} unavailable"
                for name, item in sorted(headline["claims"].items())
            )

        versions = [
            f"Version {old['version']} · "
            + ("unfinished" if old["headline"] == "unfinished" else counts(old["headline"]))
            for old in correction["versions"]
        ]
        versions.append("Current version · " + counts(audit["headline"]))
        prefix = "Rule corrected after results. " + ". ".join(versions) + ". "
    if audit["restricted"]:
        prefix = (
            "Private edition. Individual verdicts can reveal values. Lab text, evidence rows and figures are withheld. "
            + prefix
        )
    return (
        prefix
        + "Bettong headline: "
        + json.dumps(audit["headline"], sort_keys=True, separators=(",", ":"))
        + ". Bettong knows only the runs in this ledger."
    )


def _added(audit: Mapping[str, Any]) -> str:
    """Return the sentences that build_manifest ends a result with."""
    example = audit["example"]
    if "cases" not in example:
        return _second_sentence(audit)
    refused = len(example.get("refused", ()))
    count = example["cases"]
    worked = (
        f"The worked example covers {count} {'case' if count == 1 else 'cases'}. "
        f"The ledger records {refused} refused {'freeze' if refused == 1 else 'freezes'}."
    )
    return f"{worked} {_second_sentence(audit)}"


def _second_sentence(audit: Mapping[str, Any]) -> str:
    found = audit["second_reader"]
    if "none_because" in found:
        return f"No second reader: {found['none_because']}"
    rows, pairs = sum(found["rows"].values()), sum(found["pairs"].values())
    agreed, alone = f"{rows} rows and {pairs} pairs", 0
    if said := found["verdicts"].values():  # of "lab" claims
        verdicts = sum(counts["agreed"] for counts in said)
        alone = sum(counts["first_decides"] + counts["second_decides"] for counts in said)
        agreed = f"{rows} rows, {pairs} pairs and {verdicts} verdicts"
    sentence = f"A second reader read the raw files again and agreed on {agreed}."
    if alone:
        sentence += f" Verdicts decided by one reader only: {alone}."
    if said and len(found["pairs"]) > len(said):  # "linear" claims beside them
        sentence += " Verdicts are compared for lab claims only."
    return sentence


def claim_digest_for(manifest: Mapping[str, Any]) -> str:
    """Return the digest of everything in manifest except status, attestation and claim_digest.

    It therefore stays the same from candidate to promoted. Raises ValidationError (not_canonical).
    """
    return digest_of({key: value for key, value in manifest.items() if key not in _NOT_CLAIMED})


def _audit_content_sha256(audit: Mapping[str, Any], contract_sha256: str) -> str:
    """Return the digest of an audit's claim. Raises ValidationError (schema_invalid, contract_mismatch)."""
    validate_instance("audit-report", audit)
    if audit["contract_content_sha256"] != contract_sha256:
        raise _refused("contract_mismatch", "the audit was made under another contract")
    return digest_of({name: value for name, value in audit.items() if name not in _NOT_AUDIT_CLAIM})


def validate_manifest(
    manifest: Mapping[str, Any],
    *,
    contract: Mapping[str, Any] | None = None,
    evidence: Iterable[Sequence[Mapping[str, Any]]] | None = None,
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
    audit (an audit report): its schema, that it was made under the manifest's contract, that
    audit_content_sha256 is about it, and that result ends with its sentence about the second reader.
    evidence (packs of sealed records, as in evidence_rows; needs contract and audit): they pass checked_packs
    under that contract and are exactly the packs that audit.packs lists, and evidence.csv equals a rebuild.
    formatter (needs evidence): every one of FIELDS and the figure equal what the formatter gives now.
    Nothing is derived for a draft, which carries no claims. An attestation is not checked here.

    Raises ValidationError: schema_invalid, draft_has_claims, file_name_invalid, source_invalid,
    claim_digest_mismatch, review_mismatch, restricted_source, contract_mismatch, status_not_allowed, file_mismatch, audit_mismatch,
    csv_mismatch, derivation_mismatch, figure_mismatch, and the codes of validate_contract and checked_packs
    (evidence_mismatch among them). Raises PreconditionError (validation_input_missing) for formatter without evidence or
    evidence without contract and audit, and the errors of derive_publication. Exceptions from read_file pass through. No lasting side effects.
    """
    if (formatter is not None and evidence is None) or (
        evidence is not None and (contract is None or audit is None)
    ):
        raise PreconditionError(
            "a formatter needs evidence, and evidence needs a contract and an audit, before anything can be "
            "derived again",
            code="validation_input_missing",
            next_action="Pass contract, audit and evidence together with the formatter.",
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
    reviews = manifest["reviews"]
    if not manifest["restricted"] and (
        reviews["digest"] != digest_of(reviews["history"])
        or Counter(reviews["counts"]) != Counter(item["finding"] for item in reviews["history"])
    ):
        raise _refused("review_mismatch", "the published review history and its totals differ")
    if manifest["restricted"] != bool(manifest["restrictions"]):
        raise _refused("restricted_source", "the restriction list does not match the private status")
    if manifest["restricted"] and (
        files
        or manifest["reviews"]["history"]
        or any(manifest[k] is not None for k in FIELDS if k != "result")
    ):
        raise _refused("restricted_source", "the private manifest contains an individual disclosure")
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
        if (
            manifest["restrictions"] != audit["restrictions"]
            or manifest["restricted"] != audit["restricted"]
            or (audit["restricted"] and manifest["result"] != _with_second(None, audit))
        ):
            raise _refused("restricted_source", "the manifest does not reflect the audit's restrictions")
        if manifest["headline"] != audit["headline"] or not (manifest["result"] or "").startswith(
            _headline_text(audit) + " "
        ):
            raise _refused("audit_mismatch", "headline does not match the audit")
        if not (manifest["result"] or "").endswith(_added(audit)):
            raise _refused("audit_mismatch", "result does not say what the audit says of the second methods")
    if evidence is None or contract is None or audit is None or audit["restricted"]:
        return
    rows = evidence_rows(evidence, contract=contract, listed=audit["packs"])
    fields, digests = derive_publication(
        rows, contract["publication"]["csv_columns"], formatter, write=_sha256_of
    )
    if files.get(_CSV) != digests[_CSV]:
        raise _refused("csv_mismatch", f"{_CSV} differs from a rebuild from the evidence rows")
    if formatter is None:
        return
    fields["result"] = _with_second(fields["result"], audit)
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


def _sha256_of(pieces: Iterable[bytes]) -> str:
    hasher = hashlib.sha256()
    for piece in pieces:
        hasher.update(piece)
    return hasher.hexdigest()


def _cell(value: str) -> str:
    # Quoted by hand: which cells csv.QUOTE_MINIMAL quotes has changed between Python releases.
    if _FORMULA.match(value) and not _NEGATIVE_NUMBER.fullmatch(value):
        value = "'" + value
    return '"' + value.replace('"', '""') + '"' if _NEEDS_QUOTES.search(value) else value


def _draw(
    formatter: FormatterAdapter, name: str, rows: Iterable[Mapping[str, str]], failed: list[BaseException]
) -> bytes:
    try:
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / name
            _lent("formatter's regenerate_figure", partial(formatter.regenerate_figure, path), rows, failed)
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
