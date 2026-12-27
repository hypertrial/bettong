"""On-demand private editions authenticate the CSV without storing its bytes."""

import hashlib
import time

import pytest

from bettong import stream_delivery
from bettong.canonical import canonical_json_bytes, digest_of
from bettong.errors import BettongError


@pytest.fixture
def example(tmp_path):
    tmp_path.chmod(0o700)
    data = b"claim_id,unit_ref\ndaily-max,a/day\n"
    claim = {
        "csv_delivery": "on-demand-v1",
        "evidence_csv": {"sha256": hashlib.sha256(data).hexdigest(), "bytes": len(data)},
    }
    return tmp_path / "edition", {"claim": claim}, data


def deliver(path, manifest, chunks, reserve=lambda _: None):
    stream_delivery.deliver(path, manifest, chunks, deadline=time.monotonic() + 30, reserve=reserve)


def check(path, manifest):
    stream_delivery.check(path, manifest, deadline=time.monotonic() + 30)


def test_on_demand_authenticates_every_chunk_on_delivery_and_retry(example):
    path, manifest, data = example
    consumed = []

    def chunks():
        for item in (data[:5], data[5:]):
            consumed.append(item)
            yield item

    deliver(path, manifest, chunks())
    assert consumed == [data[:5], data[5:]]
    assert {p.name for p in path.iterdir()} == {"edition.json"}
    assert (path / "edition.json").read_bytes() == canonical_json_bytes(manifest)
    check(path, manifest)
    consumed.clear()
    deliver(path, manifest, chunks())
    assert consumed == [data[:5], data[5:]]
    with pytest.raises((BettongError, OSError)):
        deliver(path, manifest, [data[:-1] + b"x"])
    check(path, manifest)


def test_absent_delivery_key_retains_legacy_layout(example):
    path, manifest, data = example
    del manifest["claim"]["csv_delivery"]
    deliver(path, manifest, [data])
    assert {p.name for p in path.iterdir()} == {"edition.json", "evidence.csv"}
    assert (path / "evidence.csv").read_bytes() == data
    check(path, manifest)


@pytest.mark.parametrize("value", [None, "", "on-demand-v2", False, 0])
def test_unknown_or_explicit_null_mode_refused(example, value):
    path, manifest, data = example
    manifest["claim"]["csv_delivery"] = value
    with pytest.raises((BettongError, OSError)):
        deliver(path, manifest, [data])
    assert not path.exists()


@pytest.mark.parametrize("fault", ["extra_csv", "other_file", "manifest", "missing"])
def test_check_refuses_substitution_or_wrong_layout(example, fault):
    path, manifest, data = example
    deliver(path, manifest, [data])
    if fault == "extra_csv":
        (path / "evidence.csv").write_bytes(data)
    elif fault == "other_file":
        (path / "extra").write_bytes(b"x")
    elif fault == "manifest":
        (path / "edition.json").write_bytes(b"{}")
    else:
        (path / "edition.json").unlink()
    with pytest.raises((BettongError, OSError)):
        check(path, manifest)


def test_legacy_and_on_demand_cannot_be_substituted(example):
    path, manifest, data = example
    deliver(path, manifest, [data])
    legacy = {"claim": {"evidence_csv": dict(manifest["claim"]["evidence_csv"])}}
    with pytest.raises((BettongError, OSError)):
        check(path, legacy)
    with pytest.raises((BettongError, OSError)):
        deliver(path, legacy, [data])
    check(path, manifest)


@pytest.mark.parametrize("fault", ["wrong_hash", "short", "long", "interrupt"])
def test_incomplete_or_substituted_csv_never_publishes(example, fault):
    path, manifest, data = example

    def source():
        yield data[:3]
        if fault == "interrupt":
            raise RuntimeError("interrupted")
        if fault == "wrong_hash":
            yield data[3:-1] + b"x"
        elif fault == "short":
            yield data[3:-1]
        else:
            yield data[3:] + b"extra"

    with pytest.raises((BettongError, OSError, RuntimeError)):
        deliver(path, manifest, source())
    assert not path.exists()


def test_reservation_excludes_unwritten_csv(example):
    path, manifest, _ = example
    data = b"x" * (1024 * 1024)
    manifest["claim"]["evidence_csv"] = {"sha256": hashlib.sha256(data).hexdigest(), "bytes": len(data)}
    legacy = {"claim": {"evidence_csv": dict(manifest["claim"]["evidence_csv"])}}
    ondemand_reservations, legacy_reservations = [], []
    deliver(path, manifest, [data], reserve=ondemand_reservations.append)
    deliver(path.parent / "legacy", legacy, [data], reserve=legacy_reservations.append)
    assert len(ondemand_reservations) == len(legacy_reservations) == 1
    assert legacy_reservations[0] - ondemand_reservations[0] >= len(data)


