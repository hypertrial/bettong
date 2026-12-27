"""Opt-in local reuse of completed checks. Direct make targets always run fresh."""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import platform
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def git(*args: str) -> bytes:
    return subprocess.check_output(["git", *args], cwd=ROOT)


def native_inputs(env: dict[str, str]) -> list[Path] | None:
    """Require a known SDK, toolchain and resolved locked packages for local reuse."""
    if sys.platform != "darwin":
        return None

    def output(*cmd):
        return subprocess.check_output(cmd, cwd=ROOT, env=env, text=True, timeout=15).strip()

    paths = []
    try:
        for tool in ("cargo", "rustc", "cc", "ld", "xcrun"):
            name = shutil.which(tool, path=env.get("PATH"))
            if not name:
                return None
            paths.append(Path(name))
        sysroot = Path(output("rustc", "--print", "sysroot"))
        sdk = Path(output("xcrun", "--show-sdk-path"))
        paths.extend(
            [
                sysroot / "bin/rustc",
                sysroot / "bin/cargo",
                sdk / "SDKSettings.json",
                Path(output("xcrun", "--find", "clang")),
                Path(output("xcrun", "--find", "ld")),
            ]
        )
        for parent in (ROOT, *ROOT.parents, Path(env["HOME"])):
            for name in ("config", "config.toml"):
                config = parent / ".cargo" / name
                if config.exists() or config.is_symlink():
                    # Wrappers, external path overrides and auxiliary config imports are unbounded.
                    return None
        meta = json.loads(
            output(
                "cargo",
                "metadata",
                "--locked",
                "--offline",
                "--format-version",
                "1",
                "--manifest-path",
                "engine/Cargo.toml",
            )
        )
        trees = [sysroot / "lib", sdk / "usr/lib"]
        for pkg in meta["packages"]:
            if pkg["source"] is not None:
                trees.append(Path(pkg["manifest_path"]).parent)
        for tree in trees:
            if not tree.is_dir():
                return None
            for directory, dirs, names in os.walk(tree, onerror=_raise):
                dirs.sort()
                paths.extend(Path(directory, name) for name in sorted(names))
    except (KeyError, ValueError, OSError, subprocess.SubprocessError):
        return None
    return paths


def identity(tier: str, env: dict[str, str]) -> str | None:
    """A dirty tree can run checks but cannot produce or reuse a pass."""
    # A proof build invokes Lake and the resolved Lean toolchain. Their full
    # dependency graph is outside this local cache's identity.
    if env.get("BETTONG_PROOF_BUILD") == "1":
        return None
    if git("status", "--porcelain", "--untracked-files=all", "--ignore-submodules=none"):
        return None
    native = native_inputs(env)
    if native is None or not (ROOT / ".venv/bin/python").is_file():
        return None
    digest = hashlib.sha256()
    digest.update(git("rev-parse", "--verify", "HEAD"))
    digest.update(
        json.dumps([tier, env, str(ROOT), platform.platform(), sys.version], sort_keys=True).encode()
    )
    paths = [ROOT / os.fsdecode(name) for name in git("ls-files", "-z").split(b"\0") if name]
    paths.extend(native)
    for exe in ("make", "uv", "git"):
        paths.append(Path(shutil.which(exe, path=env.get("PATH")) or exe).absolute())
    paths.extend([Path(sys.executable), ROOT / ".venv/bin/python"])
    checker = ROOT / "lean/.lake/build/bin/bettong-check"
    if checker.exists():
        paths.append(checker)
    # The editable package and all installed libraries, entry points and native dependencies.
    for base in (ROOT / ".venv", ROOT / "src", ROOT / "tests", ROOT / "examples", ROOT / "scripts"):
        for directory, dirs, names in os.walk(base, onerror=_raise):
            dirs[:] = sorted(d for d in dirs if d != "__pycache__")
            for d in dirs:
                if Path(directory, d).is_symlink():
                    return None
            paths.extend(Path(directory, name) for name in sorted(names))
    for path in paths:
        if not path.is_file():
            return None
        with path.open("rb") as file:
            file_hash = hashlib.file_digest(file, "sha256").hexdigest()
        digest.update(json.dumps([str(path), str(path.resolve()), path.stat().st_mode, file_hash]).encode())
    return digest.hexdigest()


def _raise(error: OSError) -> None:
    raise error


def environment() -> dict[str, str]:
    # No inherited selection, plugin, make recipe or command overrides. Use the
    # same explicit environment for the check and for its identity.
    names = (
        "PATH",
        "HOME",
        "USER",
        "LANG",
        "LC_ALL",
        "TMPDIR",
        "UV_CACHE_DIR",
        "UV_OFFLINE",
        "VERIFY_WORKERS",
        "BETTONG_SLOW",
        "BETTONG_LEAN_REQUIRED",
        "BETTONG_PROOF_BUILD",
        "DEVELOPER_DIR",
        "SDKROOT",
    )
    env = {name: os.environ[name] for name in names if name in os.environ}
    env["PYTHONNOUSERSITE"] = "1"
    env["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"
    return env


def verified(tier: str, directory: Path, *, fresh: bool, status: bool, direct: bool = False) -> int:
    if tier not in ("check", "verify"):
        raise ValueError(tier)
    env = os.environ.copy() if direct else environment()
    stamp = directory / f"{tier}.json"
    if directory.is_symlink() or directory.stat().st_uid != os.getuid() or directory.stat().st_mode & 0o022:
        return 1
    fd = os.open(directory / "lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "r+") as lock:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.getuid():
            return 1
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        key = None if direct else identity(tier, env)
        expected = {"schema": 1, "tier": tier, "key": key, "completed": True}
        if key and not fresh and stamp.is_file() and not stamp.is_symlink():
            if stamp.read_bytes() == json.dumps(expected, sort_keys=True).encode():
                print(f"Reusing completed {tier} {key}")
                return 0
        if status:
            return 1
        for name in ("check.json", "verify.json"):
            (directory / name).unlink(missing_ok=True)
        start = time.monotonic()
        code = subprocess.run(["make", "-f", "Makefile", f"_{tier}"], cwd=ROOT, env=env).returncode
        print(f"Fresh {tier} completed in {time.monotonic() - start:.2f}s with exit {code}")
        if code != 0:
            return code
        if key is not None:
            if key != identity(tier, env):
                print("Verification inputs changed. No pass recorded.", file=sys.stderr)
                return 1
            with tempfile.NamedTemporaryFile(dir=directory, delete=False) as tmp:
                tmp.write(json.dumps(expected, sort_keys=True).encode())
                tmp.flush()
                os.fsync(tmp.fileno())
            os.replace(tmp.name, stamp)
        return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("tier", choices=("check", "verify"))
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--fresh", action="store_true")
    action.add_argument("--status", action="store_true")
    action.add_argument(
        "--direct", action="store_true", help="always run fresh without recording a reusable pass"
    )
    args = parser.parse_args()
    try:
        base = Path(os.fsdecode(git("rev-parse", "--absolute-git-dir").strip()))
    except (FileNotFoundError, subprocess.CalledProcessError):
        if not args.direct or (ROOT / ".git").exists():
            raise
        base = ROOT / ".pytest_cache"
        base.mkdir(exist_ok=True)
    directory = base / "bettong-passes"
    directory.mkdir(mode=0o700, exist_ok=True)
    return verified(args.tier, directory, fresh=args.fresh, status=args.status, direct=args.direct)


if __name__ == "__main__":
    raise SystemExit(main())
