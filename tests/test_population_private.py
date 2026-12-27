"""Private output modes survive a normal umask across the population workflow."""

import hashlib
import os
import stat
import time
from contextlib import contextmanager

import pytest

from bettong.errors import BettongError
from bettong.ledger import Actor
from bettong.population import Projection, Search
from bettong.population_check import recheck
from bettong.population_run import run_search
from bettong.population_transfer import export_projection, projection_digest


@contextmanager
def normal_umask():
    previous = os.umask(0o022)
    try:
        yield
    finally:
        os.umask(previous)


def projection(data):
    return Projection(hashlib.sha256(data).hexdigest(), len(data), data.count(b"\n"))


def private_file(path, data):
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(fd, "wb") as stream:
        stream.write(data)


@pytest.fixture
def completed(tmp_path):
    tmp_path.chmod(0o700)
    targets = b"0\tt\ts\t1\t2\n"
    candidates = b"0\ta\tx\t1\t2\n0\tb\ty\t1\t2\n1\tc\tz\t\t2\n"
    names = ("target-a.tsv", "target-b.tsv", "candidate-a.tsv", "candidate-b.tsv")
    inputs = {}
    for name, data in zip(names, (targets, targets, candidates, candidates), strict=True):
        path = tmp_path / name
        private_file(path, data)
        inputs[name] = path
    target_paths = (inputs[names[0]], inputs[names[1]])
    candidate_paths = (inputs[names[2]], inputs[names[3]])
    spec = Search("a" * 64, projection(targets), projection(candidates), 2, (0, 1), 10000)
    operator = Actor("operator", "widget-operator", "operator-session")
    verifier = Actor("verifier", "widget-verifier", "verifier-session")
    root = tmp_path / "result"
    verification = tmp_path / "verification.jsonl"
    with normal_umask():
        head = run_search(spec, "widget-study", operator, root, target_paths, candidate_paths)
        receipt = recheck(
            spec, root, target_paths, candidate_paths, "widget-study", head, verifier, verification
        )
    files = {name: root / name for name in ("contract.json", "history.jsonl", "result.json", "results.jsonl")}
    files.update(inputs)
    files["verification.jsonl"] = verification
    return files, root, receipt, tmp_path / "kit"


def test_normal_umask_produces_private_durable_and_export_files(completed):
    files, root, receipt, destination = completed
    assert receipt["hash"]
    assert stat.S_IMODE(root.stat().st_mode) == 0o700
    for path in files.values():
        assert stat.S_IMODE(path.stat().st_mode) == 0o600, str(path)
    deadline = time.monotonic() + 10
    with normal_umask():
        trusted = projection_digest(files, deadline=deadline)
        export_projection(files, destination, trusted=trusted, deadline=deadline, reserve=lambda _: None)
    assert stat.S_IMODE(destination.stat().st_mode) == 0o700
    for name, path in files.items():
        exported = destination / name
        assert stat.S_IMODE(exported.stat().st_mode) == 0o600
        assert exported.read_bytes() == path.read_bytes()


def test_world_readable_input_refused_by_digest_and_export(completed):
    files, _, _, destination = completed
    for path in files.values():
        path.chmod(0o600)
    deadline = time.monotonic() + 10
    trusted = projection_digest(files, deadline=deadline)
    files["target-a.tsv"].chmod(0o644)
    with pytest.raises((BettongError, OSError, ValueError)):
        projection_digest(files, deadline=deadline)
    with pytest.raises((BettongError, OSError, ValueError)):
        export_projection(files, destination, trusted=trusted, deadline=deadline, reserve=lambda _: None)
    assert not destination.exists()
