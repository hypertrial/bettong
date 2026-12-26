"""Lab checker file declarations bind the checker and its loaded helpers."""

import copy
import hashlib
import importlib
import sys
from pathlib import Path

import pytest
from instances import contract

from bettong.contracts import validate_contract
from bettong.errors import BettongError


def _entry(root: Path, path: str) -> dict[str, str]:
    return {"path": path, "sha256": hashlib.sha256((root / path).read_bytes()).hexdigest()}


def _check(document: dict, checker: object) -> None:
    # Import inside the test so missing implementation is reported per case.
    from bettong.checker import check_checker

    check_checker(document, checker)


def _refused(code: str, func, *args) -> None:
    with pytest.raises(BettongError) as caught:
        func(*args)
    assert caught.value.code == code


@pytest.fixture
def modules(tmp_path, monkeypatch):
    """An actual package and a standalone module, with a deferred import."""
    package = tmp_path / "widget_checker_pkg"
    package.mkdir()
    (package / "__init__.py").write_text("", encoding="utf-8")
    (package / "helper.py").write_text("VALUE = 1\n", encoding="utf-8")
    (package / "checker.py").write_text(
        "class Checker:\n"
        "    def load_helper(self):\n"
        "        from . import helper\n"
        "        return helper.VALUE\n",
        encoding="utf-8",
    )
    (tmp_path / "widget_standalone.py").write_text("class Checker:\n    pass\n", encoding="utf-8")
    monkeypatch.syspath_prepend(str(tmp_path))
    importlib.invalidate_caches()
    yield tmp_path
    for name in list(sys.modules):
        if (
            name == "widget_standalone"
            or name == "widget_checker_pkg"
            or name.startswith("widget_checker_pkg.")
        ):
            sys.modules.pop(name, None)
    importlib.invalidate_caches()


def _document(root: Path, *paths: str) -> dict:
    document = contract()
    document["claims"][0]["checker_files"] = [_entry(root, path) for path in paths]
    return document


def test_checker_files_required_for_lab_claim() -> None:
    document = contract()
    document["claims"][0].pop("checker_files", None)
    _refused("schema_invalid", validate_contract, document)


def test_standalone_checker_is_pinned_relative_to_its_parent(modules: Path) -> None:
    checker = importlib.import_module("widget_standalone").Checker()
    document = _document(modules, "widget_standalone.py")
    validate_contract(document)
    _check(document, checker)


def test_package_checker_and_listed_helper_pass(modules: Path) -> None:
    checker = importlib.import_module("widget_checker_pkg.checker").Checker()
    checker.load_helper()
    document = _document(
        modules,
        "widget_checker_pkg/__init__.py",
        "widget_checker_pkg/checker.py",
        "widget_checker_pkg/helper.py",
    )
    validate_contract(document)
    _check(document, checker)


@pytest.mark.parametrize("change", ["changed", "missing"])
def test_modified_or_missing_listed_file_is_refused(modules: Path, change: str) -> None:
    checker = importlib.import_module("widget_standalone").Checker()
    document = _document(modules, "widget_standalone.py")
    path = modules / "widget_standalone.py"
    if change == "changed":
        path.write_text("class Checker:\n    changed = True\n", encoding="utf-8")
    else:
        path.unlink()
    _refused("checker_changed", _check, document, checker)


def test_helper_loaded_after_first_check_must_be_listed(modules: Path) -> None:
    checker = importlib.import_module("widget_checker_pkg.checker").Checker()
    document = _document(modules, "widget_checker_pkg/__init__.py", "widget_checker_pkg/checker.py")
    _check(document, checker)
    assert checker.load_helper() == 1
    _refused("checker_file_unlisted", _check, document, checker)


def test_every_lab_claim_is_checked(modules: Path) -> None:
    checker = importlib.import_module("widget_standalone").Checker()
    document = _document(modules, "widget_standalone.py")
    second = copy.deepcopy(document["claims"][0])
    second["id"] = "other"
    second["checker_files"][0]["sha256"] = "0" * 64
    document["claims"].append(second)
    _refused("checker_changed", _check, document, checker)


@pytest.mark.parametrize(
    "paths",
    [
        ["widget_standalone.py", "widget_standalone.py"],
        ["widget_standalone.py", "WIDGET_STANDALONE.PY"],
        ["/absolute.py"],
        ["a//b.py"],
        ["a/./b.py"],
        ["a/" + ".." + "/b.py"],
    ],
)
def test_unsafe_or_duplicate_paths_are_refused(paths: list[str]) -> None:
    document = contract()
    document["claims"][0]["checker_files"] = [{"path": path, "sha256": "0" * 64} for path in paths]
    _refused("contract_invalid", validate_contract, document)


