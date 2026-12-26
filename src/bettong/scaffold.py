"""Scaffold a new investigation into a consumer repo: its file tree, from package templates.

Templates are read from templates/investigation/ with importlib.resources. Tokens are replaced with plain
str.replace. Nothing is overwritten: slug files must not exist, and shared files must be valid when they do.
"""

import json
import keyword
import os
import re
import secrets
import stat
import sys
from collections.abc import Sequence
from contextlib import suppress
from dataclasses import dataclass
from importlib.resources import files
from pathlib import Path

import bettong
from bettong.canonical import load_json, sha256_hex
from bettong.errors import BettongError, PreconditionError, ValidationError
from bettong.ledger import Actor, Ledger
from bettong.schemas import validate_instance
from bettong.wording import frame

# (template file, destination relative to the repo). Tokens are replaced in the destination too.
_TEMPLATES: tuple[tuple[str, str], ...] = (
    ("BETTONG_AGENT.md.tmpl", "BETTONG_AGENT.md"),
    ("contract.json.tmpl", "contracts/__SLUG__-contract-v1.json"),
    ("manual.txt.tmpl", "contracts/__SLUG__/manual.md"),  # an invented manual and its text copy
    ("manual.txt.tmpl", "contracts/__SLUG__/manual.txt"),
    ("second_reader.py.tmpl", "contracts/__SLUG__/second_reader.py"),
    ("data-sources.json.tmpl", "contracts/data-sources.json"),
    ("exceptions.json.tmpl", "config/exceptions.json"),
    ("REPORT.md.tmpl", "investigations/__SLUG__/REPORT.md"),
    ("replay.md.tmpl", "investigations/__SLUG__/replay.md"),
    ("init.py.tmpl", "src/__MODULE__/__init__.py"),
    ("reader.py.tmpl", "src/__MODULE__/reader.py"),
    ("cli.py.tmpl", "src/__MODULE__/cli.py"),
    ("test_synthetic.py.tmpl", "tests/test___MODULE___synthetic.py"),
    ("VERIFICATION.md.tmpl", "docs/__MODULE_UPPER___VERIFICATION.md"),
    ("publication-README.md.tmpl", "publication/README.md"),
    ("bettong.mk.tmpl", "bettong.mk"),
    ("gitignore-snippet.tmpl", ".gitignore.bettong-snippet"),
)
# Shared files may already exist and are then reused when valid. JSON is valid when its schema accepts it.
# Text must contain its marker, "bettong-scaffold: <file name>/1".
_SHARED_JSON: dict[str, str] = {
    "contracts/data-sources.json": "data-sources",
    "config/exceptions.json": "exceptions",
}
_SHARED_TEXT = frozenset(
    {"BETTONG_AGENT.md", "publication/README.md", "bettong.mk", ".gitignore.bettong-snippet"}
)
_AGENT_ID = "bettong-scaffold"


@dataclass(frozen=True)
class InitResult:
    """The outcome of init_investigation.

    Params: created are the absolute paths of the files this call wrote, ledger included; reused are the
    valid shared files it left untouched; data_env names the environment variable that holds the data root;
    next_action tells the agent what to do next.
    """

    created: tuple[Path, ...]
    reused: tuple[Path, ...]
    data_env: str
    next_action: str


