"""Investigation contracts and data-source registries: loading, validation and content hashing."""

from collections.abc import Iterator, Mapping, Sequence
from pathlib import Path
from typing import Any

from bettong.canonical import digest_of, load_json
from bettong.documents import check_sources, rules_of
from bettong.errors import ValidationError
from bettong.exact import parse_rational
from bettong.schemas import raise_problems, validate_instance
from bettong.second import _path_problem, listed_sha256

MAX_GOLDEN_PAIRS = 10_000  # the golden rows are held in memory


def validate_contract(contract: Mapping[str, Any]) -> None:
    """Check a contract against its schema and its cross-field rules, and check its content hash when stamped.

    Checks: tables and claims as compile_rules does, which owns their shapes; documents, citations and dates as
    documents.check_sources does; example is a plain relative path, or none_because of an exploratory contract; no
    file is read; unique ids in populations; claims
    cite known populations; 0 <= min_coverage <= 1; regression.expected keys are
    claim ids, and every claim id unless the mode is exploratory; publication.csv_columns has unit_ref,
    claim_id when there are several claims, and no "reported." column but reported.<table>.<field> of a reported
    field that a claim uses; independent.required with engine "none" is
    invalid; engine lean needs a command, and a command needs command_sha256. second_reader names a program, its
    files as second.listed_sha256 takes them, and its command is one of them, or an interpreter and one of them as the
    second word, with no absolute path or ".." after that file (what the interpreter is, is not judged); only an
    exploratory contract may say why there is none instead (none_because).
    regression.expected lists at most MAX_GOLDEN_PAIRS pairs.
    A present content_sha256 must equal contract_content_sha256. Frozen and prospective contracts must carry one.
    The content hash is always computed, so a valid contract always has one.

    Raises ValidationError: schema_invalid (from either schema), rules_invalid (from compile_rules, also for a
    repeated claim id), citation_not_found (a reading without a quote), contract_invalid (other cross-field
    problems, bounded to 20), golden_too_large, not_canonical (the content cannot be hashed), contract_drift (hash mismatch) and contract_unsealed (frozen or prospective without a hash).
    No side effects.
    """
    validate_instance("contract", contract)
    rules = rules_of(contract["tables"], contract["claims"])
    check_sources(rules, contract)
    problems = _duplicate_ids("populations", contract["populations"])
    population_ids = {item["id"] for item in contract["populations"]}
    claim_ids = {item["id"] for item in contract["claims"]}
    for index, claim in enumerate(contract["claims"]):
        if claim["population_id"] not in population_ids:
            problems.append(f"$.claims[{index}].population_id: unknown population")
    if not 0 <= parse_rational(contract["promotion"]["min_coverage"]) <= 1:
        problems.append("$.promotion.min_coverage: must be between 0 and 1")
    for claim_id in contract["regression"]["expected"]:
        if claim_id not in claim_ids:
            problems.append(f"$.regression.expected: unknown claim {claim_id!r}")
    if contract["mode"] != "exploratory":
        for claim_id in claim_ids - contract["regression"]["expected"].keys():
            problems.append(f"$.regression.expected: no outcome for claim {claim_id!r}")
    columns = contract["publication"]["csv_columns"]
    if "unit_ref" not in columns:
        problems.append("$.publication.csv_columns: needs unit_ref")
    if len(contract["claims"]) > 1 and "claim_id" not in columns:
        problems.append("$.publication.csv_columns: needs claim_id when there are several claims")
    stated = {f"reported.{name}" for name in rules.reported_fields()}
    problems.extend(
        f"$.publication.csv_columns[{index}]: not a reported field that a claim uses"
        for index, column in enumerate(columns)
        if column.startswith("reported.") and column not in stated
    )
    independent = contract["solver"]["independent"]
    if independent["required"] and independent["engine"] == "none":
        problems.append("$.solver.independent: required but engine is none")
    if independent["engine"] == "lean" and not independent["command"]:
        problems.append("$.solver.independent.command: engine lean needs a command")
    if independent["command"] and "command_sha256" not in independent:
        problems.append("$.solver.independent.command_sha256: a command needs the SHA-256 of its program")
    if "none_because" in contract["second_reader"]:
        if contract["mode"] != "exploratory":
            problems.append("$.second_reader: a contract that can be promoted needs a second reader")
    else:
        listed_sha256(contract["second_reader"]["files"])
        problems.extend(_command_problems(contract["second_reader"]))
    example = contract["example"]
    if "none_because" in example:
        if contract["mode"] != "exploratory":
            problems.append("$.example: a contract that can be promoted needs a worked example")
    elif problem := _path_problem(example["file"], set()):
        problems.append(f"$.example.file: {problem}")
    raise_problems(
        "contract",
        problems,
        code="contract_invalid",
        next_action="Correct the listed fields so that ids and references are consistent.",
    )
    if sum(map(len, contract["regression"]["expected"].values())) > MAX_GOLDEN_PAIRS:
        raise ValidationError(
            f"regression.expected lists more than {MAX_GOLDEN_PAIRS} pairs",
            code="golden_too_large",
            next_action="Keep a small golden file.",
        )
    content_hash, stamped = contract_content_sha256(contract), contract.get("content_sha256")
    if stamped is not None and stamped != content_hash:
        raise ValidationError(
            "content_sha256 does not match the contract content",
            code="contract_drift",
            next_action="Restore the frozen contract text, or create a new contract version.",
        )
    if contract["mode"] in ("frozen", "prospective") and stamped is None:
        raise ValidationError(
            f"{contract['mode']} contract has no content_sha256",
            code="contract_unsealed",
            next_action="Freeze the contract so that it is stamped with its content hash.",
        )


