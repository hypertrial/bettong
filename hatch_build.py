"""Package the Rust program in a target-specific wheel without executing it."""

import hashlib
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import tomllib
import zipfile
from pathlib import Path

from hatchling.builders.hooks.plugin.interface import BuildHookInterface


def _mac_binary(path, major):
    """Reject stale builds and binaries that need a newer OS than the wheel tag."""

    def output(*args):
        return subprocess.check_output([*args, str(path)], text=True)

    info = output("vtool", "-show-build")
    targets = re.findall(r"^\s*minos (\d+(?:\.\d+){1,2})$", info, re.M)
    if (
        len(targets) != 1
        or re.findall(r"^\s*platform (\S+)$", info, re.M) != ["MACOS"]
        or tuple(map(int, targets[0].split("."))) > (major, 0, 0)
        or output("lipo", "-archs").strip() != "arm64"
    ):
        raise RuntimeError(f"Incompatible macOS deployment target or architecture for {path.name}")
    libraries = output("otool", "-L").splitlines()[1:]
    if not libraries or any(
        not row.strip().startswith(("/usr/lib/", "/System/Library/")) for row in libraries
    ):
        raise RuntimeError(f"Unverified dynamic libraries for {path.name}")


def _mac_object(path, major):
    info = subprocess.check_output(["vtool", "-show-build", str(path)], text=True)
    targets = re.findall(r"^\s*minos (\d+(?:\.\d+){1,2})$", info, re.M)
    if (
        len(targets) != 1
        or re.findall(r"^\s*platform (\S+)$", info, re.M) != ["MACOS"]
        or tuple(map(int, targets[0].split("."))) > (major, 0, 0)
        or subprocess.check_output(["lipo", "-archs", str(path)], text=True).strip() != "arm64"
    ):
        raise RuntimeError(f"Incompatible macOS project object: {path.name}")


def _local_prefixes(env, root, target):
    """Map each build machine directory that must not ship to a neutral name."""
    home = Path.home()
    prefixes = {
        str(home): "/home",
        env.get("CARGO_HOME") or str(home / ".cargo"): "/cargo",
        env.get("RUSTUP_HOME") or str(home / ".rustup"): "/rustup",
        str(root): "/bettong",
        str(root.resolve()): "/bettong",
        str(target): "/target",
    }
    for path in prefixes:
        # A path such as /bettong or /root also matches ordinary text, such as the project URLs.
        if not os.path.isabs(path) or min(len(Path(path).parts), len(Path(path).resolve().parts)) < 3:
            raise RuntimeError(f"Build path is relative, too short or too generic to scan for: {path}")
    return prefixes


def _refuse_dropped_flags(env):
    """CARGO_ENCODED_RUSTFLAGS silently overrides every other Cargo rustflags setting."""
    found = [
        name
        for name, value in env.items()
        if value and re.fullmatch(r"CARGO_(BUILD|TARGET_\w+)_RUSTFLAGS", name)
    ]
    folders = [folder / ".cargo" for folder in (Path.cwd(), *Path.cwd().parents)]
    folders.append(Path(env.get("CARGO_HOME") or Path.home() / ".cargo"))
    for path in (folder / name for folder in folders for name in ("config", "config.toml")):
        try:
            text = path.read_text()
        except (FileNotFoundError, NotADirectoryError):
            continue
        except OSError as error:
            raise RuntimeError(f"Cannot check Cargo settings for rustflags: {path}") from error
        config = tomllib.loads(text)
        tables = [config.get("build", {}), *config.get("target", {}).values()]
        if "include" in config or any("rustflags" in table for table in tables):
            found.append(str(path))
    if found:
        raise RuntimeError(
            "The path remaps would drop these Cargo settings; remove them: " + ", ".join(found)
        )


def _rustflags(env, prefixes):
    """Keep the caller's flags and add the remaps; the encoded form allows spaces in paths."""
    if "CARGO_ENCODED_RUSTFLAGS" in env:
        flags = env["CARGO_ENCODED_RUSTFLAGS"].split("\x1f")
    else:
        flags = env.get("RUSTFLAGS", "").split()
    # rustc applies the last matching remap, so the most specific prefix goes last.
    flags += [f"--remap-path-prefix={old}={prefixes[old]}" for old in sorted(prefixes, key=len)]
    return "\x1f".join(filter(None, flags))


