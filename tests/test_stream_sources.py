"""Synthetic source manifests must preserve every independently frozen binding."""

import copy
import hashlib
import time

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from bettong import stream_delta, stream_sources
from bettong.canonical import digest_of
from bettong.errors import BettongError
from bettong.store import Store


def sha(data):
    return hashlib.sha256(data).hexdigest()


@pytest.fixture
def manifests():
    def inventory(daily, hourly):
        return {
            "schema": "bettong.hourly-inventory/1",
            "units": 100,
            "rows": 2400,
            "parts": [
                {
                    "part": "p000001",
                    "first": "S0000001/2023-01-01",
                    "last": "S0000100/2023-01-01",
                    "units": 100,
                    "rows": 2400,
                    "frame": "f" * 64,
                    "daily": {"id": "daily-file", "sha256": daily},
                    "hourly": {"id": "hourly-files", "sha256": hourly},
                }
            ],
        }

    original, corrected = inventory("1" * 64, "2" * 64), inventory("3" * 64, "4" * 64)
    selection = {
        "schema": "bettong.changed-sites/1",
        "seed": 0xC011EC7,
        "original": digest_of(original),
        "corrected": digest_of(corrected),
        "parts": [{"part": "p000001", "count": 1, "sha256": "5" * 64}],
    }
    delta = {
        "schema": "bettong.synthetic-sources/1",
        "original": digest_of(original),
        "corrected": digest_of(corrected),
        "selection": digest_of(selection),
        "parts": [
            {
                "part": "p000001",
                "daily": {"patch": "6" * 64, "size": 4097},
                "hourly": {"patch": "7" * 64, "size": 8192},
            }
        ],
    }
    return original, corrected, selection, delta


def test_describe_binds_every_field_and_budget(manifests):
    original, corrected, selection, delta = manifests
    sources = stream_sources.describe(*manifests)
    daily, hourly = sources["3" * 64], sources["4" * 64]
    assert set(sources) == {"3" * 64, "4" * 64}
    assert (
        daily.table,
        daily.part,
        daily.units,
        daily.base,
        daily.target,
        daily.patch,
        daily.size,
        daily.selected,
    ) == ("daily", "p000001", 100, "1" * 64, "3" * 64, "6" * 64, 4097, None)
    assert (hourly.table, hourly.base, hourly.target, hourly.patch, hourly.size, hourly.selected) == (
        "hourly",
        "2" * 64,
        "4" * 64,
        "7" * 64,
        8192,
        "5" * 64,
    )
    assert daily.budget() == 8192 + 65536 + 32 * 1024 * 1024
    assert hourly.budget() == 8192 + 65536 + 32 * 1024 * 1024


@pytest.mark.parametrize(
    "fault",
    [
        "schema",
        "seed",
        "selection_count",
        "selection_part",
        "selection_sha",
        "selection_extra",
        "original_binding",
        "corrected_binding",
        "selection_binding",
        "delta_extra",
        "missing_part",
        "extra_part",
        "order",
        "frame",
        "first",
        "last",
        "rows",
        "units",
        "id",
        "same_source",
        "duplicate_target",
        "same_patch",
        "bad_patch",
        "size_zero",
        "size_bool",
        "size_huge",
        "part_name",
    ],
)
def test_describe_refuses_substitutions_even_with_rebound_outer_digests(manifests, fault):
    original, corrected, selection, delta = copy.deepcopy(manifests)
    a, b, s, d = original["parts"][0], corrected["parts"][0], selection["parts"][0], delta["parts"][0]
    if fault == "schema":
        delta["schema"] = "other"
    elif fault == "seed":
        selection["seed"] = 0
    elif fault == "selection_count":
        s["count"] = 0
    elif fault == "selection_part":
        s["part"] = "p000002"
    elif fault == "selection_sha":
        s["sha256"] = "bad"
    elif fault == "selection_extra":
        s["extra"] = True
    elif fault == "delta_extra":
        d["extra"] = True
    elif fault == "missing_part":
        delta["parts"] = []
    elif fault == "extra_part":
        delta["parts"].append(copy.deepcopy(d))
    elif fault == "order":
        d["part"] = "p000002"
    elif fault in ("frame", "first", "last", "rows", "units"):
        b[fault] = {"frame": "a" * 64, "first": "bad", "last": "bad", "rows": 2399, "units": 101}[fault]
    elif fault == "id":
        b["daily"]["id"] = "different"
    elif fault == "same_source":
        b["daily"]["sha256"] = a["daily"]["sha256"]
    elif fault == "duplicate_target":
        b["hourly"]["sha256"] = b["daily"]["sha256"]
    elif fault == "same_patch":
        d["hourly"]["patch"] = d["daily"]["patch"]
    elif fault == "bad_patch":
        d["hourly"]["patch"] = "INVALID"
    elif fault == "size_zero":
        d["daily"]["size"] = 0
    elif fault == "size_bool":
        d["daily"]["size"] = True
    elif fault == "size_huge":
        d["daily"]["size"] = 200_000_000
    elif fault == "part_name":
        a["part"] = b["part"] = s["part"] = d["part"] = "../bad"
    selection["original"], selection["corrected"] = digest_of(original), digest_of(corrected)
    delta["original"], delta["corrected"], delta["selection"] = (
        digest_of(original),
        digest_of(corrected),
        digest_of(selection),
    )
    if fault == "original_binding":
        delta["original"] = "0" * 64
    elif fault == "corrected_binding":
        delta["corrected"] = "0" * 64
    elif fault == "selection_binding":
        delta["selection"] = "0" * 64
    with pytest.raises((BettongError, ValueError)):
        stream_sources.describe(original, corrected, selection, delta)


