"""Trust-boundary tests for streaming part commitments and file inventories."""

import copy
import hashlib
import json
import os
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

import bettong.stream as stream
from bettong.canonical import digest_of
from bettong.engine import Engine
from bettong.errors import PolicyDeniedError, ValidationError


@pytest.fixture
def boundary(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    part = stream.Part("a" * 64, "p01", "hourly", 1, 24, "a", "a", "b" * 64, "c" * 64)
    sources = {"daily": part.daily, "hourly": part.hourly}
    roots = {"frame": "d" * 64, "daily": "e" * 64, "hourly": "f" * 64}
    readers = []
    for name in ("first", "second"):
        directory = tmp_path / name
        directory.mkdir(mode=0o700)
        for table in ("frame", "daily", "hourly"):
            (directory / f"{table}.parquet").write_bytes(f"{table} data".encode())
        readers.append(stream.ReaderOutput(directory, sources.copy()))
    engine = Engine(Path("/engine"), "test", "1" * 64)
    monkeypatch.setattr(stream, "installed_proof", lambda _engine: None)
    state = SimpleNamespace(calls=0, change_reply=None, during_run=None)
    decision_bytes = b"a\tdaily-max\tSAT\n"

    def fake_run(_engine: Engine, stage: Path, request: bytes, _deadline: float) -> dict:
        state.calls += 1
        body = json.loads(request)
        (stage / "request.json").write_bytes(request)
        (stage / "response.json").write_bytes(b"{}")
        if body["operation"] == "decide":
            (stage / "decisions.tsv").write_bytes(decision_bytes)
        if state.during_run:
            state.during_run()
        reply = {
            "schema": "bettong.stream-reply/1",
            "request_sha256": hashlib.sha256(request).hexdigest(),
            "plan": part.plan,
            "roots": roots.copy(),
            "units": 1,
            "rows": 24,
            "pairs": 2,
            "largest": 24,
            "decisions": None,
            "decision_sha256": None,
            "counts": {},
        }
        if body["operation"] != "compare":
            reply.update(
                decisions="9" * 64,
                decision_sha256=hashlib.sha256(decision_bytes).hexdigest(),
                counts={"daily-max/SAT/": 1, "daily-mean/SAT/": 1},
            )
        if state.change_reply:
            state.change_reply(reply)
        return reply

    monkeypatch.setattr(stream, "_run", fake_run)

    def execute(name: str, **kwargs: object) -> dict:
        work = tmp_path / name
        work.mkdir(mode=0o700)
        return stream.execute_part(engine, part, readers[0], work, deadline=time.monotonic() + 30, **kwargs)

    agreement = stream._agreement(part, roots, 24)
    agreement["digest"] = digest_of(agreement)
    return SimpleNamespace(
        part=part,
        sources=sources,
        roots=roots,
        readers=readers,
        state=state,
        execute=execute,
        agreement=agreement,
        temp=tmp_path,
        decision_bytes=decision_bytes,
    )


def assert_refused(call: object, code: str = "stream_mismatch") -> None:
    with pytest.raises(ValidationError) as error:
        call()
    assert error.value.code == code


def test_compare_decide_and_replay_bind_result_and_bytes(boundary: SimpleNamespace) -> None:
    agreement = boundary.execute("compare", second=boundary.readers[1])
    assert agreement == boundary.agreement
    result = boundary.execute("decide", agreement=agreement)
    saved = boundary.temp / "decide" / "decisions.tsv"
    assert saved.read_bytes() == boundary.decision_bytes
    assert saved.stat().st_mode & 0o777 == 0o400
    assert result["roots"] == agreement["roots"]
    replay = boundary.execute("replay", agreement=agreement, replay=(saved, result["digest"]))
    assert replay == result
    assert not (boundary.temp / "replay" / "decisions.tsv").exists()
    assert boundary.state.calls == 3


def test_source_disagreement_fails_before_engine(boundary: SimpleNamespace) -> None:
    second = boundary.readers[1]
    second.sources["hourly"] = "0" * 64
    assert_refused(lambda: boundary.execute("compare", second=second))
    assert boundary.state.calls == 0


@pytest.mark.parametrize("change", ["digest", "plan", "sources", "roots", "largest", "extra", "missing"])
def test_stale_or_forged_agreement_fails_before_engine(boundary: SimpleNamespace, change: str) -> None:
    agreement = copy.deepcopy(boundary.agreement)
    if change == "digest":
        agreement["digest"] = "0" * 64
    elif change == "plan":
        agreement["plan"] = "0" * 64
    elif change == "sources":
        agreement["sources"]["daily"] = "0" * 64
    elif change == "roots":
        agreement["roots"]["frame"] = "0" * 64
    elif change == "largest":
        agreement["largest"] = 23
    elif change == "extra":
        agreement["extra"] = True
    else:
        del agreement["pairs"]
    assert_refused(lambda: boundary.execute("decide", agreement=agreement))
    assert boundary.state.calls == 0


@pytest.mark.parametrize(
    "damage",
    [
        "schema",
        "request",
        "plan",
        "roots",
        "units_bool",
        "rows",
        "pairs",
        "largest",
        "extra",
        "missing",
        "decision_digest",
        "logical_digest",
        "counts_missing",
        "counts_zero",
        "counts_reason",
        "counts_bool",
    ],
)
def test_malformed_result_receipts_are_refused_without_publishing(
    boundary: SimpleNamespace, damage: str
) -> None:
    def mutate(reply: dict) -> None:
        if damage == "schema":
            reply["schema"] = "bettong.stream-reply/2"
        elif damage == "request":
            reply["request_sha256"] = "0" * 64
        elif damage == "plan":
            reply["plan"] = "0" * 64
        elif damage == "roots":
            reply["roots"]["frame"] = "0" * 64
        elif damage == "units_bool":
            reply["units"] = True
        elif damage == "rows":
            reply["rows"] = 23
        elif damage == "pairs":
            reply["pairs"] = 1
        elif damage == "largest":
            reply["largest"] = 23
        elif damage == "extra":
            reply["extra"] = 1
        elif damage == "missing":
            del reply["rows"]
        elif damage == "decision_digest":
            reply["decision_sha256"] = "0" * 64
        elif damage == "logical_digest":
            reply["decisions"] = "A" * 64
        elif damage == "counts_missing":
            del reply["counts"]["daily-max/SAT/"]
        elif damage == "counts_zero":
            reply["counts"]["daily-max/SAT/"] = 0
        elif damage == "counts_reason":
            reply["counts"] = {"daily-max/SAT/missing_value": 1, "daily-mean/SAT/": 1}
        else:
            reply["counts"]["daily-max/SAT/"] = True

    boundary.state.change_reply = mutate
    assert_refused(lambda: boundary.execute("decide", agreement=boundary.agreement))
    assert not (boundary.temp / "decide" / "decisions.tsv").exists()


def test_reader_file_changed_during_engine_call_refuses_result(boundary: SimpleNamespace) -> None:
    path = boundary.readers[0].directory / "hourly.parquet"
    boundary.state.during_run = lambda: path.write_bytes(b"tampered")
    assert_refused(lambda: boundary.execute("decide", agreement=boundary.agreement))
    assert boundary.state.calls == 1
    assert not (boundary.temp / "decide" / "decisions.tsv").exists()


@pytest.mark.parametrize("kind", ["symlink", "hardlink"])
def test_reader_file_links_are_refused_before_engine(boundary: SimpleNamespace, kind: str) -> None:
    path = boundary.readers[0].directory / "hourly.parquet"
    other = boundary.temp / "other"
    path.rename(other)
    if kind == "symlink":
        path.symlink_to(other)
        code = "stream_invalid"
    else:
        os.link(other, path)
        code = "stream_mismatch"
    assert_refused(lambda: boundary.execute("compare", second=boundary.readers[1]), code)
    assert boundary.state.calls == 0


def test_replay_rejects_stale_trusted_digest_and_preserves_decisions(boundary: SimpleNamespace) -> None:
    result = boundary.execute("decide", agreement=boundary.agreement)
    saved = boundary.temp / "decide" / "decisions.tsv"
    assert_refused(lambda: boundary.execute("replay", agreement=boundary.agreement, replay=(saved, "0" * 64)))
    assert saved.read_bytes() == boundary.decision_bytes
    assert result["digest"] != "0" * 64
    assert not (boundary.temp / "replay" / "decisions.tsv").exists()


@pytest.mark.parametrize("damage", ["counts", "decisions", "physical_digest"])
def test_compare_receipt_cannot_claim_decisions(boundary: SimpleNamespace, damage: str) -> None:
    def mutate(reply: dict) -> None:
        if damage == "counts":
            reply["counts"] = {"daily-max/SAT/": 1}
        elif damage == "decisions":
            reply["decisions"] = "1" * 64
        else:
            reply["decision_sha256"] = "1" * 64

    boundary.state.change_reply = mutate
    assert_refused(lambda: boundary.execute("compare", second=boundary.readers[1]))


@pytest.mark.parametrize("damage", ["changed", "missing", "symlink"])
def test_replay_refuses_damaged_or_linked_saved_decisions(boundary: SimpleNamespace, damage: str) -> None:
    result = boundary.execute("decide", agreement=boundary.agreement)
    saved = boundary.temp / "decide" / "decisions.tsv"
    saved.chmod(0o600)
    if damage == "changed":
        saved.write_bytes(b"forged")
    elif damage == "missing":
        saved.unlink()
    else:
        moved = boundary.temp / "decide" / "moved.tsv"
        saved.rename(moved)
        saved.symlink_to(moved)
    code = "stream_invalid" if damage in ("missing", "symlink") else "stream_mismatch"
    assert_refused(
        lambda: boundary.execute("replay", agreement=boundary.agreement, replay=(saved, result["digest"])),
        code,
    )
    assert not (boundary.temp / "replay" / "decisions.tsv").exists()


def test_same_reader_directory_cannot_claim_independence(boundary: SimpleNamespace) -> None:
    duplicate = stream.ReaderOutput(boundary.readers[0].directory, boundary.sources.copy())
    assert_refused(lambda: boundary.execute("compare", second=duplicate))
    assert boundary.state.calls == 0


def test_symlinked_reader_directory_is_refused(boundary: SimpleNamespace) -> None:
    alias = boundary.temp / "alias"
    alias.symlink_to(boundary.readers[0].directory, target_is_directory=True)
    linked = stream.ReaderOutput(alias, boundary.sources.copy())
    boundary.readers[0] = linked
    with pytest.raises(PolicyDeniedError) as error:
        boundary.execute("compare", second=boundary.readers[1])
    assert error.value.code == "restricted_source"
    assert boundary.state.calls == 0


@pytest.mark.parametrize(
    "unit", ["S0000001/2023-01-19", "S0000001/2023-01-19-000000000001", "stress/" + "a" * 121, "a/b"]
)
def test_part_accepts_slash_unit_boundaries(unit: str) -> None:
    part = stream.Part("a" * 64, "p01", "series", 1, 0, unit, unit, "b" * 64, "c" * 64)
    assert part.fields()["first"] == unit


@pytest.mark.parametrize("unit", ["/a", "a/", "a/b/c", "../a", "a/..", "a b/c", "a/" + "b" * 127])
def test_part_refuses_unsafe_unit_boundaries(unit: str) -> None:
    part = stream.Part("a" * 64, "p01", "series", 1, 0, unit, unit, "b" * 64, "c" * 64)
    assert_refused(part.fields)


def test_part_refuses_slash_in_part_id() -> None:
    part = stream.Part("a" * 64, "a/b", "series", 1, 0, "a", "a", "b" * 64, "c" * 64)
    assert_refused(part.fields)


def test_singleton_rechecks_proof_after_engine(boundary, monkeypatch):
    proofs = iter([{"checker": "a" * 64}, {"checker": "b" * 64}])
    monkeypatch.setattr(stream, "installed_proof", lambda _: next(proofs))
    with pytest.raises(ValidationError):
        boundary.execute("changed-proof", agreement=boundary.agreement)
    assert boundary.state.calls == 1
    assert not (boundary.temp / "changed-proof" / "decisions.tsv").exists()