def init_investigation(slug: str, into: Path, *, data_env: str | None = None) -> InitResult:
    """Write the investigation tree into the repo folder into, and record one scaffold event.

    Params: slug is the investigation name (lowercase letters, digits, hyphens). Its module name is the slug
    with hyphens replaced by underscores. into is an existing repo folder. data_env names the environment
    variable that holds the data root; the default is <MODULE>_DATA_DIR.

    Returns InitResult. Raises ValidationError: slug_invalid (bad pattern, Python keyword, stdlib module name,
    "bettong" or "tests"), data_env_invalid. Raises PreconditionError: target_missing (into is not a folder),
    path_unsafe (a folder on the way is a symbolic link or a file), scaffold_collision (a slug file exists;
    every one is listed), shared_file_invalid (an existing shared file is not valid), write_failed. All checks
    run before the first write. On a failure part-way, only the files and folders this call created are removed.

    Side effects: creates folders and files under into with O_EXCL, and appends the scaffold event to the
    investigation's ledger. It never overwrites a file and never follows a symbolic link.
    """
    module = _module_name(slug)
    env = _data_env(module, data_env)
    root = into.absolute()
    if not root.is_dir():
        raise PreconditionError(
            f"the repo folder does not exist: {root}",
            code="target_missing",
            next_action="Create the repo folder, or correct the path given to --into.",
        )
    tokens = {
        "__SLUG__": slug,
        "__MODULE__": module,
        "__MODULE_UPPER__": module.upper(),
        "__DATA_ENV__": env,
    }
    second = _fill(_template("second_reader.py.tmpl"), tokens)
    tokens["__SECOND_SHA256__"] = sha256_hex(second.encode())  # the contract pins the file written beside it
    tokens["__MANUAL_SHA256__"] = sha256_hex(_fill(_template("manual.txt.tmpl"), tokens).encode())
    rendered = {_fill(dest, tokens): _fill(_template(name), tokens) for name, dest in _TEMPLATES}
    contract = json.loads(rendered[f"contracts/{slug}-contract-v1.json"])
    # The worked example is another session's work: the scaffold writes only its unfilled form.
    rendered[f"contracts/{slug}/example/frame.json"] = json.dumps(frame(contract), indent=2) + "\n"
    shared = {*_SHARED_TEXT, *_SHARED_JSON}
    ledger_rel = f"investigations/{slug}/ledger.jsonl"
    rels = [*rendered, ledger_rel]
    folders = _missing_folders(root, rels)
    _refuse_collisions(root, [rel for rel in rels if rel not in shared])
    reused = _valid_shared_files(root, [rel for rel in rendered if rel in shared])
    writes = {rel: text for rel, text in rendered.items() if rel not in reused}
    writes[ledger_rel] = ""
    event = {
        "investigation": slug,
        "phase": "scaffold",
        "actor": Actor("scaffolder", _AGENT_ID, secrets.token_hex(16)).to_dict(),
        "action": "scaffold",
        "status": "ok",
    }
    created: list[Path] = []
    try:
        for folder in folders:
            os.mkdir(folder)
            created.append(folder)
        for rel, text in writes.items():
            path = root / rel
            with open(path, "x", encoding="utf-8") as handle:  # "x" is O_EXCL: never overwrites
                created.append(path)
                handle.write(text)
        Ledger(root / ledger_rel).append(event)
    except BaseException as error:
        _remove(created)
        if isinstance(error, OSError):
            raise PreconditionError(
                f"cannot write the scaffold: {error.strerror}",
                code="write_failed",
                next_action="Check that the repo folder is writable and has free space, then run init again.",
            ) from error
        raise
    return InitResult(
        created=tuple(root / rel for rel in writes),
        reused=tuple(root / rel for rel in reused),
        data_env=env,
        next_action=(
            f"Add bettong[solver]=={bettong.__version__} to the repo's dependencies, include bettong.mk from the "
            f"Makefile and merge .gitignore.bettong-snippet into .gitignore. Then implement Reader in "
            f"src/{module}/reader.py, contracts/{slug}/second_reader.py (its hash then goes into the contract) and "
            "the rules of the claim in the contract, with your documents in place of the invented manual. Before "
            "freeze, another session records a worked example. BETTONG_AGENT.md describes all of it."
        ),
    )


def _module_name(slug: str) -> str:
    """Return the Python module name for slug. Raises ValidationError (slug_invalid)."""
    if not re.fullmatch(r"[a-z][a-z0-9-]{1,63}", slug):
        raise ValidationError(
            f"slug {slug!r} must be 2 to 64 characters: a lowercase letter, then letters, digits or hyphens",
            code="slug_invalid",
            next_action="Choose a slug such as 'widget-audit'.",
        )
    module = slug.replace("-", "_")
    if keyword.iskeyword(module) or module in sys.stdlib_module_names or module in {"bettong", "tests"}:
        raise ValidationError(
            f"slug {slug!r} gives the module name {module!r}, which Python or Bettong already uses",
            code="slug_invalid",
            next_action="Choose another slug.",
        )
    return module


