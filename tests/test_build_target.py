"""macOS wheel binaries must match their declared deployment target."""

import importlib.util
import subprocess
import zipfile
from pathlib import Path

import pytest

spec = importlib.util.spec_from_file_location(
    "bettong_build_hook", Path(__file__).resolve().parents[1] / "hatch_build.py"
)
build = importlib.util.module_from_spec(spec)
assert spec.loader is not None
spec.loader.exec_module(build)


def run_check(monkeypatch, *, info="platform MACOS\nminos 27.0\n", arch="arm64\n", libraries=None):
    if libraries is None:
        libraries = "binary:\n /usr/lib/libSystem.B.dylib (compatibility version 1.0.0)\n"
    calls = []

    def output(args, *, text):
        assert text is True
        calls.append(args)
        return {"vtool": info, "lipo": arch, "otool": libraries}[args[0]]

    monkeypatch.setattr(subprocess, "check_output", output)
    build._mac_binary(Path("/synthetic/engine"), 27)
    return calls


@pytest.mark.parametrize("minimum", ["26.9", "27.0", "27.0.0"])
def test_compatible_minimum_and_system_libraries(monkeypatch, minimum):
    calls = run_check(
        monkeypatch,
        info=f"Load command\n  platform MACOS\n  minos {minimum}\n",
        libraries="binary:\n /usr/lib/libSystem.B.dylib (version)\n /System/Library/example (version)\n",
    )
    assert calls == [
        ["vtool", "-show-build", "/synthetic/engine"],
        ["lipo", "-archs", "/synthetic/engine"],
        ["otool", "-L", "/synthetic/engine"],
    ]


@pytest.mark.parametrize(
    "info",
    [
        "platform MACOS\nminos 99.0\n",
        "platform MACOS\nminos 27.0.1\n",
        "platform IOS\nminos 27.0\n",
        "minos 27.0\n",
        "platform MACOS\nminos 27.0\nminos 26.0\n",
        "platform MACOS\nplatform IOS\nminos 27.0\n",
        "platform MACOS\nminos invalid\n",
    ],
)
def test_reject_incompatible_or_ambiguous_platform(monkeypatch, info):
    with pytest.raises(RuntimeError, match="deployment target or architecture"):
        run_check(monkeypatch, info=info)


@pytest.mark.parametrize("arch", ["x86_64\n", "arm64 x86_64\n", "\n"])
def test_reject_wrong_or_universal_architecture(monkeypatch, arch):
    with pytest.raises(RuntimeError, match="deployment target or architecture"):
        run_check(monkeypatch, arch=arch)


@pytest.mark.parametrize(
    "libraries",
    [
        "binary:\n",
        "binary:\n @rpath/evil.dylib (version)\n",
        "binary:\n /usr/local/lib/third.dylib (version)\n",
        "binary:\n /usr/lib/libSystem.B.dylib (version)\n /tmp/lib.dylib (version)\n",
    ],
)
def test_reject_unverified_or_missing_dependencies(monkeypatch, libraries):
    with pytest.raises(RuntimeError, match="dynamic libraries"):
        run_check(monkeypatch, libraries=libraries)


def test_failed_inspection_cannot_pass(monkeypatch):
    def failure(*args, **kwargs):
        raise subprocess.CalledProcessError(1, "vtool")

    monkeypatch.setattr(subprocess, "check_output", failure)
    with pytest.raises(subprocess.CalledProcessError):
        build._mac_binary(Path("/synthetic/engine"), 27)


@pytest.mark.parametrize("member", ["bettong/bin/engine", "bettong/note.txt"])
def test_wheel_with_a_build_path_is_rejected(tmp_path, member):
    wheel = tmp_path / "synthetic.whl"
    with zipfile.ZipFile(wheel, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(member, b"\0/synthetic/home/.cargo/lib.rs\0")
    build._no_local_paths(wheel, ["/synthetic/checkout"])
    with pytest.raises(RuntimeError, match="Home or build path"):
        build._no_local_paths(wheel, ["/synthetic/checkout", "/synthetic/home"])


def test_remaps_follow_caller_flags_with_the_most_specific_last():
    prefixes = {"/a b/checkout/build": "/target", "/a b": "/home"}
    assert build._rustflags({"RUSTFLAGS": "-C opt-level=3"}, prefixes).split("\x1f") == [
        "-C",
        "opt-level=3",
        "--remap-path-prefix=/a b=/home",
        "--remap-path-prefix=/a b/checkout/build=/target",
    ]
