"""Synthetic compressed population-kit transport and fresh recount checks."""

import time

import pytest
from test_population_check import OPERATOR
from test_population_check import candidate as candidate
from test_population_kit import kit_case as kit_case

from bettong.errors import BettongError
from bettong.ledger import Actor
from bettong.population_compressed import export_compressed, replay_compressed
from bettong.population_transfer import projection_digest


def export(case, *, trusted=None, reserve=lambda _: None):
    _, files, _, _, dest, _ = case
    deadline = time.monotonic() + 30
    pin = projection_digest(files, deadline=deadline) if trusted is None else trusted
    return export_compressed(files, dest, trusted=pin, deadline=deadline, reserve=reserve)


def replay(
    case, envelope, *, candidate=None, verifier=None, operator=OPERATOR, deadline=None, reserve=lambda _: None
):
    spec, _, head, verifier_head, dest, scratch = case
    return replay_compressed(
        spec,
        dest,
        "widget-study",
        head if candidate is None else candidate,
        verifier_head if verifier is None else verifier,
        scratch,
        envelope_digest=envelope,
        deadline=time.monotonic() + 30 if deadline is None else deadline,
        reserve=reserve,
        expected_operator=operator,
    )


def test_fresh_compressed_export_replay_and_identical_retry(kit_case):
    reservations = []
    envelope = export(kit_case, reserve=reservations.append)
    assert len(envelope) == 64 and reservations and all(value > 0 for value in reservations)
    event = replay(kit_case, envelope)
    assert event["hash"] == kit_case[3]
    assert export(kit_case, reserve=lambda _: pytest.fail("valid retry must not reserve")) == envelope
    assert replay(kit_case, envelope)["hash"] == kit_case[3]


@pytest.mark.parametrize("field", ["candidate", "verifier", "operator", "envelope", "deadline"])
def test_wrong_external_bindings_refuse(kit_case, field):
    envelope = export(kit_case)
    kwargs = {}
    if field == "candidate":
        kwargs["candidate"] = "0" * 64
    elif field == "verifier":
        kwargs["verifier"] = "0" * 64
    elif field == "operator":
        kwargs["operator"] = Actor("operator", "different", "different")
    elif field == "envelope":
        envelope = "0" * 64
    else:
        kwargs["deadline"] = time.monotonic() - 1
    with pytest.raises((BettongError, ValueError, OSError, TimeoutError)):
        replay(kit_case, envelope, **kwargs)


def test_changed_source_after_pin_refused_before_export(kit_case):
    _, files, _, _, dest, _ = kit_case
    pin = projection_digest(files, deadline=time.monotonic() + 30)
    files["target-a.tsv"].write_bytes(files["target-a.tsv"].read_bytes() + b"changed")
    with pytest.raises((BettongError, ValueError, OSError)):
        export(kit_case, trusted=pin)
    assert not dest.exists()


def test_reservation_refusal_prevents_publication(kit_case):
    def deny(amount):
        assert amount > 0
        raise RuntimeError("no reservation")

    with pytest.raises(RuntimeError, match="no reservation"):
        export(kit_case, reserve=deny)
    assert not kit_case[4].exists()


@pytest.mark.parametrize(
    "name", ["target-a.tsv.z", "candidate-b.tsv.z", "results.jsonl.z", "contract.json", "envelope.json"]
)
@pytest.mark.parametrize("fault", ["missing", "corrupt", "symlink"])
def test_missing_corrupted_or_symlink_kit_member_refused(kit_case, tmp_path, name, fault):
    envelope = export(kit_case)
    path = kit_case[4] / name
    if fault == "missing":
        path.unlink()
    elif fault == "corrupt":
        raw = path.read_bytes()
        path.write_bytes(raw + b"x")
    else:
        replacement = tmp_path / "outside"
        replacement.write_bytes(path.read_bytes())
        path.unlink()
        path.symlink_to(replacement)
    with pytest.raises((BettongError, ValueError, OSError)):
        replay(kit_case, envelope)


def test_extra_kit_member_and_compressed_trailing_data_refused(kit_case):
    envelope = export(kit_case)
    extra = kit_case[4] / "unexpected"
    extra.write_bytes(b"x")
    with pytest.raises((BettongError, ValueError, OSError)):
        replay(kit_case, envelope)
    extra.unlink()
    target = kit_case[4] / "target-a.tsv.z"
    target.write_bytes(target.read_bytes() + b"trailing")
    with pytest.raises((BettongError, ValueError, OSError)):
        replay(kit_case, envelope)


