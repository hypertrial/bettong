"""Repository hygiene: banned names, URL hosts, banned calls in src, parent-directory traversal, and the version.

Banned terms are stored only as SHA-256 hashes. A hit is reported by
file, line and hash prefix, never by the word itself.
"""

import ast
import bisect
import hashlib
import re
import subprocess
import tomllib
from pathlib import Path
from urllib.parse import urlsplit

import pytest

import bettong

ROOT = Path(__file__).resolve().parents[1]
SKIPPED_NAMES = frozenset({"uv.lock", "LICENSE"})

# Hashes of lowercase single words, lowercased word pairs joined by one space, and case-sensitive acronyms.
BANNED_WORD_HASHES = frozenset(
    {
        "c24abe52792dddb2d9ab8d4696417ab59cd4561a0f52acdbb512dd676f26a1fe",
        "83965992f86438172b60adc975d248074b1a0c54969cf336d89b7e4f097e1de7",
        "a5dbe5acf3464731fe0e195b1efe4b59929eb0e27035065fdaff6586fa3728f9",
        "16f09ed2d586a62c995b225cc163ad703ee892b7db5a4cb6c884fd351d824e61",
        "8ea45eb5c61f11b5c89052117bd995837477ae8b760692e9a8643c307b8279f9",
        "981c82b53498d8ec4220dac173fbbb6d11ad708d8f1b31fdbed4e39701dbdfe9",
        "a66a539984802413e4198351a63a894f0658b155ecaa4b49777126ccb5d0b3bc",
        "222daab4ddadfbc710c60187b01105784944ceb77cf2e906be9d3fb7d89652c3",
        "9a48c783765d5c58418f5defd8453f8bbf116ed0a0416ad1f60baee56474beda",
        "724f92f8cb38408715702812909881c9089bb6873d204398178da562ba2720ac",
    }
)
BANNED_PAIR_HASHES = frozenset(
    {
        "06d2ec9fb516096e530655d76b72c73d562add83ec4cc689e5b278c61b3fe005",
        "6268bd83d6d830a52c99f9ba3cffb2d543e5222ce6fde6a2419d68ec322351c4",
        "2b38c50efae58dc170556bc060edb3a97caa513c1c008009c8306535877ec47c",
        "bbd17d566bece44357785b3f0eb032270931e82ee186dd1cdf68139668553e8c",
    }
)
BANNED_ACRONYM_HASHES = frozenset(
    {
        "b30bbb7924ddac9a90ee9deea51ea20b032203faa7465084574d0cba921f3ffd",
        "4bf03efe2ec7be1916ad27a674a99d343b26c5f9c25939d2569676a8257ddb02",
        "0779a9cf03c24adf40c8e20aa592def290119dd939b0ac5b3401e350a75b78c4",
        "00784b2eeef95db8ac4ee40671e88d47531dbd580f43020536da5c5ef3265fa5",
    }
)

_WORD = re.compile(r"[A-Za-z0-9]+")
_URL = re.compile(r"https?://[^\s\"'`()\[\]>]+")  # "<" stays in so placeholders like <host> are seen whole
ALLOWED_HOSTS = frozenset({"localhost", "127.0.0.1", "json-schema.org", "www.w3.org"})  # last: SVG namespace
ALLOWED_SUFFIXES = (".example", ".test", ".invalid")
# (repo-relative path, stripped line) pairs that may contain a parent-directory reference. Empty for now.
ALLOWED_TRAVERSAL_LINES: frozenset[tuple[str, str]] = frozenset()


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def banned_hits(text: str) -> list[tuple[int, str]]:
    """Return (line, hash) for every banned word, adjacent word pair or acronym in text."""
    words = [(m.group(), m.start()) for m in _WORD.finditer(text)]
    newlines = [m.start() for m in re.finditer("\n", text)]

    def line_of(offset: int) -> int:
        return bisect.bisect_right(newlines, offset) + 1

    hits: list[tuple[int, str]] = []
    for word, offset in words:
        lowered = _sha(word.lower())
        if lowered in BANNED_WORD_HASHES:
            hits.append((line_of(offset), lowered))
        exact = _sha(word)
        if exact in BANNED_ACRONYM_HASHES:
            hits.append((line_of(offset), exact))
    for (first, offset), (second, _) in zip(words, words[1:], strict=False):
        pair = _sha(f"{first.lower()} {second.lower()}")
        if pair in BANNED_PAIR_HASHES:
            hits.append((line_of(offset), pair))
    return hits


