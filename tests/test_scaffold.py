"""Scaffold: the generated tree, refusals, reuse, rollback and bettong.mk.

Covers what init_investigation writes, what it refuses or undoes, how the generated Makefile include behaves
under make, how the generated synthetic test behaves under pytest, and that BETTONG_AGENT.md names only
what the source has. Expected file lists are written out by hand.
Each test writes only into its own temp folder, and the shared module folder is only read.
"""

import contextlib
import errno
import importlib.util
import io
import json
import os
import re
import shutil
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from types import ModuleType
from typing import Any, NamedTuple

import pytest
from instances import data_sources

import bettong
from bettong import scaffold
from bettong.canonical import load_json, sha256_hex
from bettong.cli import COMMANDS, lab_main, main
from bettong.contracts import load_contract, validate_registry
from bettong.errors import (
    BettongError,
    BlockedError,
    PolicyDeniedError,
    PreconditionError,
    ValidationError,
)
from bettong.ledger import Actor, Ledger
from bettong.pipeline import PHASES, Adapters, freeze_contract
from bettong.scaffold import InitResult, init_investigation
from bettong.schemas import validate_instance
from bettong.wording import frame

ROOT = Path(__file__).resolve().parents[1]
PLAIN = "widgets"
HYPHEN = "widget-audit"
SHARED = (
    "BETTONG_AGENT.md",
    "contracts/data-sources.json",
    "config/exceptions.json",
    "publication/README.md",
    "bettong.mk",
    ".gitignore.bettong-snippet",
)
TOKEN = re.compile(r"__[A-Z][A-Z0-9_]*__")
MAKE = shutil.which("make")
needs_make = pytest.mark.skipif(MAKE is None, reason="make is not installed")
MAKEFILE = "include bettong.mk\n\nother:\n\t@echo other-target\n"
MAKE_ENV = {"PATH": os.environ.get("PATH", "/usr/bin:/bin")}
Setup = Callable[[Path], None]


class Scaffolded(NamedTuple):
    slug: str
    repo: Path
    result: InitResult


class Stubs(NamedTuple):
    reader: Any
    path_before: list[str]
    path_after: list[str]
    modules_before: frozenset[str]
    modules_after: frozenset[str]


def module_of(slug: str) -> str:
    return slug.replace("-", "_")


def expected_files(slug: str) -> set[str]:
    """The expected tree for slug, ledger included."""
    module = module_of(slug)
    return {
        "BETTONG_AGENT.md",
        "bettong.mk",
        ".gitignore.bettong-snippet",
        "config/exceptions.json",
        "contracts/data-sources.json",
        "publication/README.md",
        f"contracts/{slug}-contract-v1.json",
        f"contracts/{slug}/second_reader.py",
        f"contracts/{slug}/manual.md",
        f"contracts/{slug}/manual.txt",
        f"contracts/{slug}/example/frame.json",
        f"investigations/{slug}/REPORT.md",
        f"investigations/{slug}/replay.md",
        f"investigations/{slug}/ledger.jsonl",
        f"src/{module}/__init__.py",
        f"src/{module}/reader.py",
        f"src/{module}/cli.py",
        f"tests/test_{module}_synthetic.py",
        f"docs/{module.upper()}_VERIFICATION.md",
    }


def slug_files(slug: str) -> set[str]:
    return expected_files(slug) - set(SHARED)


def relative(paths: tuple[Path, ...], repo: Path) -> set[str]:
    return {path.relative_to(repo).as_posix() for path in paths}


