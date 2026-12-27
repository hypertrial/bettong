"""Package the Rust program in a target-specific wheel without executing it."""

import hashlib
import json
import os
import platform
import subprocess
import sys
from pathlib import Path

from hatchling.builders.hooks.plugin.interface import BuildHookInterface


class EngineHook(BuildHookInterface):
    def initialize(self, version, build_data):
        if version == "editable":
            return
        host = sys.platform, platform.machine()
        if host == ("darwin", "arm64"):
            tag = f"macosx_{platform.mac_ver()[0].split('.')[0]}_0_arm64"
        elif host == ("linux", "x86_64"):
            tag = "linux_x86_64"
        else:
            raise RuntimeError("Bettong needs macOS ARM64 or Linux x86-64")
        root = Path(self.root)
        target = Path(os.environ.get("CARGO_TARGET_DIR", root / "build" / "rust")).resolve()
        target_triple = "aarch64-apple-darwin" if sys.platform == "darwin" else "x86_64-unknown-linux-gnu"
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
            check=True,
        )
        binary = target / target_triple / "release" / "bettong-engine"
        if binary.is_symlink() or not binary.is_file() or not os.access(binary, os.X_OK):
            raise RuntimeError("Missing executable engine")
        manifest = binary.with_suffix(".json")
        with binary.open("rb") as file:
            digest = hashlib.file_digest(file, "sha256").hexdigest()
        manifest.write_text(json.dumps({"protocol": "bettong.engine/1", "sha256": digest}, sort_keys=True))
        if os.environ.get("BETTONG_PROOF_BUILD") == "1":
            lean = root / "lean"
            sources = sorted((lean / "Bettong").glob("*.lean"))
            if not sources:
                raise RuntimeError("Missing Lean sources")

            def hashes():
                return {
                    str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest()
                    for p in sorted((lean / "Bettong").glob("*.lean"))
                }

            def build_sources():
                files = [
                    lean / "Main.lean",
                    lean / "Bettong.lean",
                    lean / "lakefile.toml",
                    lean / "lean-toolchain",
                ]
                return {str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest() for p in files}

            before = hashes()
            source_tree = build_sources()
            toolchain = (lean / "lean-toolchain").read_bytes()
            guard = (lean / "Bettong/Axioms.lean").read_text()
            required = "#guard_msgs in #print axioms Bettong.Fast.normalized_range_iff_fits"
            if required not in guard:
                raise RuntimeError("Missing theorem axiom guard")
            subprocess.run(["lake", "build", "Bettong.Axioms", "bettong-check"], cwd=lean, check=True)
            subprocess.run(["lake", "env", "lean", "Bettong/Axioms.lean"], cwd=lean, check=True)
            checked = subprocess.run(
                ["lake", "env", "lean", "--stdin"],
                cwd=lean,
                check=True,
                capture_output=True,
                input=b"import Bettong.Fast\n#print axioms Bettong.Fast.normalized_range_iff_fits\n",
            )
            expected = b"'Bettong.Fast.normalized_range_iff_fits' depends on axioms: [propext, Classical.choice, Quot.sound]"
            if (
                checked.stdout.strip() != expected
                or hashes() != before
                or build_sources() != source_tree
                or (lean / "lean-toolchain").read_bytes() != toolchain
            ):
                raise RuntimeError("Lean proof or source verification failed")
            checker = lean / ".lake/build/bin/bettong-check"
            if checker.is_symlink() or not checker.is_file() or not os.access(checker, os.X_OK):
                raise RuntimeError("Missing Lean checker")
            checker_sha = hashlib.sha256(checker.read_bytes()).hexdigest()
            receipt = binary.parent / "bettong-proof.json"
            receipt.write_text(
                json.dumps(
                    {
                        "checked": True,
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