def _no_local_paths(wheel, paths):
    needles = {str(p).encode() for path in paths for p in (Path(path), Path(path).resolve())}
    with zipfile.ZipFile(wheel) as archive:
        for name in archive.namelist():
            data = archive.read(name)
            if name == "bettong/bin/bettong-check":
                # Lean's prebuilt runtime carries its CI's source paths, which match a /Users/runner home.
                data = data.replace(b"/Users/runner/work/lean4/", b"")
            if any(needle in data for needle in needles):
                raise RuntimeError(f"Home or build path in wheel member {name}")


def _lean_inputs(lean):
    if lean.is_symlink() or not lean.is_dir():
        raise RuntimeError("Invalid Lean project directory")
    paths = [
        lean / name
        for name in ("Main.lean", "Bettong.lean", "lakefile.toml", "lake-manifest.json", "lean-toolchain")
    ]
    folder = lean / "Bettong"
    if folder.is_symlink() or not folder.is_dir():
        raise RuntimeError("Invalid Lean source directory")
    entries = sorted(folder.iterdir())
    if any(entry.is_symlink() or not entry.is_file() or entry.suffix != ".lean" for entry in entries):
        raise RuntimeError("Invalid Lean source entry")
    paths += entries
    if not any(path.parent == folder for path in paths):
        raise RuntimeError("Missing Lean sources")
    result = {}
    for path in paths:
        if path.is_symlink() or not path.is_file():
            raise RuntimeError("Invalid Lean input")
        result[str(path.relative_to(lean))] = hashlib.sha256(path.read_bytes()).hexdigest()
    return result