def write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def link(path: Path, target: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    os.symlink(target, path)


def snapshot(root: Path) -> dict[str, tuple[str, object]]:
    """Map each path under root to its kind and content. Symbolic links are recorded as links, never followed."""
    found: dict[str, tuple[str, object]] = {}
    for current, dirs, files in os.walk(root):
        for name in [*dirs, *files]:
            path = Path(current, name)
            key = path.relative_to(root).as_posix()
            if path.is_symlink():
                found[key] = ("link", os.readlink(path))
            elif path.is_dir():
                found[key] = ("dir", None)
            else:
                found[key] = ("file", path.read_bytes())
    return found


def failing_call(real: Callable[..., Any], nth: int) -> Callable[..., Any]:
    """Return real, except that its nth call raises ENOSPC, as a full disk would."""
    count = 0

    def wrapper(*args: Any, **kwargs: Any) -> Any:
        nonlocal count
        count += 1
        if count == nth:
            raise OSError(errno.ENOSPC, "No space left on device")
        return real(*args, **kwargs)

    return wrapper


@pytest.fixture(scope="module", params=[PLAIN, HYPHEN])
def scaffolded(request: pytest.FixtureRequest, tmp_path_factory: pytest.TempPathFactory) -> Scaffolded:
    """One fresh scaffold per slug, shared by the tests that only read it."""
    repo = tmp_path_factory.mktemp("scaffold", numbered=True) / "repo"
    repo.mkdir()
    return Scaffolded(request.param, repo, init_investigation(request.param, repo))


def _load(path: Path, name: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def stubs(scaffolded: Scaffolded, tmp_path_factory: pytest.TempPathFactory) -> Stubs:
    # The generated reader imports this, so import it first: loading must then add no modules.
    importlib.import_module("bettong.errors")
    probe = tmp_path_factory.mktemp("probe", numbered=True)
    # Loading writes __pycache__, so load from a copy and keep the shared tree clean.
    shutil.copytree(scaffolded.repo / "src", probe / "src")
    folder = probe / "src" / module_of(scaffolded.slug)
    path_before, modules_before = list(sys.path), frozenset(sys.modules)
    reader = _load(folder / "reader.py", "probe_reader")
    return Stubs(
        reader.Reader,
        path_before,
        list(sys.path),
        modules_before,
        frozenset(sys.modules),
    )


# 1. The generated tree, the result, and the text of every file.


def test_tree_is_exactly_the_spec_tree(scaffolded: Scaffolded) -> None:
    tree = snapshot(scaffolded.repo)
    files = {key for key, (kind, _) in tree.items() if kind == "file"}
    dirs = {key for key, (kind, _) in tree.items() if kind == "dir"}
    expected = expected_files(scaffolded.slug)
    expected_dirs = {parent.as_posix() for name in expected for parent in Path(name).parents} - {"."}
    assert files == expected
    assert dirs == expected_dirs


def test_result_lists_the_files_it_wrote(scaffolded: Scaffolded) -> None:
    module = module_of(scaffolded.slug)
    assert relative(scaffolded.result.created, scaffolded.repo) == expected_files(scaffolded.slug)
    assert scaffolded.result.reused == ()
    assert scaffolded.result.data_env == f"{module.upper()}_DATA_DIR"
    assert f"bettong[solver]=={bettong.__version__}" in scaffolded.result.next_action


@pytest.mark.parametrize("slug", ["ab", "a" + "b" * 63])
def test_slug_length_boundaries_are_accepted(tmp_path: Path, slug: str) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    result = init_investigation(slug, repo)
    assert relative(result.created, repo) == expected_files(slug)


def test_no_unfilled_token_or_parent_reference(scaffolded: Scaffolded) -> None:
    failures = []
    for name in sorted(expected_files(scaffolded.slug)):
        text = (scaffolded.repo / name).read_text(encoding="utf-8")
        if TOKEN.search(text) or TOKEN.search(name) or "../" in text:
            failures.append(name)
    assert failures == []


# 2. The contract, registry, exceptions and ledger.


def test_contract_is_exploratory_with_zero_budgets_and_no_hosts(scaffolded: Scaffolded) -> None:
    contract = load_contract(scaffolded.repo / f"contracts/{scaffolded.slug}-contract-v1.json")
    assert contract["investigation"] == scaffolded.slug
    assert contract["mode"] == "exploratory"
    assert contract["budgets"] == {
        "max_total_bytes": 0,
        "max_objects": 0,
        "max_runtime_seconds": 0,
        "max_solver_calls": 0,
    }
    assert contract["policy"]["allowed_hosts"] == []
    assert contract["policy"]["publish"] is True
    assert contract["solver"]["independent"]["required"] is False
    (program,) = contract["second_reader"]["files"]
    path = scaffolded.repo / "contracts" / program["path"]
    assert program["sha256"] == sha256_hex(path.read_bytes())
    # The all-zero placeholder digest blocks regression until a real digest is set.
    assert contract["regression"]["golden_sha256"] == "0" * 64


def test_freeze_refuses_until_another_session_has_worked_the_example(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    init_investigation(PLAIN, repo)
    path = repo / f"contracts/{PLAIN}-contract-v1.json"
    contract = load_json(path)
    assert "none_because" in contract["example"]
    example = repo / "contracts" / PLAIN / "example" / "example.json"
    unfilled = load_json(example.with_name("frame.json"))
    assert unfilled == frame(contract)
    assert not example.exists()
    ledger = Ledger(repo / f"investigations/{PLAIN}/ledger.jsonl")
    operator = Actor("operator", "operator-1", "session-1")
    with pytest.raises(ValidationError) as caught:
        freeze_contract(path, ledger=ledger, actor=operator)
    assert caught.value.code == "contract_invalid"  # no golden verdict is expected yet
    contract["regression"]["expected"] = {"main": {"golden-1": "SAT"}}
    path.write_text(json.dumps(contract), encoding="utf-8")
    with pytest.raises(ValidationError) as caught:
        freeze_contract(path, ledger=ledger, actor=operator)
    assert caught.value.code == "contract_invalid"  # none_because is exploratory only
    contract["example"] = {"file": f"{PLAIN}/example/example.json", "sha256": "0" * 64}
    path.write_text(json.dumps(contract), encoding="utf-8")
    # The documents and the quotes are checked first, so this also shows that the manual holds its quote.
    with pytest.raises(ValidationError) as caught:
        freeze_contract(path, ledger=ledger, actor=operator)
    assert caught.value.code == "example_changed"


def test_registry_and_exceptions_are_valid_and_empty(scaffolded: Scaffolded) -> None:
    registry = load_json(scaffolded.repo / "contracts/data-sources.json")
    validate_registry(registry)
    assert registry["sources"] == []
    exceptions = load_json(scaffolded.repo / "config/exceptions.json")
    validate_instance("exceptions", exceptions)
    assert exceptions["exceptions"] == []


def test_ledger_verifies_and_holds_one_scaffolder_event(scaffolded: Scaffolded) -> None:
    ledger = Ledger(scaffolded.repo / f"investigations/{scaffolded.slug}/ledger.jsonl")
    ledger.verify()
    events = ledger.events()
    assert len(events) == 1
    event = events[0]
    assert (event["investigation"], event["phase"], event["action"], event["status"]) == (
        scaffolded.slug,
        "scaffold",
        "scaffold",
        "ok",
    )
    assert event["actor"]["role"] == "scaffolder"


# 3. The stubs fail closed, and loading them leaves the import state alone.


def test_loading_the_stubs_leaves_sys_path_and_sys_modules_alone(stubs: Stubs) -> None:
    assert stubs.path_after == stubs.path_before
    assert stubs.modules_after == stubs.modules_before


STUB_CALLS: dict[str, Callable[[Stubs], object]] = {
    "Reader.expected_units": lambda stub: stub.reader().expected_units({}),
    "Reader.decode": lambda stub: list(stub.reader().decode(Path("raw.csv"), {})),
}


@pytest.mark.parametrize("method", list(STUB_CALLS))
def test_stub_method_fails_closed(stubs: Stubs, method: str) -> None:
    with pytest.raises(BlockedError) as caught:
        STUB_CALLS[method](stubs)
    assert (caught.value.code, caught.value.exit_code) == ("domain_adapter_missing", 3)
    assert method in caught.value.next_action


# 4. Refusals write nothing. Each row is (setup, slug, data_env, error code, exit code).


def _nothing(repo: Path) -> None:
    """The target folder does not exist."""


def _empty(repo: Path) -> None:
    repo.mkdir()


def _as_file(repo: Path) -> None:
    repo.write_text("not a folder", encoding="utf-8")


def _plain_scaffold(repo: Path) -> None:
    repo.mkdir()
    init_investigation(PLAIN, repo)


def _file(rel: str, text: str) -> Setup:
    def setup(repo: Path) -> None:
        write(repo / rel, text)

    return setup


def _folder(rel: str) -> Setup:
    def setup(repo: Path) -> None:
        (repo / rel).mkdir(parents=True)

    return setup


def _link_to_folder(rel: str) -> Setup:
    def setup(repo: Path) -> None:
        target = repo.parent / "outside" / rel
        target.mkdir(parents=True)
        link(repo / rel, target)

    return setup


def _link_to_file(rel: str, text: str) -> Setup:
    def setup(repo: Path) -> None:
        target = repo.parent / "outside" / "target-file"
        write(target, text)
        link(repo / rel, target)

    return setup


def _link_to_nothing(rel: str) -> Setup:
    def setup(repo: Path) -> None:
        link(repo / rel, repo.parent / "outside" / "missing")

    return setup


REFUSALS = [
    pytest.param(_plain_scaffold, PLAIN, None, "scaffold_collision", 5, id="repeated-slug"),
    pytest.param(
        _link_to_nothing(f"investigations/{PLAIN}/REPORT.md"),
        PLAIN,
        None,
        "scaffold_collision",
        5,
        id="dangling-slug-link",
    ),
    pytest.param(
        _file("investigations/widgets/REPORT.md", "mine"),
        PLAIN,
        None,
        "scaffold_collision",
        5,
        id="one-slug-file",
    ),
    pytest.param(
        _file("contracts/data-sources.json", "{not json"),
        PLAIN,
        None,
        "shared_file_invalid",
        5,
        id="json-broken",
    ),
    pytest.param(
        _file("contracts/data-sources.json", '{"schema": "bettong.exceptions/1", "sources": []}'),
        PLAIN,
        None,
        "shared_file_invalid",
        5,
        id="json-wrong-schema",
    ),
    pytest.param(
        _file(
            "contracts/data-sources.json", '{"schema": "bettong.data-sources/1", "sources": [], "note": "x"}'
        ),
        PLAIN,
        None,
        "shared_file_invalid",
        5,
        id="json-extra-field",
    ),
    pytest.param(
        _file("config/exceptions.json", '{"schema": "bettong.exceptions/1"}'),
        PLAIN,
        None,
        "shared_file_invalid",
        5,
        id="exceptions-missing-list",
    ),
    pytest.param(
        _file("BETTONG_AGENT.md", "# my own notes\n"),
        PLAIN,
        None,
        "shared_file_invalid",
        5,
        id="text-no-marker",
    ),
    pytest.param(
        _file("publication/README.md", "<!-- bettong-scaffold: BETTONG_AGENT.md/1 -->\n"),
        PLAIN,
        None,
        "shared_file_invalid",
        5,
        id="text-other-files-marker",
    ),
    pytest.param(
        _file("bettong.mk", "# bettong-scaffold: bettong.mk/0\n"),
        PLAIN,
        None,
        "shared_file_invalid",
        5,
        id="text-old-marker",
    ),
    pytest.param(
        _file(".gitignore.bettong-snippet", "/data/\n"),
        PLAIN,
        None,
        "shared_file_invalid",
        5,
        id="snippet-no-marker",
    ),
    pytest.param(_folder("BETTONG_AGENT.md"), PLAIN, None, "shared_file_invalid", 5, id="shared-is-folder"),
    pytest.param(
        _link_to_file("contracts/data-sources.json", '{"schema": "bettong.data-sources/1", "sources": []}'),
        PLAIN,
        None,
        "shared_file_invalid",
        5,
        id="shared-json-symlink-valid-target",
    ),
    pytest.param(
        _link_to_nothing("contracts/data-sources.json"),
        PLAIN,
        None,
        "shared_file_invalid",
        5,
        id="shared-json-dangling",
    ),
    pytest.param(
        _link_to_file("BETTONG_AGENT.md", "<!-- bettong-scaffold: BETTONG_AGENT.md/1 -->\n"),
        PLAIN,
        None,
        "shared_file_invalid",
        5,
        id="shared-text-symlink",
    ),
    pytest.param(_link_to_folder("src"), PLAIN, None, "path_unsafe", 5, id="folder-symlink"),
    pytest.param(_link_to_nothing("tests"), PLAIN, None, "path_unsafe", 5, id="folder-symlink-dangling"),
    pytest.param(_file("docs", "not a folder"), PLAIN, None, "path_unsafe", 5, id="folder-is-file"),
    pytest.param(_nothing, PLAIN, None, "target_missing", 5, id="target-missing"),
    pytest.param(_as_file, PLAIN, None, "target_missing", 5, id="target-is-file"),
]
REFUSALS += [
    pytest.param(_empty, slug, None, "slug_invalid", 2, id=f"slug-{index}")
    for index, slug in enumerate(
        [
            "Widgets",
            "w",
            "1widgets",
            "widgets_x",
            "widgets\n",
            "widget audit",
            "class",
            "json",
            "bettong",
            "tests",
        ]
    )
]
REFUSALS += [pytest.param(_empty, "../escape", None, "slug_invalid", 2, id="slug-traversal")]
REFUSALS += [pytest.param(_empty, "w" * 65, None, "slug_invalid", 2, id="slug-too-long")]
REFUSALS += [
    pytest.param(_empty, PLAIN, env, "data_env_invalid", 2, id=f"data-env-{index}")
    for index, env in enumerate(["widgets_root", "1ROOT", "ROOT-DIR", "", "ROOT DIR", "ROOT\n"])
]


@pytest.mark.parametrize(("setup", "slug", "data_env", "code", "exit_code"), REFUSALS)
def test_refusal_writes_nothing(
    tmp_path: Path, setup: Setup, slug: str, data_env: str | None, code: str, exit_code: int
) -> None:
    repo = tmp_path / "repo"
    setup(repo)
    before = snapshot(tmp_path)
    with pytest.raises(BettongError) as caught:
        init_investigation(slug, repo, data_env=data_env)
    assert (caught.value.code, caught.value.exit_code) == (code, exit_code)
    assert snapshot(tmp_path) == before


def test_repeated_slug_lists_every_collision(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _plain_scaffold(repo)
    with pytest.raises(PreconditionError) as caught:
        init_investigation(PLAIN, repo)
    universe = slug_files(PLAIN) | set(SHARED)
    listed = {rel for rel in universe if rel in caught.value.message}
    assert listed == slug_files(PLAIN)


# 5. A second slug reuses the shared files, which do not depend on the order of the slugs.


def test_second_slug_reuses_shared_files_and_adds_only_its_own(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _plain_scaffold(repo)
    before = snapshot(repo)
    result = init_investigation(HYPHEN, repo)
    after = snapshot(repo)
    assert relative(result.reused, repo) == set(SHARED)
    assert relative(result.created, repo) == slug_files(HYPHEN)
    assert {key for key in before if before[key] != after.get(key)} == set()
    added = {key for key in after if key not in before and after[key][0] == "file"}
    assert added == slug_files(HYPHEN)


def test_shared_files_are_identical_whichever_slug_came_first(tmp_path: Path) -> None:
    first, second = tmp_path / "first", tmp_path / "second"
    first.mkdir()
    second.mkdir()
    init_investigation(PLAIN, first)
    init_investigation(HYPHEN, first)
    init_investigation(HYPHEN, second)
    init_investigation(PLAIN, second)
    for rel in SHARED:
        assert (first / rel).read_bytes() == (second / rel).read_bytes(), rel


def test_edited_valid_registry_is_kept_as_it_is(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _plain_scaffold(repo)
    registry = repo / "contracts/data-sources.json"
    registry.write_text(json.dumps(data_sources(), indent=2) + "\n", encoding="utf-8")
    edited = registry.read_bytes()
    validate_registry(load_json(registry))
    result = init_investigation(HYPHEN, repo)
    assert registry.read_bytes() == edited
    assert registry in result.reused
    assert registry not in result.created


# 6. A failure part-way removes what this call created and keeps what existed before.


@pytest.fixture
def repo_with_user_files(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    write(repo / "docs/notes.txt", "mine")
    write(repo / "BETTONG_AGENT.md", "<!-- bettong-scaffold: BETTONG_AGENT.md/1 -->\n")
    return repo


@pytest.mark.parametrize(
    "injection",
    [
        pytest.param(("mkdir", 1), id="mkdir-first"),
        pytest.param(("mkdir", 10), id="mkdir-last"),
        pytest.param(("open", 1), id="open-first"),
        pytest.param(("open", 18), id="open-ledger"),
    ],
)
def test_failed_write_part_way_leaves_nothing_new(
    tmp_path: Path, repo_with_user_files: Path, monkeypatch: pytest.MonkeyPatch, injection: tuple[str, int]
) -> None:
    kind, nth = injection
    if kind == "mkdir":
        monkeypatch.setattr(os, "mkdir", failing_call(os.mkdir, nth))
    else:
        monkeypatch.setattr(scaffold, "open", failing_call(open, nth), raising=False)
    before = snapshot(tmp_path)
    with pytest.raises(PreconditionError) as caught:
        init_investigation(PLAIN, repo_with_user_files)
    assert (caught.value.code, caught.value.exit_code) == ("write_failed", 5)
    assert snapshot(tmp_path) == before


@pytest.mark.parametrize(
    ("make_error", "expected"),
    [
        pytest.param(lambda: OSError(errno.EIO, "I/O error"), PreconditionError, id="os-error"),
        pytest.param(lambda: RuntimeError("boom"), RuntimeError, id="other-error"),
    ],
)
def test_failed_ledger_append_leaves_nothing_new(
    tmp_path: Path,
    repo_with_user_files: Path,
    monkeypatch: pytest.MonkeyPatch,
    make_error: Callable[[], BaseException],
    expected: type[BaseException],
) -> None:
    def failing_append(self: Ledger, event: Any) -> Any:
        raise make_error()

    monkeypatch.setattr(Ledger, "append", failing_append)
    before = snapshot(tmp_path)
    with pytest.raises(expected):
        init_investigation(PLAIN, repo_with_user_files)
    assert snapshot(tmp_path) == before


def test_file_appearing_after_the_check_is_never_overwritten(
    tmp_path: Path, repo_with_user_files: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Simulates another writer creating a slug file between the collision check and the write.
    write(repo_with_user_files / f"investigations/{PLAIN}/REPORT.md", "someone else's report")
    monkeypatch.setattr(scaffold, "_refuse_collisions", lambda root, rels: None)
    before = snapshot(tmp_path)
    with pytest.raises(PreconditionError) as caught:
        init_investigation(PLAIN, repo_with_user_files)
    assert caught.value.code == "write_failed"
    assert snapshot(tmp_path) == before


# 7. bettong.mk through make. Commands are only printed (-n) or stand-ins (RUN=echo); nothing real runs.


def _make(repo: Path, *args: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [MAKE or "make", "--no-print-directory", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        env=env or MAKE_ENV,
        check=False,
        timeout=60,
    )


def _make_repo(root: Path, *slugs: str, data_env: str | None = None) -> Path:
    repo = root / "repo"
    repo.mkdir(parents=True)
    for slug in slugs:
        init_investigation(slug, repo, data_env=data_env)
    write(repo / "Makefile", MAKEFILE)
    return repo


@needs_make
@pytest.mark.parametrize("slug", [PLAIN, HYPHEN])
def test_make_finds_the_only_investigation_without_slug(tmp_path: Path, slug: str) -> None:
    repo = _make_repo(tmp_path, slug)
    result = _make(repo, "-n", "verify-fast", "RUN=echo")
    assert result.returncode == 0, result.stderr
    assert f"pytest tests/test_{module_of(slug)}_synthetic.py" in result.stdout


@needs_make
@pytest.mark.parametrize(
    ("slugs", "unlink_ledger", "names"),
    [
        pytest.param((PLAIN,), True, ["investigations found: none"], id="none"),
        pytest.param((PLAIN, HYPHEN), False, [PLAIN, HYPHEN], id="several"),
    ],
)
def test_make_stops_without_slug_when_zero_or_several_investigations(
    tmp_path: Path, slugs: tuple[str, ...], unlink_ledger: bool, names: list[str]
) -> None:
    repo = _make_repo(tmp_path, *slugs)
    if unlink_ledger:
        (repo / f"investigations/{PLAIN}/ledger.jsonl").unlink()
    result = _make(repo, "-n", "verify-fast", "RUN=echo")
    assert result.returncode != 0
    assert "set SLUG=<slug>" in result.stderr
    for name in names:
        assert name in result.stderr
    assert "pytest" not in result.stdout


@needs_make
def test_make_slug_picks_one_of_several_investigations(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path, PLAIN, HYPHEN)
    result = _make(repo, "-n", "verify-fast", f"SLUG={HYPHEN}", "RUN=echo")
    assert result.returncode == 0, result.stderr
    assert f"pytest tests/test_{module_of(HYPHEN)}_synthetic.py" in result.stdout
    assert f"test_{module_of(PLAIN)}_synthetic" not in result.stdout


@needs_make
@pytest.mark.parametrize("env", [{}, {"WIDGET_AUDIT_DATA_DIR": ""}], ids=["unset", "empty"])
def test_make_verify_stops_when_data_dir_is_empty(tmp_path: Path, env: dict[str, str]) -> None:
    repo = _make_repo(tmp_path, HYPHEN)
    result = _make(repo, "verify", "RUN=echo", env={**MAKE_ENV, **env})
    assert result.returncode != 0
    assert "DATA_DIR is empty" in result.stderr
    assert "WIDGET_AUDIT_DATA_DIR" in result.stderr
    assert "--repo" not in result.stdout  # the check did not run


@needs_make
def test_make_takes_data_dir_from_the_named_variable(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path, PLAIN, data_env="WIDGET_ROOT")
    env = {**MAKE_ENV, "WIDGET_ROOT": "/abs/root", "WIDGETS_DATA_DIR": "/abs/wrong"}
    result = _make(repo, "-n", "verify", "RUN=echo", env=env)
    assert result.returncode == 0, result.stderr
    assert 'test -n "/abs/root"' in result.stdout
    assert '--data-dir "/abs/root"' in result.stdout
    assert "/abs/wrong" not in result.stdout


@needs_make
def test_an_exported_data_dir_is_ignored_and_the_named_variable_is_used(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path, HYPHEN, data_env="WIDGET_ROOT")
    env = {**MAKE_ENV, "DATA_DIR": "/abs/exported", "WIDGET_ROOT": "/abs/root"}
    result = _make(repo, "-n", "verify", "RUN=echo", env=env)
    assert result.returncode == 0, result.stderr
    assert '--data-dir "/abs/root"' in result.stdout
    assert "/abs/exported" not in result.stdout


@needs_make
def test_an_exported_data_dir_alone_is_not_a_data_root(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path, HYPHEN)
    result = _make(repo, "verify", "RUN=echo", env={**MAKE_ENV, "DATA_DIR": "/abs/exported"})
    assert result.returncode != 0
    assert "DATA_DIR is empty" in result.stderr
    assert "/abs/exported" not in result.stdout + result.stderr


@needs_make
def test_a_data_dir_on_the_command_line_wins_over_the_variable(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path, HYPHEN, data_env="WIDGET_ROOT")
    result = _make(
        repo, "-n", "verify", "RUN=echo", "DATA_DIR=/abs/cmd", env={**MAKE_ENV, "WIDGET_ROOT": "/abs/root"}
    )
    assert result.returncode == 0, result.stderr
    assert '--data-dir "/abs/cmd"' in result.stdout
    assert "/abs/root" not in result.stdout


@needs_make
def test_make_handles_a_folder_and_data_dir_with_spaces(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path / "my repo", HYPHEN)
    result = _make(repo, "-n", "verify", "RUN=echo", "DATA_DIR=/abs/my data")
    assert result.returncode == 0, result.stderr
    assert f"pytest tests/test_{module_of(HYPHEN)}_synthetic.py" in result.stdout
    assert '--data-dir "/abs/my data"' in result.stdout


@needs_make
def test_make_other_targets_are_unaffected(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path, PLAIN, HYPHEN)  # several investigations and no SLUG: bettong.mk would stop
    result = _make(repo, "other")
    assert result.returncode == 0, result.stderr
    assert "other-target" in result.stdout


# 8. The generated Python passes the repo's ruff settings.


@pytest.mark.parametrize("command", [["check"], ["format", "--check"]], ids=["lint", "format"])
def test_generated_python_passes_repo_ruff(scaffolded: Scaffolded, command: list[str]) -> None:
    python_files = sorted(name for name in expected_files(scaffolded.slug) if name.endswith(".py"))
    assert len(python_files) == 5
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "ruff",
            *command,
            "--no-cache",
            "--config",
            str(ROOT / "pyproject.toml"),
            *python_files,
        ],
        cwd=scaffolded.repo,
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr


# 9. The generated synthetic test, run by pytest in a subprocess: a toy checker passes it, and the stub fails it.

TOY_CHECKER = """\
\"\"\"Toy checker for the synthetic test: the published mean against the exact mean of the readings.\"\"\"

from bettong.testing import claim_result


class Checker:
    \"\"\"Implements CheckerAdapter.check for the synthetic cases.\"\"\"

    def check(self, claim_id, unit_ref, rows, contract):
        readings = [row["values"]["reading"]["value"] for row in rows["readings"]]
        values = [value for value in readings if value is not None]
        return claim_result(rows["published"][0]["values"]["mean"]["value"], values, unit_ref=unit_ref)
"""


def _run_generated_test(repo: Path) -> subprocess.CompletedProcess[str]:
    """Run the generated synthetic test file with pytest, from the scaffolded repo and its src folder only."""
    command = [
        sys.executable,
        "-m",
        "pytest",
        "-q",
        "-p",
        "no:cacheprovider",
        f"tests/test_{module_of(PLAIN)}_synthetic.py",
    ]
    environment = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "PYTHONPATH": os.pathsep.join([str(repo / "src"), str(ROOT / "src")]),
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    return subprocess.run(
        command, cwd=repo, capture_output=True, text=True, env=environment, check=False, timeout=120
    )


def test_the_generated_synthetic_test_passes_as_scaffolded_with_no_checker(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    init_investigation(PLAIN, repo)
    done = _run_generated_test(repo)
    assert done.returncode == 0, done.stdout + done.stderr
    assert "1 passed" in done.stdout


def test_the_generated_synthetic_test_follows_the_contracts_rule(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    init_investigation(PLAIN, repo)
    contract = repo / f"contracts/{PLAIN}-contract-v1.json"
    text = contract.read_text(encoding="utf-8")
    contract.write_text(
        text.replace('{"mean": "records.value"}', '{"sum": "records.value"}'), encoding="utf-8"
    )
    done = _run_generated_test(repo)
    assert done.returncode != 0
    assert "1 failed" in done.stdout
    assert "skipped" not in done.stdout


OWN_CASES = """\
from bettong.testing import SyntheticCase, exploratory_contract, observations, unit_rows


def _own(published, readings):
    rows = unit_rows(observations(published, readings))
    contract = exploratory_contract(question="another question")
    return SyntheticCase(contract, "mean", "widget-1", rows)


SYNTHETIC = {"feasible": _own("7/2", ("3", "4")), "infeasible": _own("1", ("2",)), "empty": _own(None, ())}
ADAPTERS = Adapters(reader=Reader(), checker=Checker())
"""


def test_the_generated_synthetic_test_runs_a_labs_own_cases(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    init_investigation(PLAIN, repo)
    write(repo / f"src/{module_of(PLAIN)}/checker.py", TOY_CHECKER)
    cli = repo / f"src/{module_of(PLAIN)}/cli.py"
    text = cli.read_text(encoding="utf-8")
    main = 'if __name__ == "__main__":'
    assert text.count(main) == 1
    own = f"from {module_of(PLAIN)}.checker import Checker\n{OWN_CASES}\n{main}"
    cli.write_text(text.replace(main, own), encoding="utf-8")
    done = _run_generated_test(repo)
    assert done.returncode == 0, done.stdout + done.stderr
    assert "1 passed" in done.stdout


# 10. BETTONG_AGENT.md names only what the source has: its verbs, flags, phase order, exit codes, error codes and
# make targets. The verbs and flags come from the lab CLI's own help, the phases from PHASES, and the exit codes from
# the error classes.

DOC_NAMES_NOT_CODES = {"my_audit"}  # an example module name in the doc, which is no code, field or verb


def _lab_help(*argv: str) -> str:
    out = io.StringIO()
    with contextlib.redirect_stdout(out), pytest.raises(SystemExit):
        lab_main(
            list(argv),
            slug=PLAIN,
            data_env="WIDGETS_DATA_DIR",
            repo=ROOT,
            adapters=Adapters(reader=None, checker=None),
            requests=[],
            synthetic={},
        )
    return out.getvalue()


def _top_help(*argv: str) -> str:
    out = io.StringIO()
    with contextlib.redirect_stdout(out), pytest.raises(SystemExit):
        main(list(argv))
    return out.getvalue()


def test_agent_doc_names_only_what_the_source_has(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    init_investigation(PLAIN, repo)
    doc = (repo / "BETTONG_AGENT.md").read_text(encoding="utf-8")
    spans = re.findall(r"`([^`\n]+)`", doc)

    verbs = set(re.findall(r"^    ([a-z-]+)\s{2,}", _lab_help("--help"), re.MULTILINE))
    named = [
        span.split()[0]
        for span in re.findall(r"`([^`]+)`", doc[doc.index("- Verbs:") : doc.index("- `fetch` registers")])
    ]
    assert set(named) == verbs

    flags = set()
    for verb_name in verbs:
        flags |= set(re.findall(r"--[a-z][a-z-]*", _lab_help(verb_name, "--help")))
    for command in COMMANDS:  # init and the other top-level commands are named too
        flags |= set(re.findall(r"--[a-z][a-z-]*", _top_help(command, "--help")))
    named_flags = {flag for span in spans for flag in re.findall(r"--[a-z][a-z-]*", span)} - {"--no-sync"}
    assert named_flags <= flags, sorted(named_flags - flags)

    start = doc.index("Order:")
    order = re.findall(r"`([a-z_]+)`", doc[start : doc.index("\n\n", start)])  # up to the first blank line
    assert order == list(PHASES)

    exit_text = doc[doc.index("- Exit codes:") : doc.index("Every", doc.index("- Exit codes:"))]
    stated = {int(code): phrase for code, phrase in re.findall(r"(\d) ([a-z][a-z ]*?)[;.]", exit_text)}
    assert stated == {
        0: "ok",
        ValidationError.exit_code: "validation failed",
        BlockedError.exit_code: "blocked",
        PolicyDeniedError.exit_code: "policy denied",
        PreconditionError.exit_code: "precondition failed",
        BettongError.exit_code: "anything else",
    }

    sources = "\n".join(
        path.read_text(encoding="utf-8")
        for path in (ROOT / "src" / "bettong").rglob("*")
        if path.is_file() and path.suffix in {".py", ".json", ".tmpl"}
    )
    snake = {span for span in spans if re.fullmatch(r"[a-z]+(?:_[a-z0-9]+)+", span)} - DOC_NAMES_NOT_CODES
    missing = sorted(name for name in snake if f'"{name}"' not in sources)
    assert missing == [], missing

    targets = set(re.findall(r"^([a-z-]+):", (repo / "bettong.mk").read_text(encoding="utf-8"), re.MULTILINE))
    named_targets = set(re.findall(r"`make ([a-z-]+)", doc))
    assert named_targets <= targets, sorted(named_targets - targets)


# 10. make verify and verify-release with a lab's re-decider (acceptance finding D1). These run the recipes for real:
# the toy checker passes the synthetic test, so the recipe reaches doctor and then check.


def _make_for_real(repo: Path, data: Path, target: str) -> subprocess.CompletedProcess[str]:
    """Run make on the scaffolded repo with the venv's own bettong and pytest on PATH (RUN is empty, not uv run)."""
    environment = {
        "PATH": os.pathsep.join([str(Path(sys.executable).parent), os.environ.get("PATH", "/usr/bin:/bin")]),
        "PYTHONPATH": os.pathsep.join([str(repo / "src"), str(ROOT / "src")]),
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    return subprocess.run(
        [MAKE or "make", "--no-print-directory", "-C", str(repo), f"DATA_DIR={data}", "RUN=", target],
        capture_output=True,
        text=True,
        env=environment,
        check=False,
        timeout=300,
    )


def _lean_scaffold(root: Path, *, engine: str, command: list[str]) -> tuple[Path, Path]:
    repo = root / "repo"
    repo.mkdir(parents=True)
    init_investigation(HYPHEN, repo)
    write(repo / "Makefile", MAKEFILE)
    (contract,) = (repo / "contracts").glob("*-contract-v1.json")
    document = json.loads(contract.read_text(encoding="utf-8"))
    document["solver"]["independent"] = {
        "required": engine != "none",
        "engine": engine,
        "command": command,
        "command_sha256": "0" * 64,  # doctor only looks for the program
        "timeout_seconds": 10,
    }
    contract.write_text(json.dumps(document), encoding="utf-8")
    data = root / "data"
    data.mkdir()
    return repo, data


@needs_make
@pytest.mark.parametrize("target", ["verify", "verify-release"])
def test_make_verify_stops_when_the_lab_re_decider_is_missing(tmp_path: Path, target: str) -> None:
    repo, data = _lean_scaffold(tmp_path, engine="lean", command=[str(tmp_path / "no-such-redecider")])
    result = _make_for_real(repo, data, target)
    assert result.returncode != 0, result.stdout + result.stderr
    assert "re-decider binary not found" in result.stdout  # doctor's redecider check names it
    assert "check --repo" not in result.stdout  # the check never ran
    assert "cli replay" not in result.stdout  # nor the release replay


@needs_make
def test_make_verify_passes_once_the_lab_re_decider_is_present(tmp_path: Path) -> None:
    repo, data = _lean_scaffold(tmp_path, engine="lean", command=["/bin/echo", "UNSAT"])
    result = _make_for_real(repo, data, "verify")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "check --repo" in result.stdout


@needs_make
def test_make_verify_passes_for_a_lab_without_a_re_decider(tmp_path: Path) -> None:
    repo, data = _lean_scaffold(tmp_path, engine="none", command=[])
    result = _make_for_real(repo, data, "verify")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "check --repo" in result.stdout


def test_the_second_readers_stub_writes_at_most_a_thousand_units_on_a_line(
    scaffolded: Scaffolded, tmp_path: Path
) -> None:
    code = (scaffolded.repo / "contracts" / scaffolded.slug / "second_reader.py").read_text(encoding="utf-8")
    stub: dict[str, Any] = {"__name__": "stub"}
    exec(compile(code, "second_reader.py", "exec"), stub)
    stub["rows"] = lambda path: ((f"u{n:04d}", "published", {}) for n in range(2500))
    job = {"sources": [{"path": "raw", "sha256": "0" * 64}], "claims": [{"id": "mean"}]}
    job["output"] = str(tmp_path / "output.jsonl")
    write(tmp_path / "job.json", json.dumps(job))
    stub["main"](str(tmp_path / "job.json"))
    written = [json.loads(line) for line in Path(job["output"]).read_text(encoding="utf-8").splitlines()]
    assert [len(line["pairs"][1]) for line in written if "pairs" in line] == [1000, 1000, 500]
