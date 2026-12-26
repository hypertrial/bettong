"""Check the files of the lab's checker, including helpers loaded within its package."""

import ast
import dis
import inspect
import sys
from collections.abc import Mapping
from functools import lru_cache
from pathlib import Path
from types import CodeType, ModuleType
from typing import Any

from bettong.errors import ValidationError
from bettong.evidence import checker_missing
from bettong.second import program_sha256, read_listed


def _unlisted() -> ValidationError:
    return ValidationError(
        "the lab checker loaded code outside the files of its claim",
        code="checker_file_unlisted",
        next_action="List the checker's module, package initializers and loaded helpers in checker_files.",
    )


def _changed() -> ValidationError:
    return ValidationError(
        "the loaded checker or one of its listed files differs from the pinned source",
        code="checker_changed",
        next_action="Restore the pinned files and start a fresh process, or declare a new contract version.",
    )


@lru_cache(maxsize=32)
def _source(path: Path, sha: str) -> tuple[set[CodeType], dict[str, Any]]:
    """Compile the pinned Python source without running it. A new pin must never reuse the old code."""
    source = read_listed(path.parent, path.name, sha, keep=True)
    if source is None:
        raise _changed()
    try:
        tree = ast.parse(source, filename=str(path))
        compiled = compile(tree, str(path), "exec", dont_inherit=True)
    except (SyntaxError, ValueError, TypeError):
        raise _changed() from None
    codes = set()
    pending = [compiled]
    while pending:
        code = pending.pop()
        codes.add(code)
        pending.extend(child for child in code.co_consts if isinstance(child, CodeType))
    constants = {}
    for node in tree.body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1:
            target = node.targets[0]
            if isinstance(target, ast.Name) and target.id.isupper() and isinstance(node.value, ast.Constant):
                constants[target.id] = node.value.value
    return codes, constants


def _loaded_source(path: Path, sha: str, module: ModuleType | None, checker: object, package: bool) -> None:
    """Catch stale imports after editing and repinning a file in a running interpreter."""
    if path.suffix != ".py":
        return
    codes, constants = _source(path, sha)
    functions = [getattr(checker, "check", None)]
    classes = list(type(checker).__mro__)
    if module is not None:
        namespace = vars(module)
        if any(namespace.get(key, ...) != value for key, value in constants.items()):
            raise _changed()
        if package:
            functions.extend(value for value in namespace.values() if inspect.isfunction(value))
            classes.extend(
                value
                for value in namespace.values()
                if inspect.isclass(value) and value.__module__ == module.__name__
            )
    seen: set[type] = set()
    seen_functions: set[int] = set()
    while functions or classes:
        if classes:
            cls = classes.pop()
            if cls in seen:
                continue
            seen.add(cls)
            for value in vars(cls).values():
                if inspect.isclass(value) and value.__module__ == cls.__module__:
                    classes.append(value)
                elif isinstance(value, (staticmethod, classmethod)):
                    functions.append(value.__func__)
                elif isinstance(value, property):
                    functions.extend((value.fget, value.fset, value.fdel))
                elif inspect.isfunction(value):
                    functions.append(value)
            continue
        function = functions.pop()
        if inspect.ismethod(function):
            function = function.__func__
        if not inspect.isfunction(function) or id(function) in seen_functions:
            continue
        seen_functions.add(id(function))
        code = function.__code__
        if Path(code.co_filename).absolute() != path:
            continue
        if code not in codes:
            raise _changed()
        # Follow only globals referenced by this code, including nested code objects.
        # Scanning the whole module would also inspect unrelated instrumented functions.
        pending = [code]
        while pending:
            part = pending.pop()
            pending.extend(child for child in part.co_consts if isinstance(child, CodeType))
            for instruction in dis.get_instructions(part):
                if instruction.opname in {"LOAD_GLOBAL", "LOAD_NAME"}:
                    helper = function.__globals__.get(instruction.argval)
                    if inspect.isfunction(helper):
                        functions.append(helper)
                    else:
                        cls = helper if inspect.isclass(helper) else type(helper)
                        if cls.__module__ == function.__module__:
                            classes.extend(cls.__mro__)


def check_checker(contract: Mapping[str, Any], checker: object | None) -> None:
    """Verify each lab claim's checker_files relative to the parent of the checker's top-level module.

    Raises BlockedError (checker_missing) or ValidationError (checker_file_unlisted, checker_changed).
    Reads local files and the loaded modules of the checker's package. No imports or execution. Detects
    stale checker methods, referenced functions, package classes, and simple module constants. Does not attest the entire
    runtime, dependencies or arguments.
    """
    claims = [claim for claim in contract["claims"] if claim["check"] == "lab"]
    if not claims:
        return
    if checker is None:
        raise checker_missing()
    name = type(checker).__module__
    top = name.partition(".")[0]
    module = sys.modules.get(top)
    source = getattr(module, "__file__", None)
    if not source:  # an explicitly loaded module need not be registered
        try:
            source = inspect.getfile(getattr(checker, "check", type(checker)))
        except (TypeError, OSError):
            raise _unlisted() from None
    path = Path(source).absolute()
    package = hasattr(module, "__path__")
    folder = path.parent.parent if package else path.parent
    loaded = {path: module}
    if package:
        for key, child in sys.modules.copy().items():
            if key.startswith(top + ".") and child is not None:
                origin = getattr(child, "__file__", None)
                if origin:
                    loaded[Path(origin).absolute()] = child
                elif not hasattr(child, "__path__"):
                    raise _unlisted()
    for claim in claims:
        files = claim["checker_files"]
        try:
            program_sha256(folder, files)
        except ValidationError as error:
            if error.code != "second_reader_changed":
                raise
            raise _changed() from None
        listed = {folder / entry["path"]: entry["sha256"] for entry in files}
        if not loaded.keys() <= listed.keys():
            raise _unlisted()
    for origin, loaded_module in loaded.items():
        _loaded_source(origin, listed[origin], loaded_module, checker, package)