@pytest.mark.parametrize("field", ["offset", "size", "compressed_size", "sha256", "compressed_sha256"])
def test_rehashed_envelope_with_corrupt_chunk_index_refused(kit_case, field):
    import hashlib
    import json

    from bettong.canonical import canonical_json_bytes

    export(kit_case)
    path = kit_case[4] / "envelope.json"
    data = json.loads(path.read_bytes())
    chunk = data["streams"]["target-a.tsv"]["chunks"][0]
    chunk[field] = "0" * 64 if field.endswith("sha256") else chunk[field] + 1
    raw = canonical_json_bytes(data)
    path.write_bytes(raw)
    new_pin = hashlib.sha256(raw).hexdigest()
    with pytest.raises((BettongError, ValueError, OSError)):
        replay(kit_case, new_pin)


def test_late_compressed_mutation_during_recount_is_refused(kit_case, monkeypatch):
    import bettong.population_compressed as compressed

    envelope = export(kit_case)
    original = compressed._recheck
    changed = []

    def corrupt(*args, **kwargs):
        result = original(*args, **kwargs)
        path = kit_case[4] / "target-a.tsv.z"
        raw = path.read_bytes()
        path.write_bytes(bytes([raw[0] ^ 1]) + raw[1:])
        changed.append(True)
        return result

    monkeypatch.setattr(compressed, "_recheck", corrupt)
    with pytest.raises((BettongError, ValueError, OSError)):
        replay(kit_case, envelope)
    assert changed == [True]


def test_authenticated_compressed_chunk_with_trailing_bytes_refused(kit_case):
    import hashlib
    import json

    from bettong.canonical import canonical_json_bytes

    export(kit_case)
    root = kit_case[4]
    path = root / "target-a.tsv.z"
    altered = path.read_bytes() + b"trailing"
    path.write_bytes(altered)
    metadata_path = root / "envelope.json"
    env = json.loads(metadata_path.read_bytes())
    metadata = env["streams"]["target-a.tsv"]
    assert len(metadata["chunks"]) == 1
    metadata["compressed_size"] = len(altered)
    metadata["compressed_sha256"] = hashlib.sha256(altered).hexdigest()
    metadata["chunks"][0]["compressed_size"] = len(altered)
    metadata["chunks"][0]["compressed_sha256"] = hashlib.sha256(altered).hexdigest()
    raw = canonical_json_bytes(env)
    metadata_path.write_bytes(raw)
    with pytest.raises((BettongError, ValueError, OSError)):
        replay(kit_case, hashlib.sha256(raw).hexdigest())


def test_existing_damaged_destination_never_replaced_on_retry(kit_case):
    export(kit_case)
    path = kit_case[4] / "results.jsonl.z"
    path.write_bytes(b"damaged")
    with pytest.raises((BettongError, ValueError, OSError)):
        export(kit_case)
    assert path.read_bytes() == b"damaged"


def test_oversized_budget_refused_before_reservation(kit_case, monkeypatch):
    import bettong.population_compressed as compressed

    monkeypatch.setattr(compressed, "_budget", lambda sizes: compressed.MAX_BYTES)
    calls = []
    with pytest.raises((BettongError, ValueError, OSError)):
        export(kit_case, reserve=calls.append)
    assert calls == [] and not kit_case[4].exists()


def test_added_directory_during_final_chunk_verify_refused(kit_case, monkeypatch):
    import bettong.population_compressed as compressed

    envelope = export(kit_case)
    real_recheck = compressed._recheck
    real_verify = compressed.ChunkReader.verify
    after_recount = []
    injected = []

    def recheck(*args, **kwargs):
        event = real_recheck(*args, **kwargs)
        after_recount.append(True)
        return event

    def verify(reader):
        result = real_verify(reader)
        if after_recount and not injected:
            (kit_case[4] / "unexpected-directory").mkdir()
            injected.append(True)
        return result

    monkeypatch.setattr(compressed, "_recheck", recheck)
    monkeypatch.setattr(compressed.ChunkReader, "verify", verify)
    with pytest.raises((BettongError, ValueError, OSError)):
        replay(kit_case, envelope)
    assert injected == [True]