def _data_env(module: str, data_env: str | None) -> str:
    """Return the data-root variable name. Raises ValidationError (data_env_invalid)."""
    env = data_env if data_env is not None else f"{module.upper()}_DATA_DIR"
    if not re.fullmatch(r"[A-Z][A-Z0-9_]*", env) or env == "DATA_DIR":  # bettong.mk has its own DATA_DIR
        raise ValidationError(
            f"data env name {env!r} must match [A-Z][A-Z0-9_]*, and not be DATA_DIR",
            code="data_env_invalid",
            next_action="Use an upper-case environment variable name such as WIDGET_AUDIT_DATA_DIR.",
        )
    return env


def _template(name: str) -> str:
    """Return the text of the package template called name. Raises OSError if the package is damaged."""
    return files("bettong").joinpath("templates", "investigation", name).read_text(encoding="utf-8")


def _fill(text: str, tokens: dict[str, str]) -> str:
    """Replace each token in text with its value, in plain text."""
    for token, value in tokens.items():
        text = text.replace(token, value)
    return text


def _missing_folders(root: Path, rels: Sequence[str]) -> list[Path]:
    """Return the folders that rels need and that do not exist yet, parents first.

    Raises PreconditionError (path_unsafe) when a folder on the way is a symbolic link or a file. No side
    effects.
    """
    folders = {parent for rel in rels for parent in Path(rel).parents if parent != Path(".")}
    missing: list[Path] = []
    for folder in sorted(folders, key=lambda item: len(item.parts)):
        path = root / folder
        if not os.path.lexists(path):
            missing.append(path)
        elif not stat.S_ISDIR(os.lstat(path).st_mode):
            raise PreconditionError(
                f"{path} is a symbolic link or a file, not a folder",
                code="path_unsafe",
                next_action="Move it aside by hand. The scaffold writes only into real folders.",
            )
    return missing


def _refuse_collisions(root: Path, rels: Sequence[str]) -> None:
    """Raise PreconditionError (scaffold_collision), listing every rel that already exists."""
    taken = [rel for rel in rels if os.path.lexists(root / rel)]
    if taken:
        raise PreconditionError(
            f"these files already exist: {', '.join(taken)}",
            code="scaffold_collision",
            next_action="Choose another slug, or move these files aside if they are not yours.",
        )


def _valid_shared_files(root: Path, rels: Sequence[str]) -> list[str]:
    """Return the rels that exist and are valid shared files, which are then reused.

    Raises PreconditionError (shared_file_invalid), listing the existing shared files that are not valid.
    """
    existing = [rel for rel in rels if os.path.lexists(root / rel)]
    invalid = [rel for rel in existing if not _is_valid_shared(root / rel, rel)]
    if invalid:
        raise PreconditionError(
            f"existing shared files are not valid scaffold files: {', '.join(invalid)}",
            code="shared_file_invalid",
            next_action="Fix or move these files to match the scaffold: JSON must match its bettong schema, "
            "and text needs its marker line. Then run init again.",
        )
    return existing


def _is_valid_shared(path: Path, rel: str) -> bool:
    """Return True when path is a regular file that the scaffold accepts for rel. Never raises."""
    if not stat.S_ISREG(os.lstat(path).st_mode):
        return False
    try:
        if rel in _SHARED_JSON:
            validate_instance(_SHARED_JSON[rel], load_json(path))
            return True
        return f"bettong-scaffold: {path.name}/1" in path.read_text(encoding="utf-8")
    except (BettongError, OSError, ValueError):
        return False


def _remove(created: Sequence[Path]) -> None:
    """Remove what one failed call created, newest first. Anything that cannot be removed is left in place."""
    for path in reversed(created):
        with suppress(OSError):
            if path.is_dir():
                path.rmdir()
            else:
                path.unlink()