def test_changed_imported_helper_is_refused(modules: Path) -> None:
    checker = importlib.import_module("widget_checker_pkg.checker").Checker()
    document = _document(
        modules,
        "widget_checker_pkg/__init__.py",
        "widget_checker_pkg/checker.py",
        "widget_checker_pkg/helper.py",
    )
    assert checker.load_helper() == 1
    _check(document, checker)
    (modules / "widget_checker_pkg/helper.py").write_text("VALUE = 2\n", encoding="utf-8")
    _refused("checker_changed", _check, document, checker)


def test_symlinked_checker_file_is_refused(modules: Path) -> None:
    checker = importlib.import_module("widget_standalone").Checker()
    document = _document(modules, "widget_standalone.py")
    original = modules / "widget_standalone.py"
    target = modules / "copy.py"
    target.write_bytes(original.read_bytes())
    original.unlink()
    original.symlink_to(target)
    _refused("checker_changed", _check, document, checker)


def test_linear_claim_does_not_require_checker_files(modules: Path) -> None:
    checker = importlib.import_module("widget_standalone").Checker()
    document = _document(modules, "widget_standalone.py")
    document["claims"].append({"id": "linear", "check": "linear"})
    _check(document, checker)


@pytest.mark.parametrize("reload_modules", [False, True], ids=["stale-object", "fresh-import"])
def test_repinned_checker_matches_loaded_code(modules: Path, reload_modules: bool) -> None:
    path = modules / "widget_standalone.py"
    path.write_text("class Checker:\n    def check(self):\n        return 1\n", encoding="utf-8")
    checker = importlib.import_module("widget_standalone").Checker()
    assert checker.check() == 1
    _check(_document(modules, "widget_standalone.py"), checker)
    path.write_text("class Checker:\n    def check(self):\n        return 222\n", encoding="utf-8")
    document = _document(modules, "widget_standalone.py")
    if reload_modules:
        sys.modules.pop("widget_standalone")
        importlib.invalidate_caches()
        checker = importlib.import_module("widget_standalone").Checker()
        assert checker.check() == 222
        _check(document, checker)
    else:
        assert checker.check() == 1
        _refused("checker_changed", _check, document, checker)


@pytest.mark.parametrize("reload_modules", [False, True], ids=["stale-helper", "fresh-import"])
def test_repinned_helper_matches_loaded_code(modules: Path, reload_modules: bool) -> None:
    checker = importlib.import_module("widget_checker_pkg.checker").Checker()
    paths = (
        "widget_checker_pkg/__init__.py",
        "widget_checker_pkg/checker.py",
        "widget_checker_pkg/helper.py",
    )
    assert checker.load_helper() == 1
    _check(_document(modules, *paths), checker)
    (modules / "widget_checker_pkg/helper.py").write_text("VALUE = 222\n", encoding="utf-8")
    document = _document(modules, *paths)
    if reload_modules:
        for name in list(sys.modules):
            if name == "widget_checker_pkg" or name.startswith("widget_checker_pkg."):
                sys.modules.pop(name)
        importlib.invalidate_caches()
        checker = importlib.import_module("widget_checker_pkg.checker").Checker()
        assert checker.load_helper() == 222
        _check(document, checker)
    else:
        assert checker.load_helper() == 1
        _refused("checker_changed", _check, document, checker)


@pytest.mark.parametrize("moment", ["before", "during"])
def test_check_population_pins_before_and_after_decisions(modules: Path, moment: str) -> None:
    from lab import Lab, refused, write_json

    from bettong.contracts import load_contract

    checker_path = modules / "widget_standalone.py"
    checker_path.write_text(
        "from lab import Checker as Base\n"
        "class Checker(Base):\n"
        "    calls = 0\n"
        "    def check(self, *args):\n"
        "        self.calls += 1\n"
        "        self.touch()\n"
        "        return super().check(*args)\n",
        encoding="utf-8",
    )
    checker = importlib.import_module("widget_standalone").Checker()
    lab = Lab(modules, freeze=False)
    draft = load_contract(lab.contract_path)
    draft["claims"][0]["checker_files"] = [_entry(modules, "widget_standalone.py")]
    write_json(lab.contract_path, draft)
    checker.touch = lambda: checker_path.write_text("# changed after pinning", encoding="utf-8")
    with lab.open(checker=checker) as run:
        lab.advance(run, "compare_readers")
        if moment == "before":
            checker.touch()
        refused("checker_changed", lab.phase, run, "check_population")
        assert (checker.calls > 0) == (moment == "during")
        assert "evidence" not in run.state.digests
        assert [event["phase"] for event in lab.ledger.events()].count("results_started") == int(
            moment == "during"
        )