def test_valid_result_line_above_eight_mib_matches_plain_replay(tmp_path):
    import hashlib
    import os

    from test_population_check import VERIFIER

    from bettong.population import Projection, Search
    from bettong.population_check import recheck
    from bettong.population_replay import replay_projection
    from bettong.population_run import run_search
    from bettong.population_transfer import export_projection

    tmp_path.chmod(0o700)
    target = b"0\tt\ts\t1\t2\n"
    candidates = b"".join(f"0\t{i:05d}{'x' * 123}\tu\t1\t2\n".encode() for i in range(65536))
    paths = []
    for i, data in enumerate((target, target, candidates, candidates)):
        path = tmp_path / f"input{i}"
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
        paths.append(path)

    def projection(data, count):
        return Projection(hashlib.sha256(data).hexdigest(), len(data), count)

    spec = Search("a" * 64, projection(target, 1), projection(candidates, 65536), 2, (0,), 20 * 1024 * 1024)
    root = tmp_path / "run"
    target_paths, candidate_paths = tuple(paths[:2]), tuple(paths[2:])
    head = run_search(spec, "widget-study", OPERATOR, root, target_paths, candidate_paths)
    assert (root / "results.jsonl").stat().st_size > 8 * 1024 * 1024
    verification = tmp_path / "verification.jsonl"
    event = recheck(spec, root, target_paths, candidate_paths, "widget-study", head, VERIFIER, verification)
    files = {name: root / name for name in ("contract.json", "history.jsonl", "result.json", "results.jsonl")}
    files.update(
        dict(zip(("target-a.tsv", "target-b.tsv", "candidate-a.tsv", "candidate-b.tsv"), paths, strict=True))
    )
    files["verification.jsonl"] = verification
    scratch = tmp_path / "scratch"
    scratch.mkdir(mode=0o700)
    deadline = time.monotonic() + 60
    trusted = projection_digest(files, deadline=deadline)
    plain = tmp_path / "plain"
    export_projection(files, plain, trusted=trusted, deadline=deadline, reserve=lambda _: None)
    compressed = tmp_path / "compressed"
    envelope = export_compressed(
        files, compressed, trusted=trusted, deadline=deadline, reserve=lambda _: None
    )
    result_plain = replay_projection(
        spec, plain, "widget-study", head, event["hash"], scratch, expected_operator=OPERATOR
    )
    result_compressed = replay_compressed(
        spec,
        compressed,
        "widget-study",
        head,
        event["hash"],
        scratch,
        envelope_digest=envelope,
        deadline=deadline,
        reserve=lambda _: None,
        expected_operator=OPERATOR,
    )
    assert result_plain == result_compressed == event


def test_unexpected_entry_stops_directory_scan(monkeypatch, tmp_path):
    from contextlib import contextmanager
    from types import SimpleNamespace

    import bettong.population_compressed as transport

    def entries():
        yield SimpleNamespace(name="unexpected")
        pytest.fail("continued scanning after a forbidden entry")

    @contextmanager
    def scan(path):
        yield entries()

    with monkeypatch.context() as patch:
        patch.setattr(transport.os, "scandir", scan)
        with pytest.raises(BettongError):
            transport._names(tmp_path)


@pytest.mark.parametrize("operation", ["retry", "replay"])
def test_deadline_includes_final_sync_and_cleanup(kit_case, monkeypatch, operation):
    import bettong.population_compressed as transport

    envelope = export(kit_case)
    elapsed = time.monotonic() + 60
    if operation == "retry":
        sync = transport.sync_directory

        def slow_sync(path):
            sync(path)
            monkeypatch.setattr(time, "monotonic", lambda: elapsed)

        monkeypatch.setattr(transport, "sync_directory", slow_sync)
    else:
        cleanup = transport.tempfile.TemporaryDirectory.cleanup

        def slow_cleanup(self):
            cleanup(self)
            monkeypatch.setattr(time, "monotonic", lambda: elapsed)

        monkeypatch.setattr(transport.tempfile.TemporaryDirectory, "cleanup", slow_cleanup)
    with pytest.raises((BettongError, ValueError, TimeoutError)):
        if operation == "retry":
            export(kit_case)
        else:
            replay(kit_case, envelope)
    assert time.monotonic() == elapsed