def url_problems(text: str) -> list[int]:
    """Return the line of every http(s) URL whose host is not allowed. Placeholder hosts are skipped."""
    newlines = [m.start() for m in re.finditer("\n", text)]
    problems: list[int] = []
    for match in _URL.finditer(text):
        netloc = urlsplit_safe(match.group())
        if netloc is None:
            problems.append(bisect.bisect_right(newlines, match.start()) + 1)
            continue
        raw_host, host, path = netloc
        if any(char in raw_host for char in "{<$"):
            continue
        if host in ALLOWED_HOSTS or host.endswith(ALLOWED_SUFFIXES):
            continue
        if host == "github.com" and path.startswith("/hypertrial/"):
            continue
        problems.append(bisect.bisect_right(newlines, match.start()) + 1)
    return problems


def urlsplit_safe(url: str) -> tuple[str, str, str] | None:
    """Return (raw host, lowercased host, path) for url, or None when it cannot be parsed."""
    try:
        parts = urlsplit(url)
        host = parts.hostname or ""
    except ValueError:
        return None
    return parts.netloc.rpartition("@")[2], host, parts.path


def python_hazards(tree: ast.AST) -> list[tuple[int, str]]:
    """Return (line, what) for each shell=True argument, os.system, input() call or sys.stdin use."""
    banned_attributes = {("os", "system"), ("sys", "stdin")}
    found: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            for keyword in node.keywords:
                literal_false = isinstance(keyword.value, ast.Constant) and keyword.value.value is False
                if keyword.arg == "shell" and not literal_false:
                    found.append((node.lineno, "shell argument"))
            if isinstance(node.func, ast.Name) and node.func.id == "input":
                found.append((node.lineno, "input() call"))
        elif isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
            if (node.value.id, node.attr) in banned_attributes:
                found.append((node.lineno, f"{node.value.id}.{node.attr}"))
        elif isinstance(node, ast.ImportFrom) and node.module in {"os", "sys"}:
            for alias in node.names:
                if (node.module, alias.name) in banned_attributes:
                    found.append((node.lineno, f"from {node.module} import {alias.name}"))
    return found


def traversal_lines(relative: str, text: str) -> list[int]:
    """Return the line numbers of parent-directory references that are not allowlisted."""
    return [
        number
        for number, line in enumerate(text.splitlines(), start=1)
        if "../" in line and (relative, line.strip()) not in ALLOWED_TRAVERSAL_LINES
    ]