def load_contract(path: Path) -> dict[str, Any]:
    """Read a contract file, validate it with validate_contract and return it.

    Raises PreconditionError (file_missing, file_unreadable), ValidationError (invalid_json) and the codes of
    validate_contract. No side effects.
    """
    contract = load_json(path)
    validate_contract(contract)
    return contract


def contract_content_sha256(contract: Mapping[str, Any]) -> str:
    """Return the SHA-256 of the canonical JSON of contract without its top-level content_sha256.

    Raises ValidationError (not_canonical) when the contract cannot be encoded canonically.
    """
    return digest_of({key: value for key, value in contract.items() if key != "content_sha256"})


def rules_digest(contract: Mapping[str, Any]) -> str:
    """Return the SHA-256 of the canonical JSON of a contract's "tables", "claims" and "documents": the rule that a
    worked example states again.

    Raises ValidationError (not_canonical). No side effects.
    """
    return digest_of({key: contract[key] for key in ("tables", "claims", "documents")})


def _command_problems(program: Mapping[str, Any]) -> Iterator[str]:
    """Yield what is wrong with the form of the command: a listed file is run, or an interpreter runs one with
    nothing between them, and no argument after it leads out of the listed files.
    """
    command, listed = program["command"], {entry["path"] for entry in program["files"]}
    file = 0 if command[0] in listed else 1
    if file == len(command) or command[file] not in listed:
        yield (
            "$.second_reader.command: the first word, or the second after an interpreter, must be a path of "
            "files, as it is given there"
        )
    for at, word in enumerate(command[file + 1 :], file + 1):
        if word.startswith("/") or "=/" in word or ".." in word:
            yield f"$.second_reader.command[{at}]: an absolute path or .., so the file may not be a listed one"


def validate_registry(registry: Mapping[str, Any]) -> None:
    """Check a data-sources registry against its schema and require unique source ids.

    Raises ValidationError: schema_invalid, or registry_invalid for duplicate ids. No side effects.
    """
    validate_instance("data-sources", registry)
    raise_problems(
        "data-sources registry",
        _duplicate_ids("sources", registry["sources"]),
        code="registry_invalid",
        next_action="Give every source a unique id.",
    )


def load_registry(path: Path) -> dict[str, Any]:
    """Read a data-sources registry file, validate it with validate_registry and return it.

    Raises PreconditionError (file_missing, file_unreadable), ValidationError (invalid_json, schema_invalid,
    registry_invalid). No side effects.
    """
    registry = load_json(path)
    validate_registry(registry)
    return registry


def _duplicate_ids(section: str, items: Sequence[Mapping[str, Any]]) -> list[str]:
    seen: set[str] = set()
    problems: list[str] = []
    for index, item in enumerate(items):
        if item["id"] in seen:
            problems.append(f"$.{section}[{index}].id: duplicate id {item['id']!r}")
        seen.add(item["id"])
    return problems