class EngineHook(BuildHookInterface):
    def initialize(self, version, build_data):
        if version == "editable":
            return
        host = sys.platform, platform.machine()
        env = os.environ.copy()
        mac = host == ("darwin", "arm64")
        if mac:
            major = int(platform.mac_ver()[0].split(".")[0])
            tag = f"macosx_{major}_0_arm64"
            target_os = f"{major}.0"
            if env.get("MACOSX_DEPLOYMENT_TARGET", target_os) != target_os:
                raise RuntimeError(f"Build with MACOSX_DEPLOYMENT_TARGET={target_os} to match this wheel")
            env["MACOSX_DEPLOYMENT_TARGET"] = target_os
        elif host == ("linux", "x86_64"):
            tag = "linux_x86_64"
        else:
            raise RuntimeError("Bettong needs macOS ARM64 or Linux x86-64")
        root = Path(self.root)
        target = Path(os.environ.get("CARGO_TARGET_DIR") or root / "build" / "rust").resolve()
        target_triple = "aarch64-apple-darwin" if sys.platform == "darwin" else "x86_64-unknown-linux-gnu"
        self._local_paths = _local_prefixes(env, root, target)
        _refuse_dropped_flags(env)
        cargo_env = {**env, "CARGO_ENCODED_RUSTFLAGS": _rustflags(env, self._local_paths)}
        subprocess.run(
            [
                "cargo",
                "build",
                "--locked",
                "--release",
                "--manifest-path",
                str(root / "engine/Cargo.toml"),
                "--bin",
                "bettong-engine",
                "--target",
                target_triple,
                "--target-dir",
                str(target),
            ],
            env=cargo_env,
            check=True,
        )
        binary = target / target_triple / "release" / "bettong-engine"
        if binary.is_symlink() or not binary.is_file() or not os.access(binary, os.X_OK):
            raise RuntimeError("Missing executable engine")
        if mac:
            _mac_binary(binary, major)
        manifest = binary.with_suffix(".json")
        with binary.open("rb") as file:
            digest = hashlib.file_digest(file, "sha256").hexdigest()
        manifest.write_text(json.dumps({"protocol": "bettong.engine/1", "sha256": digest}, sort_keys=True))
        if os.environ.get("BETTONG_PROOF_BUILD") == "1":
            original_lean = root / "lean"
            source_inventory = _lean_inputs(original_lean)
            self._lean_temp = tempfile.TemporaryDirectory(prefix="bettong-lean-build-")
            lean = Path(self._lean_temp.name) / "lean"
            lean.mkdir()
            for name in source_inventory:
                destination = lean / name
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(original_lean / name, destination)
            if _lean_inputs(original_lean) != source_inventory or _lean_inputs(lean) != source_inventory:
                raise RuntimeError("Lean inputs changed while staging")

            def hashes():
                return {
                    "lean/" + str(p.relative_to(lean)): hashlib.sha256(p.read_bytes()).hexdigest()
                    for p in sorted((lean / "Bettong").glob("*.lean"))
                }

            def build_sources():
                files = [
                    lean / "Main.lean",
                    lean / "Bettong.lean",
                    lean / "lakefile.toml",
                    lean / "lean-toolchain",
                ]
                return {
                    "lean/" + str(p.relative_to(lean)): hashlib.sha256(p.read_bytes()).hexdigest()
                    for p in files
                }

            before = hashes()
            source_tree = build_sources()
            toolchain = (lean / "lean-toolchain").read_bytes()
            guard = (lean / "Bettong/Axioms.lean").read_text()
            required = "#guard_msgs in #print axioms Bettong.Fast.normalized_range_iff_fits"
            if required not in guard:
                raise RuntimeError("Missing theorem axiom guard")
            subprocess.run(
                ["lake", "build", "Bettong.Axioms", "bettong-check"], cwd=lean, check=True, env=env
            )
            subprocess.run(["lake", "env", "lean", "Bettong/Axioms.lean"], cwd=lean, check=True, env=env)
            checked = subprocess.run(
                ["lake", "env", "lean", "--stdin"],
                cwd=lean,
                check=True,
                capture_output=True,
                input=b"import Bettong.Fast\n#print axioms Bettong.Fast.normalized_range_iff_fits\n",
            )
            report_theorem = "BettongCorrespondence.reportCheck_sound"
            if "#guard_msgs in #print axioms " + report_theorem not in guard:
                raise RuntimeError("Missing report theorem axiom guard")
            report = subprocess.run(
                ["lake", "env", "lean", "--stdin"],
                cwd=lean,
                check=True,
                capture_output=True,
                input=f"import Bettong.Correspondence\n#print axioms {report_theorem}\n".encode(),
            )
            report_expected = f"'{report_theorem}' depends on axioms: [propext, Classical.choice, Quot.sound]"
            if report.stdout.strip() != report_expected.encode():
                raise RuntimeError("Report theorem verification failed")
            expected = b"'Bettong.Fast.normalized_range_iff_fits' depends on axioms: [propext, Classical.choice, Quot.sound]"
            if (
                checked.stdout.strip() != expected
                or _lean_inputs(original_lean) != source_inventory
                or _lean_inputs(lean) != source_inventory
                or hashes() != before
                or build_sources() != source_tree
                or (lean / "lean-toolchain").read_bytes() != toolchain
            ):
                raise RuntimeError("Lean proof or source verification failed")
            checker = lean / ".lake/build/bin/bettong-check"
            if checker.is_symlink() or not checker.is_file() or not os.access(checker, os.X_OK):
                raise RuntimeError("Missing Lean checker")
            if mac:
                objects = list((lean / ".lake/build").rglob("*.o")) + list(
                    (lean / ".lake/build").rglob("*.o.export")
                )
                if not objects:
                    raise RuntimeError("Missing Lean project objects")
                for obj in objects:
                    _mac_object(obj, major)
                _mac_binary(checker, major)
            checker_sha = hashlib.sha256(checker.read_bytes()).hexdigest()
            receipt = binary.parent / "bettong-proof.json"
            receipt.write_text(
                json.dumps(
                    {
                        "checked": True,
                        "reports": {
                            "protocol": "bettong.report-check/1",
                            "theorem": report_theorem,
                            "log": hashlib.sha256(report.stdout).hexdigest(),
                        },
                        "theorem": "Bettong.Fast.normalized_range_iff_fits",
                        "axioms": ["propext", "Classical.choice", "Quot.sound"],
                        "lean": before,
                        "source_tree": source_tree,
                        "checker": checker_sha,
                        "engine": digest,
                        "toolchain": hashlib.sha256(toolchain).hexdigest(),
                        "log": hashlib.sha256(checked.stdout).hexdigest(),
                    },
                    sort_keys=True,
                    separators=(",", ":"),
                )
            )
            build_data["force_include"][str(checker)] = "bettong/bin/bettong-check"
            build_data["force_include"][str(receipt)] = "bettong/bin/bettong-proof.json"
        build_data["pure_python"] = False
        build_data["tag"] = f"py312-none-{tag}"
        for path in (binary, manifest):
            build_data["force_include"][str(path)] = "bettong/bin/" + path.name

    def finalize(self, version, build_data, artifact_path):
        lean_temp = getattr(self, "_lean_temp", None)
        if lean_temp:
            lean_temp.cleanup()
        if version == "editable":
            return
        try:
            _no_local_paths(artifact_path, [*self._local_paths, *([lean_temp.name] if lean_temp else [])])
        except RuntimeError:
            Path(artifact_path).unlink()
            raise
