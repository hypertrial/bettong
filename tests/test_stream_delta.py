"""Sparse delta preserves the exact pinned Parquet bytes and refuses substitution."""

import hashlib
import json
import time

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from bettong import stream_delta
from bettong.errors import BettongError


def sha(data):
    return hashlib.sha256(data).hexdigest()


@pytest.fixture
def generated(tmp_path):
    units = [f"S{i:07}/2023-01-01" for i in range(1, 101)]
    for side in ("old", "new"):
        folder = tmp_path / side
        folder.mkdir()
        daily = {"unit": units, "mean": ["1.0"] * 100, "max": ["2.0"] * 100}
        values = ["1.0"] * 2400
        if side == "new":
            values[0] = "1.1"
        hourly = {
            "unit": [u for u in units for _ in range(24)],
            "hour": [f"{i:02}" for _ in units for i in range(24)],
            "value": values,
            "flag": ["V"] * 2400,
        }
        for name, cols in (("daily", daily), ("hourly", hourly)):
            schema = pa.schema(
                [pa.field(k, pa.string(), nullable=False) for k in cols],
                metadata={b"step0": (b'{"corrected":true}' if side == "new" else b'{"corrected":false}')},
            )
            table = pa.Table.from_arrays(
                [pa.array(v, type=pa.string()) for v in cols.values()], schema=schema
            )
            pq.write_table(
                table,
                folder / f"{name}.parquet",
                compression="zstd",
                row_group_size=240000 if name == "hourly" else None,
            )
    return tmp_path


def args(root, kind):
    old = root / "old" / f"{kind}.parquet"
    new = root / "new" / f"{kind}.parquet"
    return (
        old,
        new,
        {
            "table": kind,
            "part": "p000001",
            "base_sha": sha(old.read_bytes()),
            "target_sha": sha(new.read_bytes()),
            "units": 100,
            "deadline": time.monotonic() + 60,
        },
    )


def encode(root, kind):
    old, new, options = args(root, kind)
    return stream_delta.encode(old, new, **options), old, options


def restore(root, patch, old, options, **override):
    output = root / "result.parquet"
    call = {**options, "trusted_patch": sha(patch), "reserve": lambda size: None, **override}
    stream_delta.reconstruct(old, patch, output, **call)
    return output


@pytest.mark.parametrize("kind", ["daily", "hourly"])
def test_exact_byte_roundtrip(generated, kind):
    patch, old, options = encode(generated, kind)
    output = restore(generated, patch, old, options)
    assert output.read_bytes() == (generated / "new" / f"{kind}.parquet").read_bytes()


@pytest.mark.parametrize(
    "fault",
    [
        "base",
        "target",
        "kind",
        "part",
        "units",
        "deadline",
        "patch_hash",
        "patch_bytes",
        "existing",
        "reserve",
    ],
)
def test_reconstruction_refuses_invalid_bindings_and_write_failures(generated, fault):
    patch, old, options = encode(generated, "hourly")
    overrides = {}
    if fault == "base":
        overrides["base_sha"] = "0" * 64
    elif fault == "target":
        overrides["target_sha"] = "0" * 64
    elif fault == "kind":
        overrides["table"] = "daily"
    elif fault == "part":
        overrides["part"] = "p000002"
    elif fault == "units":
        overrides["units"] = 99
    elif fault == "deadline":
        overrides["deadline"] = 0
    elif fault == "patch_hash":
        overrides["trusted_patch"] = "0" * 64
    elif fault == "patch_bytes":
        patch = patch[:-1] + bytes([patch[-1] ^ 1])
    elif fault == "existing":
        (generated / "result.parquet").write_bytes(b"preserve")
    else:

        def refuse(size):
            raise OSError("reservation denied")

        overrides["reserve"] = refuse
    with pytest.raises((BettongError, ValueError, OSError, pa.ArrowException)):
        restore(generated, patch, old, options, **overrides)
    if fault == "existing":
        assert (generated / "result.parquet").read_bytes() == b"preserve"


