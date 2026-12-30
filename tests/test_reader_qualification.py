"""Synthetic controls and scoped qualification of independent readers."""

import copy
import gzip
import hashlib
import importlib.util
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"


def load(name):
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


qualify = load("qualify_reader")
reader = load("independent_reader")


@pytest.fixture(scope="module")
def receipt(tmp_path_factory):
    root = tmp_path_factory.mktemp("reader-controls")
    return dict(
        schema="bettong.reader-controls/1",
        installation={"synthetic": "pin"},
        duckdb=__import__("duckdb").__version__,
        controls=qualify.controls(reader, root),
    )


def observation(root, shape):
    path = root / shape
    fmt, options = qualify._control(path, shape, False)
    return reader.reconstruct(path, fmt, ["id", "value"], "id", bind_members=True, **options)


@pytest.mark.parametrize("shape", list(qualify.SHARED))
def test_scope_requires_a_subject_specific_challenge_for_each_shared_dependency(receipt, tmp_path, shape):
    observed = observation(tmp_path, shape)
    calls = []

    def challenge(dependency, subject):
        calls.append((dependency, subject))
        return "c" * 64

    result = qualify.check_scope(
        receipt, expected=qualify._seal(receipt), observation=observed, challenge=challenge
    )
    assert result["shape"] == shape
    assert [dep for dep, _ in calls] == qualify.SHARED[shape]
    assert all(subject == result["subject"] for _, subject in calls)
    assert result["challenges"] == {dep: "c" * 64 for dep in qualify.SHARED[shape]}


def test_controls_reject_reader_that_drops_duplicates(tmp_path):
    class BrokenReader:
        @staticmethod
        def reconstruct(*args, **kwargs):
            result = reader.reconstruct(*args, **kwargs)
            result["rows"] = result["rows"][:1]
            return result

    with pytest.raises(ValueError, match="reader_unqualified"):
        qualify.controls(BrokenReader, tmp_path)


@pytest.mark.parametrize("problem", ["pin", "control", "dependency", "challenge", "format"])
def test_scope_refuses_unqualified_inputs(receipt, tmp_path, problem):
    data = copy.deepcopy(receipt)
    observed = observation(tmp_path, "csv")
    expected = qualify._seal(data)

    def challenge(dep, subject):
        return None if problem == "challenge" else "a" * 64

    if problem == "pin":
        expected = "0" * 64
    elif problem == "control":
        data["controls"]["csv"]["negative"]["observations"] = data["controls"]["csv"]["clean"]["observations"]
        expected = qualify._seal(data)
    elif problem == "dependency":
        observed["dependencies"]["duckdb_version"] = "wrong"
    elif problem == "challenge":
        pass
    else:
        observed["format"] = "unknown"
    with pytest.raises(ValueError, match="reader_unqualified"):
        qualify.check_scope(data, expected=expected, observation=observed, challenge=challenge)


def test_launcher_refuses_wrong_pin_before_installation(tmp_path):
    pins = tmp_path / "pins.json"
    pins.write_text("{}")
    result = subprocess.run(
        [
            sys.executable,
            str(SCRIPTS / "qualify_reader.py"),
            str(tmp_path),
            str(tmp_path / "wheel"),
            str(pins),
            "0" * 64,
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode != 0
    assert "reader_unqualified" in result.stderr
    assert not result.stdout


@pytest.mark.parametrize("shape", ["zip_csv", "gzip_csv", "xlsx"])
def test_archive_observation_binds_all_expanded_members(tmp_path, shape):
    observed = observation(tmp_path, shape)
    path = tmp_path / shape
    if shape == "gzip_csv":
        members = {"payload": gzip.decompress(path.read_bytes())}
    else:
        with zipfile.ZipFile(path) as archive:
            members = {name: archive.read(name) for name in archive.namelist()}
    assert observed["schema"] == "independent-source/2"
    assert observed["expanded"] == {name: hashlib.sha256(data).hexdigest() for name, data in members.items()}


@pytest.mark.parametrize("shape", ["zip_csv", "gzip_csv", "xlsx"])
def test_scope_refuses_legacy_archive_projection(receipt, tmp_path, shape):
    observed = observation(tmp_path, shape)
    observed["schema"] = "independent-source/1"
    observed.pop("expanded")
    with pytest.raises(ValueError, match="reader_unqualified"):
        qualify.check_scope(
            receipt,
            expected=qualify._seal(receipt),
            observation=observed,
            challenge=lambda dep, subject: "a" * 64,
        )


@pytest.mark.parametrize(
    "shape,missing",
    [
        ("zip_csv", "csv"),
        ("zip_csv", "zipfile"),
        ("zip_csv", "zlib"),
        ("gzip_csv", "csv"),
        ("gzip_csv", "zlib"),
        ("xlsx", "xml"),
        ("xlsx", "zipfile"),
        ("xlsx", "zlib"),
    ],
)
def test_scope_rejects_each_missing_archive_challenge(receipt, tmp_path, shape, missing):
    observed = observation(tmp_path, shape)

    def challenge(dep, subject):
        return None if dep == missing else "a" * 64

    with pytest.raises(ValueError, match="reader_unqualified"):
        qualify.check_scope(
            receipt, expected=qualify._seal(receipt), observation=observed, challenge=challenge
        )