def _text_files() -> dict[str, str]:
    listing = subprocess.run(
        ["git", "-C", str(ROOT), "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
        capture_output=True,
        check=True,
    ).stdout
    texts: dict[str, str] = {}
    for name in listing.decode("utf-8").split("\0"):
        path = ROOT / name
        if not name or name in SKIPPED_NAMES or not path.is_file():
            continue
        data = path.read_bytes()
        if b"\0" in data:
            continue
        try:
            texts[name] = data.decode("utf-8")
        except UnicodeDecodeError:
            continue
    return texts


@pytest.fixture(scope="module")
def files() -> dict[str, str]:
    return _text_files()


def test_scanner_sees_tracked_files(files: dict[str, str]) -> None:
    assert "pyproject.toml" in files
    assert "tests/test_repo_hygiene.py" in files


def test_no_banned_terms_in_repository(files: dict[str, str]) -> None:
    failures = [
        f"{name}:{line}: banned term, sha256 prefix {digest[:12]}"
        for name, text in files.items()
        for line, digest in banned_hits(text)
    ]
    assert not failures, "\n".join(failures)


@pytest.mark.parametrize(
    ("text", "hits"),
    [
        ("A Zorblat.", 1),  # single word, any case
        ("quill marsh", 1),  # adjacent pair
        ("quill or marsh", 0),
        ("QZX", 1),  # acronym in capitals
        ("qzx", 0),  # acronyms are case-sensitive
        ("clean words", 0),
    ],
)
def test_banned_matcher_catches_fragments(monkeypatch: pytest.MonkeyPatch, text: str, hits: int) -> None:
    # invented terms, so that this file never spells a real one
    monkeypatch.setitem(globals(), "BANNED_WORD_HASHES", {_sha("zorblat")})
    monkeypatch.setitem(globals(), "BANNED_PAIR_HASHES", {_sha("quill marsh")})
    monkeypatch.setitem(globals(), "BANNED_ACRONYM_HASHES", {_sha("QZX")})
    assert len(banned_hits(text)) == hits


def test_every_url_host_is_allowed(files: dict[str, str]) -> None:
    failures = [
        f"{name}:{line}: URL host not allowed"
        for name, text in files.items()
        for line in url_problems(text)
        # Cargo writes this exact registry identifier to every checksum-pinned dependency.
        if not (
            name == "engine/Cargo.lock"
            and text.splitlines()[line - 1]
            == 'source = "registry+' + "https" + '://github.com/rust-lang/crates.io-index"'
        )
    ]
    assert not failures, "\n".join(failures)


@pytest.mark.parametrize(
    ("url", "problems"),
    [
        ("{s}://example.org/x", 1),  # real-looking domain
        ("{s}://sub.example.org/x", 1),
        ("{s}://github.com/other/repo", 1),
        ("{s}://github.com/hypertrial/bettong", 0),
        ("{s}://json-schema.org/draft/2020-12/schema", 0),
        ("{s}://localhost:8000/a", 0),
        ("{s}://127.0.0.1/a", 0),
        ("{s}://fixture.example/a", 0),
        ("{s}://fixture.test/a", 0),
        ("{s}://fixture.invalid", 0),
        ("{s}://{{host}}/x", 0),  # placeholder
        ("{s}://<host>.example/x", 0),
        ("{s}://$HOST/x", 0),
    ],
)
def test_url_checker_rules(url: str, problems: int) -> None:
    scheme = "ht" + "tps"  # spelled in parts so this file holds no literal URL
    assert len(url_problems(url.format(s=scheme))) == problems


def test_src_has_no_shell_os_system_input_or_stdin() -> None:
    failures = []
    for path in sorted((ROOT / "src").rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        failures += [f"{path.relative_to(ROOT)}:{line}: {what}" for line, what in python_hazards(tree)]
    assert not failures, "\n".join(failures)


@pytest.mark.parametrize(
    ("source", "hazards"),
    [
        ("import subprocess\nsubprocess.run(['ls'], shell=True)\n", 1),
        ("import subprocess\nsubprocess.run(['ls'], shell=False)\n", 0),
        ("import os\nos.system('ls')\nx = input('?')\n", 2),
        ("import sys\ndata = sys.stdin.read()\n", 1),
        ("from os import system\n", 1),
    ],
)
def test_python_hazard_checker_rules(source: str, hazards: int) -> None:
    assert len(python_hazards(ast.parse(source))) == hazards


def test_src_has_no_parent_directory_references(files: dict[str, str]) -> None:
    failures = [
        f"{name}:{line}: parent-directory reference"
        for name, text in files.items()
        if Path(name).parts[0] == "src"
        for line in traversal_lines(name, text)
    ]
    assert not failures, "\n".join(failures)


def test_traversal_checker_flags_the_reference_line() -> None:
    assert traversal_lines("src/x.py", "ok = 1\n" + "open('" + "../" + "x')\n") == [2]
    assert traversal_lines("src/x.py", "ok = 1\n") == []


def test_the_package_version_is_the_project_version() -> None:
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    assert bettong.__version__ == project["version"]
    assert f'`"{project["version"]}"`' in (ROOT / "docs" / "API.md").read_text(encoding="utf-8")