@pytest.mark.parametrize("fault", ["wrong_hour", "flag", "daily", "extra_change", "precision", "reordered"])
def test_encoding_rejects_non_correction_even_with_rebound_target(generated, fault):
    kind = "daily" if fault == "daily" else "hourly"
    old, new, options = args(generated, kind)
    original = pq.read_table(old)
    cols = original.to_pydict()
    if fault == "wrong_hour":
        cols["value"][1] = "1.1"
    elif fault == "flag":
        cols["flag"][0] = "X"
    elif fault == "daily":
        cols["mean"][0] = "100.0"
    elif fault == "extra_change":
        eligible = [i for i in range(0, 2400, 24) if cols["value"][i] not in ("", "-999")]
        for i in eligible[:2]:
            whole, tenth = map(int, cols["value"][i].split("."))
            count = whole * 10 + tenth + 1
            cols["value"][i] = f"{count // 10}.{count % 10}"
    elif fault == "precision":
        cols["value"][0] = "1.00"
    else:
        for col in cols.values():
            col[0], col[1] = col[1], col[0]
    changed = pa.Table.from_arrays(
        [pa.array(cols[field.name], type=pa.string()) for field in original.schema], schema=original.schema
    )
    pq.write_table(changed, new, compression="zstd", row_group_size=240000 if kind == "hourly" else None)
    options["target_sha"] = sha(new.read_bytes())
    with pytest.raises((BettongError, ValueError, OSError, pa.ArrowException)):
        stream_delta.encode(old, new, **options)


def test_rebound_patch_with_substituted_edit_is_refused(generated):
    patch, old, options = encode(generated, "hourly")
    payload = json.loads(patch)
    payload["edits"][0][0] = 1
    altered = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    with pytest.raises((BettongError, ValueError, OSError, pa.ArrowException)):
        restore(generated, altered, old, options)


