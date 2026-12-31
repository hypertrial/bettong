"""Private wheel-bound interface to the normalized-problem development engine.

The protocol returns the reference result and cross-checks the optimized path.
It cannot authorize investigation promotion.
"""

import base64
import hashlib
import os
import re
import stat
import subprocess
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass
from fractions import Fraction
from importlib import metadata
from pathlib import Path
from typing import Any

from bettong.canonical import canonical_json_bytes, loads_strict
from bettong.errors import PreconditionError, ValidationError
from bettong.leanbridge import kill_group
from bettong.linear import Problem

PROTOCOL = "bettong.engine/1"
_MAX = 8 << 20


def _failure() -> ValidationError:
    return ValidationError(
        "Engine protocol or integrity check failed.",
        code="engine_invalid",
        next_action="Check the installed wheel and the normalized request.",
    )


def _read(path: Path, maximum: int) -> bytes:
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as f:
        info = os.fstat(f.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size > maximum:
            raise _failure()
        data = f.read(maximum + 1)
        if len(data) != info.st_size:
            raise _failure()
        return data


@dataclass(frozen=True)
class Engine:
    path: Path
    version: str
    sha256: str
    protocol: str = PROTOCOL


def installed_engine() -> Engine:
    """Check both wheel RECORD entries, the manifest and the executable."""
    try:
        dist = metadata.distribution("bettong")
        folder = Path(__file__).resolve().parent / "bin"
        if folder.is_symlink() or not folder.is_dir():
            raise _failure()
        files = dist.files or ()
        verified = []
        for filename, limit in (("bettong-engine", 64 << 20), ("bettong-engine.json", 4096)):
            path = folder / filename
            records = [entry for entry in files if str(entry) == "bettong/bin/" + filename]
            if len(records) != 1 or Path(records[0].locate()).absolute() != path:
                raise _failure()
            record = records[0]
            data = _read(path, limit)
            digest = hashlib.sha256(data)
            if (
                not record.hash
                or record.hash.mode != "sha256"
                or record.size != len(data)
                or record.hash.value != base64.urlsafe_b64encode(digest.digest()).decode().rstrip("=")
            ):
                raise _failure()
            verified.append((path, digest.hexdigest(), data))
        binary, sha256, _ = verified[0]
        if not os.access(binary, os.X_OK) or loads_strict(verified[1][2]) != {
            "protocol": PROTOCOL,
            "sha256": sha256,
        }:
            raise _failure()
        return Engine(binary, dist.version, sha256)
    except (OSError, ValueError, metadata.PackageNotFoundError, ValidationError):
        raise PreconditionError(
            "Verified Bettong wheel required.",
            code="engine_unavailable",
            next_action="Install the pinned platform wheel.",
        ) from None


def installed_proof(engine: Engine) -> dict[str, Any]:
    """Validate the proof receipt and checker against the installed wheel RECORD."""
    try:
        if engine != installed_engine():
            raise _failure()
        dist = metadata.distribution("bettong")
        folder = Path(__file__).resolve().parent / "bin"
        verified = []
        for filename, limit in (("bettong-proof.json", 65536), ("bettong-check", 256 << 20)):
            path = folder / filename
            records = [entry for entry in dist.files or () if str(entry) == "bettong/bin/" + filename]
            if len(records) != 1 or Path(records[0].locate()).absolute() != path:
                raise _failure()
            record = records[0]
            data = _read(path, limit)
            digest = hashlib.sha256(data)
            if (
                not record.hash
                or record.hash.mode != "sha256"
                or record.size != len(data)
                or record.hash.value != base64.urlsafe_b64encode(digest.digest()).decode().rstrip("=")
            ):
                raise _failure()
            verified.append((digest.hexdigest(), data))
        proof = loads_strict(verified[0][1])

        def hex64(value: Any) -> bool:
            return type(value) is str and re.fullmatch(r"[0-9a-f]{64}", value) is not None

        if (
            type(proof) is not dict
            or proof.keys() - {"reports", "joint_theorems"}
            != {
                "checked",
                "theorem",
                "axioms",
                "lean",
                "source_tree",
                "checker",
                "engine",
                "toolchain",
                "log",
            }
            or proof["checked"] is not True
            or proof["theorem"] != "Bettong.Fast.normalized_range_iff_fits"
            or proof["axioms"] != ["propext", "Classical.choice", "Quot.sound"]
            or proof["engine"] != engine.sha256
            or proof["checker"] != verified[1][0]
            or not os.access(folder / "bettong-check", os.X_OK)
            or not hex64(proof["toolchain"])
            or not hex64(proof["log"])
            or type(proof["source_tree"]) is not dict
            or proof["source_tree"].keys()
            != {"lean/Main.lean", "lean/Bettong.lean", "lean/lakefile.toml", "lean/lean-toolchain"}
            or not all(hex64(v) for v in proof["source_tree"].values())
            or proof["source_tree"]["lean/lean-toolchain"] != proof["toolchain"]
            or type(proof["lean"]) is not dict
            or not {"lean/Bettong/Axioms.lean", "lean/Bettong/Fast.lean", "lean/Bettong/Problem.lean"}
            <= proof["lean"].keys()
            or not all(
                re.fullmatch(r"lean/Bettong/[A-Za-z0-9_]+[.]lean", k) and hex64(v)
                for k, v in proof["lean"].items()
            )
        ):
            raise _failure()
        if "joint_theorems" in proof:
            path = folder.parent / "joint_theorems.json"
            records = [entry for entry in dist.files or () if str(entry) == "bettong/joint_theorems.json"]
            if len(records) != 1 or Path(records[0].locate()).absolute() != path:
                raise _failure()
            raw = _read(path, 65536)
            record = records[0]
            digest = hashlib.sha256(raw)
            pin = digest.hexdigest()
            if (
                pin != "121bbeef8b51e36896ff5c5bb358921690b3b436b3c0ea87f747daddc6d2a7a5"
                or not record.hash
                or record.hash.mode != "sha256"
                or record.size != len(raw)
                or record.hash.value != base64.urlsafe_b64encode(digest.digest()).decode().rstrip("=")
            ):
                raise _failure()
            table = loads_strict(raw)
            if proof["joint_theorems"] != {
                "semantics": "joint-linear/1",
                "map_sha256": pin,
                "log": table["log"],
            }:
                raise _failure()
            if any(
                proof["lean"].get(f"lean/Bettong/{module}.lean") != expected
                for module, expected in table["modules"].items()
            ):
                raise _failure()
        if "reports" in proof:
            report = proof["reports"]
            theorem = "BettongCorrespondence.reportCheck_sound"
            line = f"'{theorem}' depends on axioms: [propext, Classical.choice, Quot.sound]\n"
            if "lean/Bettong/Correspondence.lean" not in proof["lean"] or report != {
                "protocol": "bettong.report-check/1",
                "theorem": theorem,
                "log": hashlib.sha256(line.encode()).hexdigest(),
            }:
                raise _failure()
        return proof
    except (OSError, ValueError, TypeError, metadata.PackageNotFoundError, ValidationError):
        raise PreconditionError(
            "Verified proof-bearing Bettong wheel required.",
            code="engine_unavailable",
            next_action="Install the pinned proof-bearing wheel.",
        ) from None


def _wire(problem: Problem) -> dict[str, Any]:
    return {
        "values": [(str(v.low), str(v.high), v.whole) for v in problem.values],
        "extremes": [(e.kind, e.members) for e in problem.extremes],
        "equations": [
            (
                q.relation,
                [(i, str(c)) for i, c in q.values],
                [(i, str(c)) for i, c in q.extremes],
                str(q.constant),
            )
            for q in problem.equations
        ],
    }


def _endpoint(text: Any) -> Fraction:
    if type(text) is not str or not re.fullmatch(r"-?[0-9]{1,4300}(?:/[0-9]{1,4300})?", text):
        raise _failure()
    value = Fraction(text)
    if str(value) != text:
        raise _failure()
    return value


def _validate(reply: Any, plan: str, request: bytes, problems: Sequence[Problem]) -> list[dict[str, Any]]:
    if (
        type(reply) is not dict
        or reply.keys() != {"schema", "plan", "request_sha256", "results"}
        or reply["schema"] != "bettong.reply/2"
        or reply["request_sha256"] != hashlib.sha256(request).hexdigest()
        or reply["plan"] != plan
        or type(reply["results"]) is not list
        or len(reply["results"]) != len(problems)
    ):
        raise _failure()
    results: list[dict[str, Any]] = reply["results"]
    for ordinal, (item, problem) in enumerate(zip(results, problems, strict=True)):
        if (
            type(item) is not dict
            or item.keys() != {"low", "high", "fits", "ordinal"}
            or type(item["ordinal"]) is not int
            or item["ordinal"] != ordinal
            or len(problem.equations) != 1
        ):
            raise _failure()
        low, high = _endpoint(item["low"]), _endpoint(item["high"])
        fits = {"=": low <= 0 <= high, "<=": low <= 0, ">=": high >= 0}.get(problem.equations[0].relation)
        if low > high or fits is None or item["fits"] is not fits:
            raise _failure()
    return results


def evaluate(engine: Engine, plan: str, problems: Sequence[Problem], *, timeout: int) -> list[dict[str, Any]]:
    """Run a bounded batch in private staging. Require a pinned active binary."""
    if (
        not re.fullmatch("[a-f0-9]{64}", plan)
        or type(timeout) is not int
        or not 1 <= timeout <= 3600
        or len(problems) > 1024
        or engine != installed_engine()
    ):
        raise _failure()
    request = canonical_json_bytes(
        {"schema": PROTOCOL, "operation": "evaluate", "plan": plan, "problems": [_wire(p) for p in problems]}
    )
    if len(request) > _MAX:
        raise _failure()
    try:
        with tempfile.TemporaryDirectory(prefix="bettong-engine-") as tmp:
            root = Path(tmp)
            source, target = root / "request.json", root / "response.json"
            source.write_bytes(request)
            with subprocess.Popen(
                [engine.path, source, target],
                cwd=root,
                env={},
                start_new_session=True,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            ) as proc:
                try:
                    status = proc.wait(timeout=timeout)
                except BaseException:
                    kill_group(proc.pid)
                    raise
            if (
                status
                or set(root.iterdir()) != {source, target}
                or source.lstat().st_nlink != 1
                or target.lstat().st_nlink != 1
                or _read(source, _MAX) != request
                or installed_engine() != engine
            ):
                raise _failure()
            return _validate(loads_strict(_read(target, _MAX)), plan, request, problems)
    except subprocess.TimeoutExpired:
        raise PreconditionError(
            "Engine deadline reached.", code="engine_timeout", next_action="Inspect the work budget."
        ) from None
    except (OSError, ValueError, ZeroDivisionError, ValidationError):
        raise _failure() from None