@pytest.mark.parametrize("member", ["method", "static", "class", "property", "package_class"])
@pytest.mark.parametrize("fresh", [False, True])
def test_repinned_class_helpers_match_loaded_code(modules: Path, member: str, fresh: bool) -> None:
    package = modules / "widget_checker_pkg"
    target = package / ("helper.py" if member == "package_class" else "checker.py")
    decorators = {
        "method": "",
        "static": "    @staticmethod\n",
        "class": "    @classmethod\n",
        "property": "    @property\n",
        "package_class": "",
    }
    argument = "" if member == "static" else "cls" if member == "class" else "self"

    def source(value: int) -> str:
        return f"class Checker:\n{decorators[member]}    def helper({argument}):\n        return {value}\n    def check(self):\n        return self.helper\n"

    target.write_text(source(1), encoding="utf-8")
    if member == "package_class":
        (package / "checker.py").write_text(
            "from .helper import Checker as Helper\n"
            "class Checker:\n"
            "    def check(self):\n"
            "        return Helper().helper()\n",
            encoding="utf-8",
        )
    checker = importlib.import_module("widget_checker_pkg.checker").Checker()
    paths = (
        "widget_checker_pkg/__init__.py",
        "widget_checker_pkg/checker.py",
        "widget_checker_pkg/helper.py",
    )
    _check(_document(modules, *paths), checker)
    target.write_text(source(222), encoding="utf-8")
    if fresh:
        for name in list(sys.modules):
            if name == "widget_checker_pkg" or name.startswith("widget_checker_pkg."):
                sys.modules.pop(name)
        importlib.invalidate_caches()
        checker = importlib.import_module("widget_checker_pkg.checker").Checker()
        _check(_document(modules, *paths), checker)
    else:
        _refused("checker_changed", _check, _document(modules, *paths), checker)


def test_repinned_standalone_class_helper_is_refused(modules: Path) -> None:
    path = modules / "widget_standalone.py"
    path.write_text(
        "class Checker:\n    def helper(self):\n        return 1\n    def check(self):\n        return self.helper()\n",
        encoding="utf-8",
    )
    checker = importlib.import_module("widget_standalone").Checker()
    _check(_document(modules, "widget_standalone.py"), checker)
    path.write_text(
        "class Checker:\n    def helper(self):\n        return 222\n    def check(self):\n        return self.helper()\n",
        encoding="utf-8",
    )
    _refused("checker_changed", _check, _document(modules, "widget_standalone.py"), checker)


@pytest.mark.parametrize("nested", [False, True])
@pytest.mark.parametrize("fresh", [False, True])
def test_repinned_standalone_function_helper(modules: Path, nested: bool, fresh: bool) -> None:
    path = modules / "widget_standalone.py"

    def source(value: int) -> str:
        middle = "def middle():\n    return helper()\n" if nested else ""
        called = "middle" if nested else "helper"
        return f"def helper():\n    return {value}\n{middle}class Checker:\n    def check(self):\n        return {called}()\n"

    path.write_text(source(1), encoding="utf-8")
    checker = importlib.import_module("widget_standalone").Checker()
    _check(_document(modules, "widget_standalone.py"), checker)
    path.write_text(source(222), encoding="utf-8")
    document = _document(modules, "widget_standalone.py")
    if fresh:
        sys.modules.pop("widget_standalone")
        importlib.invalidate_caches()
        checker = importlib.import_module("widget_standalone").Checker()
        _check(document, checker)
    else:
        _refused("checker_changed", _check, document, checker)


@pytest.mark.parametrize("use_instance", [False, True])
def test_repinned_standalone_helper_class_is_refused_on_first_check(
    modules: Path, use_instance: bool
) -> None:
    path = modules / "widget_standalone.py"
    call = "helper" if use_instance else "Helper()"
    source = (
        "class Helper:\n    def calculate(self):\n        return 1\n"
        "helper = Helper()\n"
        f"class Checker:\n    def check(self):\n        return {call}.calculate()\n"
    )
    path.write_text(source, encoding="utf-8")
    checker = importlib.import_module("widget_standalone").Checker()
    path.write_text(source.replace("return 1", "return 222"), encoding="utf-8")
    assert checker.check() == 1
    _refused("checker_changed", _check, _document(modules, "widget_standalone.py"), checker)
