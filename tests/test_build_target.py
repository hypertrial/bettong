"""macOS wheel binaries must match their declared deployment target."""

import importlib.util
import re
import subprocess
import zipfile
from pathlib import Path
from types import SimpleNamespace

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


@pytest.fixture
def host(tmp_path, monkeypatch):
    """A Linux build of a fabricated engine, with no Cargo settings of the real machine."""
    monkeypatch.setattr(build.sys, "platform", "linux")
    monkeypatch.setattr(build.platform, "machine", lambda: "x86_64")
    for name in list(build.os.environ):
        if name.startswith(("CARGO", "RUSTUP", "RUSTFLAGS")) or name == "BETTONG_PROOF_BUILD":
            monkeypatch.delenv(name)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("CARGO_TARGET_DIR", str(tmp_path / "target"))
    monkeypatch.chdir(tmp_path)
    binary = tmp_path / "target" / "x86_64-unknown-linux-gnu" / "release" / "bettong-engine"
    binary.parent.mkdir(parents=True)
    binary.write_bytes(b"synthetic")
    binary.chmod(0o700)
    calls = []
    monkeypatch.setattr(build.subprocess, "run", lambda args, **kwargs: calls.append(kwargs["env"]))

    def run(root=tmp_path):
        hook = SimpleNamespace(root=str(root))
        build.EngineHook.initialize(hook, "standard", {"force_include": {}})
        return hook

    return SimpleNamespace(run=run, calls=calls, path=tmp_path)


def test_cargo_receives_the_remaps(host):
    host.run()
    (env,) = host.calls
    flags = env["CARGO_ENCODED_RUSTFLAGS"].split("\x1f")
    for old, new in [(host.path / "home", "/home"), (host.path / "target", "/target")]:
        assert f"--remap-path-prefix={old}={new}" in flags


@pytest.mark.parametrize("name", ["CARGO_HOME", "RUSTUP_HOME", "CARGO_TARGET_DIR"])
def test_empty_path_variable_is_unset(host, monkeypatch, name):
    monkeypatch.setenv(name, "")
    if name == "CARGO_TARGET_DIR":
        default = host.path / "build" / "rust" / "x86_64-unknown-linux-gnu" / "release"
        default.parent.mkdir(parents=True)
        (host.path / "target" / "x86_64-unknown-linux-gnu" / "release").rename(default)
    assert "." not in host.run()._local_paths


@pytest.mark.parametrize("name,value", [("HOME", "/root"), ("CARGO_HOME", "cargo"), ("checkout", "/bettong")])
def test_short_or_relative_build_path_is_refused_before_building(host, monkeypatch, name, value):
    # Linux has a /root that other users cannot read, so the path check must come first.
    monkeypatch.setattr(build, "_refuse_dropped_flags", lambda env: pytest.fail("read Cargo settings first"))
    if name != "checkout":
        monkeypatch.setenv(name, value)
    with pytest.raises(RuntimeError, match="too short"):
        host.run(value if name == "checkout" else host.path)
    assert host.calls == []


@pytest.mark.parametrize(
    "setting",
    ["CARGO_BUILD_RUSTFLAGS", "CARGO_TARGET_AARCH64_APPLE_DARWIN_RUSTFLAGS", "build", "target", "home"],
)
def test_cargo_flags_that_would_be_dropped_are_refused(host, monkeypatch, setting):
    if setting.startswith("CARGO"):
        monkeypatch.setenv(setting, "-C debuginfo=0")
    else:
        folder = host.path / ("home/.cargo" if setting == "home" else ".cargo")
        folder.mkdir(parents=True)
        table = 'target."cfg(unix)"' if setting == "target" else "build"
        (folder / "config.toml").write_text(f'[{table}]\nrustflags = ["-g"]\n')
    with pytest.raises(RuntimeError, match="would drop"):
        host.run()
    assert host.calls == []


def test_unreadable_cargo_settings_are_refused(host):
    folder = host.path / "home" / ".cargo"
    folder.mkdir(parents=True)
    # The superuser can still read this file, and must then refuse its contents.
    (folder / "config").write_text('[build]\nrustflags = ["-g"]\n')
    folder.chmod(0)
    try:
        with pytest.raises(RuntimeError, match=re.escape(str(folder / "config"))):
            host.run()
    finally:
        folder.chmod(0o700)
    assert host.calls == []


@pytest.mark.parametrize("leaked", [False, True])
def test_finalize_keeps_only_a_clean_wheel(tmp_path, leaked):
    wheel = tmp_path / "synthetic.whl"
    with zipfile.ZipFile(wheel, "w") as archive:
        archive.writestr("bettong/note.txt", "/synthetic/home/x" if leaked else "clean")
    hook = SimpleNamespace(_local_paths={"/synthetic/home": "/home"})
    if leaked:
        with pytest.raises(RuntimeError, match="Home or build path"):
            build.EngineHook.finalize(hook, "standard", {}, str(wheel))
    else:
        build.EngineHook.finalize(hook, "standard", {}, str(wheel))
    assert wheel.exists() is not leaked


@pytest.mark.parametrize(
    "member,text,refused",
    [
        ("bettong/bin/bettong-check", "/Users/runner/work/lean4/lean4/src/io.cpp", False),
        ("bettong/bin/bettong-check", "/Users/runner/work/other", True),
        ("bettong/bin/bettong-engine", "/Users/runner/work/lean4/lean4/src/io.cpp", True),
    ],
)
def test_only_the_checkers_lean_runtime_paths_are_exempt(tmp_path, member, text, refused):
    wheel = tmp_path / "synthetic.whl"
    with zipfile.ZipFile(wheel, "w") as archive:
        archive.writestr(member, text)
    if refused:
        with pytest.raises(RuntimeError, match="Home or build path"):
            build._no_local_paths(wheel, ["/Users/runner"])
    else:
        build._no_local_paths(wheel, ["/Users/runner"])