@pytest.fixture
def actual(tmp_path, manifests):
    original, corrected, selection, delta = copy.deepcopy(manifests)
    units = [f"S{i:07}/2023-01-01" for i in range(1, 101)]
    files = {}
    for version in ("old", "new"):
        values = ["1.0"] * 2400
        if version == "new":
            values[0] = "1.1"
        columns = {
            "unit": [u for u in units for _ in range(24)],
            "hour": [f"{h:02}" for _ in units for h in range(24)],
            "value": values,
            "flag": ["V"] * 2400,
        }
        schema = pa.schema(
            [pa.field(name, pa.string(), nullable=False) for name in columns],
            metadata={b"step0": b'{"mode":"normal"}'},
        )
        table = pa.Table.from_arrays([pa.array(x, type=pa.string()) for x in columns.values()], schema=schema)
        path = tmp_path / f"{version}.parquet"
        pq.write_table(table, path, compression="zstd", row_group_size=240000)
        files[version] = path
    base, target = (sha(files[v].read_bytes()) for v in ("old", "new"))
    patch = stream_delta.encode(
        files["old"],
        files["new"],
        table="hourly",
        part="p000001",
        base_sha=base,
        target_sha=target,
        units=100,
        deadline=time.monotonic() + 60,
    )
    original["parts"][0]["hourly"]["sha256"] = base
    corrected["parts"][0]["hourly"]["sha256"] = target
    selection["parts"][0]["sha256"] = sha(b"bettong.changed-sites/1\n" + units[0].encode() + b"\n")
    selection["original"], selection["corrected"] = digest_of(original), digest_of(corrected)
    delta["original"], delta["corrected"], delta["selection"] = (
        digest_of(original),
        digest_of(corrected),
        digest_of(selection),
    )
    delta["parts"][0]["hourly"] = {"patch": sha(patch), "size": files["new"].stat().st_size}
    source = stream_sources.describe(original, corrected, selection, delta)[target]
    with Store(tmp_path / "store") as store:
        assert store.ingest_file(files["old"]) == base
        assert store.put_asset(__import__("json").loads(patch)) == sha(patch)
        yield source, store, files, patch, tmp_path


def test_check_and_stage_actual_store_bytes(actual):
    source, store, files, patch, root = actual
    deadline = time.monotonic() + 60
    source.check(store, deadline)
    reserved = []
    output = root / "staged.parquet"
    source.stage(store, output, deadline, reserved.append)
    assert output.read_bytes() == files["new"].read_bytes()
    assert len(reserved) == 1 and 0 < reserved[0] <= source.budget()


@pytest.mark.parametrize(
    "fault", ["missing_base", "changed_base", "missing_patch", "changed_patch", "deadline", "reservation"]
)
def test_stage_rejects_missing_changed_or_unavailable_inputs(actual, fault):
    source, store, files, patch, root = actual
    if fault in ("missing_base", "changed_base"):
        path = store.raw_path(source.base)
    elif fault in ("missing_patch", "changed_patch"):
        path = store.root / "assets" / f"{source.patch}.json"
    if fault.startswith("missing"):
        path.unlink()
    elif fault.startswith("changed"):
        path.write_bytes(b"corrupted")

    def reserve(size):
        if fault == "reservation":
            raise OSError("full")

    output = root / "staged.parquet"
    with pytest.raises((BettongError, ValueError, OSError)):
        source.stage(store, output, 0 if fault == "deadline" else time.monotonic() + 60, reserve)
    assert not output.exists()


def test_post_stage_check_detects_patch_changed_during_reconstruction(actual, monkeypatch):
    source, store, files, patch, root = actual
    real = stream_delta.reconstruct

    def mutate(*args, **kwargs):
        real(*args, **kwargs)
        (store.root / "assets" / f"{source.patch}.json").write_bytes(b"substituted")

    monkeypatch.setattr(stream_delta, "reconstruct", mutate)
    with pytest.raises((BettongError, ValueError, OSError)):
        source.stage(store, root / "staged.parquet", time.monotonic() + 60, lambda size: None)


def test_reconstruction_must_reserve_once_within_budget(actual, monkeypatch):
    source, store, files, patch, root = actual

    def overreserve(*args, **kwargs):
        kwargs["reserve"](source.budget() + 1)

    monkeypatch.setattr(stream_delta, "reconstruct", overreserve)
    charged = []
    with pytest.raises(BettongError):
        source.stage(store, root / "staged.parquet", time.monotonic() + 60, charged.append)
    assert not charged