@pytest.mark.parametrize("field,value", [("sha256", "0" * 64), ("bytes", 0), ("bytes", 1000)])
def test_forged_csv_descriptor_refused(example, field, value):
    path, manifest, data = example
    manifest["claim"]["evidence_csv"][field] = value
    with pytest.raises((BettongError, OSError)):
        deliver(path, manifest, [data])
    assert not path.exists()


def test_interrupted_retry_preserves_existing_edition(example):
    path, manifest, data = example
    deliver(path, manifest, [data])
    before = (path / "edition.json").read_bytes()

    def broken():
        yield data[:4]
        raise RuntimeError("interrupted")

    with pytest.raises((BettongError, OSError, RuntimeError)):
        deliver(path, manifest, broken())
    assert (path / "edition.json").read_bytes() == before
    check(path, manifest)


def _contract():
    return {
        "mode": "frozen",
        "extensions": {
            "x_stream_csv": "on-demand-v1",
            "x_stream_truth": "a" * 64,
            "x_stream_inventory": "b" * 64,
        },
    }


def test_plan_requires_explicit_frozen_synthetic_binding():
    from bettong import stream_plan

    contract = _contract()
    assert stream_plan.on_demand(contract)
    stream_plan.check_delivery(
        contract, {"csv_delivery": "on-demand-v1", "evidence_csv": {"sha256": "c" * 64, "bytes": 1}}
    )
    assert not stream_plan.on_demand({"extensions": {}})
    stream_plan.check_delivery({"extensions": {}}, {})
    for name, bad in (
        ("x_stream_csv", None),
        ("x_stream_csv", "legacy"),
        ("x_stream_truth", "bad"),
        ("x_stream_inventory", None),
    ):
        changed = _contract()
        changed["extensions"][name] = bad
        with pytest.raises(BettongError):
            stream_plan.on_demand(changed)
    changed = _contract()
    changed["mode"] = "exploratory"
    with pytest.raises(BettongError):
        stream_plan.on_demand(changed)
    for contract, claim in (
        (_contract(), {}),
        (_contract(), {"csv_delivery": "wrong", "evidence_csv": {}}),
        ({"extensions": {}}, {"csv_delivery": "on-demand-v1"}),
    ):
        with pytest.raises(BettongError):
            stream_plan.check_delivery(contract, claim)


def _consumer_case(tmp_path, monkeypatch, data=b"first\nsecond\n"):
    from types import SimpleNamespace

    from bettong import stream_csv, stream_kit, stream_promoted

    contract = _contract()
    expected = {"sha256": hashlib.sha256(data).hexdigest(), "bytes": len(data)}
    events = [{"hash": "head"}]
    checked = SimpleNamespace(
        inputs=SimpleNamespace(contract=contract, pins={"stream_results": "pin"}),
        edition={"claim": {"csv_delivery": "on-demand-v1", "evidence_csv": expected.copy()}},
        events=events,
        files={},
    )
    report = {"evidence_csv": expected.copy()}
    trust = stream_promoted.Trust(stream_kit.Trust("a" * 64, "b" * 64, "c" * 64), "d" * 64, "e" * 64)
    ledger = SimpleNamespace(events=lambda: events)
    store = SimpleNamespace(root=tmp_path / "store")
    delivery = tmp_path / "delivery"
    inventory = digest_of({})
    monkeypatch.setattr(stream_promoted, "_replay", lambda *args, **kwargs: (report, checked))
    monkeypatch.setattr(stream_promoted, "_checked", lambda *args, **kwargs: checked)
    monkeypatch.setattr(stream_promoted.stream_transfer, "snapshot", lambda *args, **kwargs: {})
    monkeypatch.setattr(stream_csv, "pieces", lambda *args, **kwargs: iter((data[:5], data[5:])))

    def call(write):
        return stream_promoted.consume_csv(
            store,
            ledger,
            trust,
            tmp_path / "work",
            inventory=inventory,
            delivery=delivery,
            workers=1,
            deadline=time.monotonic() + 30,
            reserve=lambda _: None,
            write=write,
        )

    return SimpleNamespace(
        call=call,
        data=data,
        expected=expected,
        report=report,
        checked=checked,
        ledger=ledger,
        inventory=inventory,
        trust=trust,
    )


def test_consumer_regenerates_and_returns_bound_receipt(tmp_path, monkeypatch):
    case = _consumer_case(tmp_path, monkeypatch)
    received = []
    receipt = case.call(lambda chunk: received.append(chunk) or len(chunk))
    assert b"".join(received) == case.data
    assert receipt["evidence_csv"] == case.expected
    assert receipt["edition"] == case.trust.edition and receipt["inventory"] == case.inventory