def test_reservation_rounds_up_and_precedes_scratch(generated):
    patch, old, options = encode(generated, "hourly")
    calls = []

    def reserve(size):
        assert not list(generated.glob(".bettong-delta-*"))
        assert not (generated / "result.parquet").exists()
        calls.append(size)

    restore(generated, patch, old, options, reserve=reserve)
    target_size = (generated / "new" / "hourly.parquet").stat().st_size
    assert calls == [((target_size + 4095) // 4096) * 4096 + 65536 + (32 << 20)]


def test_reservation_failure_leaves_no_scratch(generated):
    patch, old, options = encode(generated, "hourly")

    def refuse(size):
        raise OSError("full")

    with pytest.raises(OSError):
        restore(generated, patch, old, options, reserve=refuse)
    assert not list(generated.glob(".bettong-delta-*"))
    assert not (generated / "result.parquet").exists()


def test_parent_mode_change_is_refused_and_scratch_removed(generated, monkeypatch):
    patch, old, options = encode(generated, "hourly")
    real_check = stream_delta._check_parent

    def change_mode(path, fd, identity):
        generated.chmod(0o755)
        return real_check(path, fd, identity)

    monkeypatch.setattr(stream_delta, "_check_parent", change_mode)
    try:
        with pytest.raises(BettongError):
            restore(generated, patch, old, options)
        assert not (generated / "result.parquet").exists()
        assert not list(generated.glob(".bettong-delta-*"))
    finally:
        generated.chmod(0o700)


def test_parent_swap_is_refused(generated, monkeypatch):
    patch, old, options = encode(generated, "hourly")
    dest = generated / "destination"
    dest.mkdir(mode=0o700)
    moved = generated / "moved"
    real_check = stream_delta._check_parent

    def swap(path, fd, identity):
        dest.rename(moved)
        dest.mkdir(mode=0o700)
        return real_check(path, fd, identity)

    monkeypatch.setattr(stream_delta, "_check_parent", swap)
    with pytest.raises(BettongError):
        stream_delta.reconstruct(
            old, patch, dest / "result", trusted_patch=sha(patch), reserve=lambda n: None, **options
        )
    assert not (dest / "result").exists()
    assert not list(moved.glob(".bettong-delta-*"))


def test_rename_collision_preserves_competing_destination(generated, monkeypatch):
    patch, old, options = encode(generated, "hourly")
    real_rename = stream_delta._rename_exclusive

    def collide(parent, source, target):
        (generated / target).write_bytes(b"competitor")
        real_rename(parent, source, target)

    monkeypatch.setattr(stream_delta, "_rename_exclusive", collide)
    with pytest.raises(OSError):
        restore(generated, patch, old, options)
    assert (generated / "result.parquet").read_bytes() == b"competitor"
    assert not list(generated.glob(".bettong-delta-*"))


def test_replaced_stage_is_not_deleted_during_cleanup(generated, monkeypatch):
    patch, old, options = encode(generated, "hourly")
    real_check = stream_delta._check_parent

    def replace_stage(path, fd, identity):
        stage = next(generated.glob(".bettong-delta-*"))
        stage.unlink()
        stage.write_bytes(b"foreign inode")
        real_check(path, fd, identity)

    monkeypatch.setattr(stream_delta, "_check_parent", replace_stage)
    with pytest.raises(BettongError):
        restore(generated, patch, old, options)
    assert next(generated.glob(".bettong-delta-*")).read_bytes() == b"foreign inode"
    assert not (generated / "result.parquet").exists()


def test_changed_final_bytes_are_refused(generated, monkeypatch):
    patch, old, options = encode(generated, "hourly")
    real_rename = stream_delta._rename_exclusive

    def corrupt(parent, source, target):
        real_rename(parent, source, target)
        path = generated / target
        data = bytearray(path.read_bytes())
        data[0] ^= 1
        path.write_bytes(data)

    monkeypatch.setattr(stream_delta, "_rename_exclusive", corrupt)
    with pytest.raises(BettongError):
        restore(generated, patch, old, options)
    assert not list(generated.glob(".bettong-delta-*"))
    assert not (generated / "result.parquet").exists()
    monkeypatch.undo()
    assert (
        restore(generated, patch, old, options).read_bytes()
        == (generated / "new/hourly.parquet").read_bytes()
    )


def test_deadline_expired_during_reservation_prevents_scratch(generated, monkeypatch):
    patch, old, options = encode(generated, "hourly")

    def expire(size):
        monkeypatch.setattr(stream_delta.time, "monotonic", lambda: options["deadline"])

    with pytest.raises(BettongError):
        restore(generated, patch, old, options, reserve=expire)
    assert not list(generated.glob(".bettong-delta-*"))
    assert not (generated / "result.parquet").exists()


def test_changed_stage_bytes_are_refused(generated, monkeypatch):
    patch, old, options = encode(generated, "hourly")
    real_check = stream_delta._check_parent
    changed = False

    def corrupt(path, fd, identity):
        nonlocal changed
        if not changed:
            stage = next(generated.glob(".bettong-delta-*"))
            data = bytearray(stage.read_bytes())
            data[0] ^= 1
            stage.write_bytes(data)
            changed = True
        real_check(path, fd, identity)

    monkeypatch.setattr(stream_delta, "_check_parent", corrupt)
    with pytest.raises(BettongError):
        restore(generated, patch, old, options)
    assert not list(generated.glob(".bettong-delta-*"))
    assert not (generated / "result.parquet").exists()
    monkeypatch.undo()
    assert (
        restore(generated, patch, old, options).read_bytes()
        == (generated / "new/hourly.parquet").read_bytes()
    )


def test_final_substitution_is_refused_without_removing_other_inode(generated, monkeypatch):
    patch, old, options = encode(generated, "hourly")
    real_rename = stream_delta._rename_exclusive

    def substitute(parent, source, target):
        real_rename(parent, source, target)
        path = generated / target
        path.unlink()
        path.write_bytes(b"other file")

    monkeypatch.setattr(stream_delta, "_rename_exclusive", substitute)
    with pytest.raises(BettongError):
        restore(generated, patch, old, options)
    assert (generated / "result.parquet").read_bytes() == b"other file"


def test_hourly_roundtrip_across_real_row_group_boundary(tmp_path):
    units = [f"S{i:07}/2023-01-01" for i in range(1, 10101)]
    unit_column = [unit for unit in units for _ in range(24)]
    hour_column = [f"{hour:02}" for _ in units for hour in range(24)]
    for side in ("old", "new"):
        schema = pa.schema(
            [pa.field(name, pa.string(), nullable=False) for name in ("unit", "hour", "value", "flag")],
            metadata={b"step0": (b'{"corrected":true}' if side == "new" else b'{"corrected":false}')},
        )
        folder = tmp_path / side
        folder.mkdir()
        values = ["1.0"] * len(unit_column)
        if side == "new":
            for ordinal in (0, 1, 2, 9998, 9999, 10000, 10001, 10099):
                values[ordinal * 24] = "1.1"
        columns = (unit_column, hour_column, values, ["V"] * len(unit_column))
        data = pa.Table.from_arrays([pa.array(col, type=pa.string()) for col in columns], schema=schema)
        pq.write_table(data, folder / "hourly.parquet", compression="zstd", row_group_size=240000)
    old, new, options = args(tmp_path, "hourly")
    options["units"] = 10100
    patch = stream_delta.encode(old, new, **options)
    assert json.loads(patch)["edits"] == [[i, "1.1"] for i in (0, 1, 2, 9998, 9999, 10000, 10001, 10099)]
    assert restore(tmp_path, patch, old, options).read_bytes() == new.read_bytes()


def test_independent_ordered_selection_required_before_reserving(generated):
    patch, old, options = encode(generated, "hourly")
    calls = []
    prefix = b"bettong.changed-sites/1\n"
    wrong = sha(prefix + b"S0000002/2023-01-01\n")
    with pytest.raises(BettongError):
        restore(generated, patch, old, options, selected_sha=wrong, reserve=calls.append)
    assert not calls
    good = sha(prefix + b"S0000001/2023-01-01\n")
    output = restore(generated, patch, old, options, selected_sha=good)
    assert output.read_bytes() == (generated / "new" / "hourly.parquet").read_bytes()


def test_selection_cannot_approve_fewer_than_one_percent(generated):
    old, _, options = args(generated, "hourly")
    options["target_sha"] = options["base_sha"]
    patch = stream_delta.encode(old, old, **options)
    with pytest.raises(BettongError):
        restore(generated, patch, old, options, selected_sha=sha(b"bettong.changed-sites/1\n"))


@pytest.mark.parametrize("call", [1, 2, 3, 4, 5])
def test_overallocation_during_publication_aborts_and_allows_retry(generated, monkeypatch, call):
    import stat

    patch, old, options = encode(generated, "hourly")
    blocks = stream_delta.stream_transfer._blocks
    seen = 0

    def excessive(info):
        nonlocal seen
        if stat.S_ISREG(info.st_mode):
            seen += 1
            if seen == call:
                return 200_000_000
        return blocks(info)

    monkeypatch.setattr(stream_delta.stream_transfer, "_blocks", excessive)
    with pytest.raises(BettongError):
        restore(generated, patch, old, options)
    assert seen == call and not list(generated.glob(".bettong-delta-*"))
    assert not (generated / "result.parquet").exists()
    assert (
        restore(generated, patch, old, options).read_bytes()
        == (generated / "new/hourly.parquet").read_bytes()
    )


def test_interrupted_rename_is_retryable(generated, monkeypatch):
    patch, old, options = encode(generated, "hourly")
    real = stream_delta._rename_exclusive

    def interrupted(*args):
        real(*args)
        raise KeyboardInterrupt

    with monkeypatch.context() as context:
        context.setattr(stream_delta, "_rename_exclusive", interrupted)
        with pytest.raises(KeyboardInterrupt):
            restore(generated, patch, old, options)
    assert not (generated / "result.parquet").exists()
    assert not list(generated.glob(".bettong-delta-*"))
    assert (
        restore(generated, patch, old, options).read_bytes()
        == (generated / "new/hourly.parquet").read_bytes()
    )


@pytest.mark.parametrize("ordinals", [[True], [0.0], ["0"], [-1], [100], [0, 0], [1, 0]])
def test_reconstruction_rejects_invalid_edit_ordinals(generated, ordinals):
    patch, old, options = encode(generated, "hourly")
    payload = json.loads(patch)
    payload["edits"] = [[i, "1.1"] for i in ordinals]
    # Expand the allowance to test ordering validation rather than only its count limit.
    if len(ordinals) > 1:
        options["units"] = payload["units"] = 200
    altered = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    with pytest.raises(BettongError) as error:
        restore(generated, altered, old, options)
    assert error.value.code == "stream_mismatch"
    assert not (generated / "result.parquet").exists()