@pytest.mark.parametrize(
    "fault", ["partial", "callback_refusal", "wrong_bytes", "stale_ledger", "stale_inventory", "legacy"]
)
def test_consumer_refuses_unverified_output(tmp_path, monkeypatch, fault):
    from bettong import stream_csv, stream_promoted

    case = _consumer_case(tmp_path, monkeypatch)

    def callback(chunk):
        return len(chunk)

    if fault == "partial":

        def callback(chunk):
            return len(chunk) - 1
    elif fault == "callback_refusal":

        def callback(chunk):
            raise RuntimeError("refused")
    elif fault == "wrong_bytes":
        monkeypatch.setattr(stream_csv, "pieces", lambda *args, **kwargs: iter([b"x" * len(case.data)]))
    elif fault == "stale_ledger":
        case.ledger.events = lambda: [{"hash": "new"}]
    elif fault == "stale_inventory":
        monkeypatch.setattr(
            stream_promoted.stream_transfer, "snapshot", lambda *args, **kwargs: {"changed": 1}
        )
    else:
        case.checked.inputs.contract = {"extensions": {}}
        case.checked.edition["claim"].pop("csv_delivery")
    with pytest.raises((BettongError, OSError, RuntimeError)):
        case.call(callback)


def test_consumer_refuses_commitment_mutated_during_callback(tmp_path, monkeypatch):
    from bettong import stream_csv

    case = _consumer_case(tmp_path, monkeypatch)
    substituted = b"x" * len(case.data)
    monkeypatch.setattr(stream_csv, "pieces", lambda *args, **kwargs: iter([substituted]))

    def mutate(chunk):
        case.report["evidence_csv"]["sha256"] = hashlib.sha256(chunk).hexdigest()
        return len(chunk)

    with pytest.raises(BettongError):
        case.call(mutate)


@pytest.mark.parametrize(
    "descriptor",
    [
        {},
        {"sha256": "a" * 64, "bytes": 0},
        {"sha256": "a" * 64, "bytes": True},
        {"sha256": "bad", "bytes": 1},
        {"sha256": "a" * 64, "bytes": 1, "extra": 1},
        None,
    ],
)
def test_plan_refuses_malformed_on_demand_descriptor(descriptor):
    from bettong import stream_plan

    with pytest.raises(BettongError):
        stream_plan.check_delivery(_contract(), {"csv_delivery": "on-demand-v1", "evidence_csv": descriptor})


@pytest.mark.parametrize("mismatch", [False, True])
def test_projection_regenerates_and_matches_commitment(tmp_path, monkeypatch, mismatch):
    from bettong import stream_csv, stream_promoted

    case = _consumer_case(tmp_path, monkeypatch)
    calls = []

    def descriptor(store, contract, pins, *, deadline):
        calls.append((contract, pins))
        return {**case.expected, "bytes": case.expected["bytes"] + int(mismatch)}

    monkeypatch.setattr(stream_csv, "descriptor", descriptor)
    if mismatch:
        with pytest.raises(BettongError):
            stream_promoted._check_projection(None, case.checked, time.monotonic() + 30)
    else:
        stream_promoted._check_projection(None, case.checked, time.monotonic() + 30)
    assert calls == [(case.checked.inputs.contract, case.checked.inputs.pins)]


@pytest.mark.parametrize("operation", ["index", "export"])
@pytest.mark.parametrize("mismatch", [False, True])
def test_index_and_export_require_projection(tmp_path, monkeypatch, operation, mismatch):
    from contextlib import nullcontext
    from types import SimpleNamespace

    from bettong import stream_csv, stream_promoted

    case = _consumer_case(tmp_path, monkeypatch)
    case.ledger.unchanged = lambda _: nullcontext()
    monkeypatch.setattr(
        stream_csv,
        "descriptor",
        lambda *args, **kwargs: {**case.expected, "bytes": case.expected["bytes"] + int(mismatch)},
    )
    exports = []
    monkeypatch.setattr(
        stream_promoted.stream_transfer, "export", lambda *args, **kwargs: exports.append(True)
    )
    store = SimpleNamespace(root=tmp_path / "store")
    deadline = time.monotonic() + 30

    def call():
        if operation == "index":
            return stream_promoted.index(
                store, case.ledger, case.trust, tmp_path / "delivery", deadline=deadline
            )
        return stream_promoted.export(
            store,
            case.ledger,
            case.trust,
            tmp_path / "delivery",
            tmp_path / "export",
            inventory=case.inventory,
            deadline=deadline,
            reserve=lambda _: None,
        )

    if mismatch:
        with pytest.raises(BettongError):
            call()
        assert not exports
    elif operation == "index":
        assert call() == case.inventory
    else:
        call()
        assert exports == [True]
