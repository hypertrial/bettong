"""Adversarial tests for frozen report-reader agreement and fresh replay."""

import hashlib
import json
from contextlib import contextmanager
from pathlib import Path

import pytest

from bettong import reports
from bettong.canonical import canonical_json_bytes
from bettong.errors import BettongError
from bettong.ledger import Actor, Ledger
from bettong.store import Store

OPERATOR = Actor("operator", "report-operator", "operator-session")
VERIFIER = Actor("verifier", "report-verifier", "verifier-session")


@contextmanager
def refused(code: str = "reports_invalid"):
    with pytest.raises(BettongError) as error:
        yield
    assert error.value.code == code


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def reader(suffix: str = "") -> bytes:
    # The scripts are deliberately separate pinned programs, reading only the
    # isolated raw input supplied to them, with no dependency on Bettong.
    return (
        "import json\n"
        "from pathlib import Path\n"
        "rows = []\n"
        "for path in sorted(Path('.').glob('*.raw')):\n"
        "    rows.extend(json.loads(path.read_text()))\n"
        "print(json.dumps(rows))\n" + suffix
    ).encode()


READERS = (reader("# primary\n"), reader("# independent\n"))


def row(identifier: str, values: list[int], subject: str = "subject") -> list:
    return [identifier, subject, "source:1", [str(value) for value in values], values]


def fixture(rows: list, readers: tuple[bytes, bytes] = READERS) -> tuple[bytes, str, tuple[bytes, ...]]:
    source = json.dumps(rows, separators=(",", ":")).encode()
    contract = {
        "schema": "bettong.reports/1",
        "investigation": "example-reports",
        "edition": "edition1",
        "sources": [["reports.json", sha(source), len(source)]],
        "readers": [sha(item) for item in readers],
        "frame": [[r[0], r[1], r[2], [[1, 0, 1]] * 3] for r in rows],
        "names": ["a", "b", "c"],
        "units": ["count", "count", "count"],
        "fields": 3,
    }
    data = canonical_json_bytes(contract)
    return data, sha(data), (source,)


def freeze(store: Store, ledger: Ledger, rows: list, readers: tuple[bytes, bytes] = READERS) -> str:
    contract, pin, sources = fixture(rows, readers)
    return reports.freeze(store, ledger, OPERATOR, contract, pin, sources)


def finished(store: Store, ledger: Ledger, rows: list) -> str:
    frozen = freeze(store, ledger, rows)
    candidate = reports.commit(store, ledger, OPERATOR, frozen, READERS)
    return reports.recheck(store, ledger, VERIFIER, candidate, READERS)


def test_exact_match_includes_all_ties_and_excludes_different_values(tmp_path: Path) -> None:
    rows = [
        row("target", [10, 20, 30]),
        row("match-a", [10, 20, 30]),
        row("match-b", [10, 20, 30]),
        row("different", [10, 20, 31]),
    ]
    with Store(tmp_path / "store") as store:
        ledger = Ledger(tmp_path / "ledger.jsonl")
        checked = finished(store, ledger, rows)
        result = reports.replay(store, ledger, checked, READERS)
        assert result["matches"] == ["match-a", "match-b"]
        assert result["candidates"] == 3
        assert result["differences"] == [[0, 0, 0], [0, 0, 0], [0, 0, -1]]


def test_target_without_candidates_is_valid(tmp_path: Path) -> None:
    with Store(tmp_path / "store") as store:
        ledger = Ledger(tmp_path / "ledger.jsonl")
        checked = finished(store, ledger, [row("target", [0, 0, 0])])
        result = reports.replay(store, ledger, checked, READERS)
        assert result["matches"] == []
        assert result["differences"] == []
        assert result["candidates"] == 0


def test_freeze_rejects_wrong_contract_or_source_digest(tmp_path: Path) -> None:
    data, pin, sources = fixture([row("target", [1, 2, 3])])
    with Store(tmp_path / "store") as store:
        ledger = Ledger(tmp_path / "ledger.jsonl")
        with refused():
            reports.freeze(store, ledger, OPERATOR, data, "0" * 64, sources)
        with refused():
            reports.freeze(store, ledger, OPERATOR, data, pin, (sources[0] + b" ",))


@pytest.mark.parametrize("mutation", ["omitted", "reordered", "locator", "conversion"])
def test_reader_agreement_cannot_hide_frame_or_conversion_faults(tmp_path: Path, mutation: str) -> None:
    rows = [row("target", [1, 2, 3]), row("candidate", [1, 2, 3])]
    contract_bytes, _, _ = fixture(rows)
    contract = json.loads(contract_bytes)
    actual = json.loads(json.dumps(rows))
    if mutation == "omitted":
        actual.pop()
    elif mutation == "reordered":
        actual.reverse()
    elif mutation == "locator":
        actual[1][2] = "different:1"
    else:
        actual[1][4][0] += 1  # identical reader lies cannot override frozen conversion
    source = json.dumps(actual, separators=(",", ":")).encode()
    contract["sources"] = [["reports.json", sha(source), len(source)]]
    data = canonical_json_bytes(contract)
    with Store(tmp_path / "store") as store:
        ledger = Ledger(tmp_path / "ledger.jsonl")
        with refused("conversion_invalid" if mutation == "conversion" else "reports_invalid"):
            frozen = reports.freeze(store, ledger, OPERATOR, data, sha(data), (source,))
            reports.commit(store, ledger, OPERATOR, frozen, READERS)


def test_reader_substitution_stale_head_and_same_session_refused(tmp_path: Path) -> None:
    with Store(tmp_path / "store") as store:
        ledger = Ledger(tmp_path / "ledger.jsonl")
        frozen = freeze(store, ledger, [row("target", [1, 2, 3]), row("other", [1, 2, 3])])
        with refused():
            reports.commit(store, ledger, OPERATOR, frozen, (READERS[0], reader("# substituted\n")))
        candidate = reports.commit(store, ledger, OPERATOR, frozen, READERS)
        with refused():
            reports.recheck(
                store, ledger, Actor("verifier", "other", OPERATOR.session_id), candidate, READERS
            )
        checked = reports.recheck(store, ledger, VERIFIER, candidate, READERS)
        with refused():
            reports.replay(store, ledger, frozen, READERS)
        with refused():
            reports.replay(store, ledger, checked, (READERS[0], reader("# substituted\n")))


def test_replay_rereads_and_rejects_damaged_raw_evidence(tmp_path: Path) -> None:
    rows = [row("target", [1, 2, 3]), row("match", [1, 2, 3])]
    _, _, sources = fixture(rows)
    with Store(tmp_path / "store") as store:
        ledger = Ledger(tmp_path / "ledger.jsonl")
        checked = finished(store, ledger, rows)
        path = store.raw_path(sha(sources[0]))
        path.write_bytes(b"damaged")
        with refused("object_corrupt"):
            reports.replay(store, ledger, checked, READERS)


@pytest.mark.parametrize("locator", ["", "   ", "x" * 513])
def test_invalid_locator_is_refused(tmp_path: Path, locator: str) -> None:
    rows = [row("target", [1, 2, 3]), row("candidate", [1, 2, 3])]
    rows[1][2] = locator
    with Store(tmp_path / "store") as store:
        ledger = Ledger(tmp_path / "ledger.jsonl")
        with refused():
            head = freeze(store, ledger, rows)
            reports.commit(store, ledger, OPERATOR, head, READERS)


def test_nonidentity_conversion_and_exact_signed_differences(tmp_path: Path) -> None:
    rows = [row("target", [10, 20, 30]), row("candidate", [8, 20, 31])]
    for item in rows:
        item[3][0] = str(item[4][0] // 2)
    data, _, sources = fixture(rows)
    contract = json.loads(data)
    for item in contract["frame"]:
        item[3][0] = [2, 0, 1]
    data = canonical_json_bytes(contract)
    with Store(tmp_path / "store") as store:
        ledger = Ledger(tmp_path / "ledger.jsonl")
        head = reports.freeze(store, ledger, OPERATOR, data, sha(data), sources)
        candidate = reports.commit(store, ledger, OPERATOR, head, READERS)
        checked = reports.recheck(store, ledger, VERIFIER, candidate, READERS)
        result = reports.replay(store, ledger, checked, READERS)
        assert result["matches"] == []
        assert result["differences"] == [[2, 0, -1]]


def test_interrupted_agreement_can_retry_only_at_agreement_head(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rows = [row("target", [1, 2, 3]), row("candidate", [1, 2, 3])]
    with Store(tmp_path / "store") as store:
        ledger = Ledger(tmp_path / "ledger.jsonl")
        frozen = freeze(store, ledger, rows)
        original = reports._result

        def interrupted(*args: object) -> None:
            raise RuntimeError("interrupted after agreement")

        monkeypatch.setattr(reports, "_result", interrupted)
        with pytest.raises(RuntimeError, match="interrupted"):
            reports.commit(store, ledger, OPERATOR, frozen, READERS)
        agreement = ledger.head()["hash"]
        monkeypatch.setattr(reports, "_result", original)
        with refused():
            reports.commit(store, ledger, OPERATOR, frozen, READERS)
        candidate = reports.commit(store, ledger, OPERATOR, agreement, READERS)
        checked = reports.recheck(store, ledger, VERIFIER, candidate, READERS)
        assert reports.replay(store, ledger, checked, READERS)["matches"] == ["candidate"]


def test_same_agent_as_operator_cannot_recheck(tmp_path: Path) -> None:
    with Store(tmp_path / "store") as store:
        ledger = Ledger(tmp_path / "ledger.jsonl")
        head = freeze(store, ledger, [row("target", [1, 2, 3])])
        candidate = reports.commit(store, ledger, OPERATOR, head, READERS)
        with refused():
            reports.recheck(
                store, ledger, Actor("verifier", OPERATOR.agent_id, "new-session"), candidate, READERS
            )


def test_missing_candidate_asset_rejected(tmp_path: Path) -> None:
    with Store(tmp_path / "store") as store:
        ledger = Ledger(tmp_path / "ledger.jsonl")
        head = freeze(store, ledger, [row("target", [1, 2, 3])])
        candidate = reports.commit(store, ledger, OPERATOR, head, READERS)
        pin = ledger.events()[2]["outputs"]["candidate"]
        (store.root / "assets" / (pin + ".json")).unlink()
        with refused("object_missing"):
            reports.recheck(store, ledger, VERIFIER, candidate, READERS)


def test_portable_bundle_roundtrip_and_refusals(tmp_path: Path) -> None:
    rows = [row("target", [1, 2, 3]), row("candidate", [1, 2, 3])]
    with Store(tmp_path / "store") as store:
        ledger = Ledger(tmp_path / "ledger.jsonl")
        checked = finished(store, ledger, rows)
        expected = reports.replay(store, ledger, checked, READERS)
        bundle = reports.export(store, ledger, checked, READERS)
        digest = sha(bundle)
    assert reports.replay_bundle(bundle, digest, checked, READERS) == expected
    with refused():
        reports.replay_bundle(bundle, "0" * 64, checked, READERS)
    with refused():
        reports.replay_bundle(bundle, digest, "0" * 64, READERS)
    with refused():
        reports.replay_bundle(bundle, digest, checked, (READERS[0], reader("# replaced\n")))
    for damaged in (bundle[:-1], bundle + b"trailing", b"malformed header" + bundle, b"invalid"):
        with refused():
            reports.replay_bundle(damaged, sha(damaged), checked, READERS)


def test_bundle_payload_never_executes_code(tmp_path: Path) -> None:
    sentinel = tmp_path / "executed"
    payload = ("__import__('pathlib').Path(" + repr(str(sentinel)) + ").write_text('bad')").encode()
    with refused():
        reports.replay_bundle(payload, sha(payload), "0" * 64, READERS)
    assert not sentinel.exists()


def test_bundle_rejects_each_substituted_asset_and_raw_source(tmp_path: Path) -> None:
    with Store(tmp_path / "store") as store:
        ledger = Ledger(tmp_path / "ledger.jsonl")
        checked = finished(store, ledger, [row("target", [1, 2, 3]), row("match", [1, 2, 3])])
        bundle = reports.export(store, ledger, checked, READERS)
    offset = len(reports._MAGIC)
    positions = []
    # First length-delimited part is the ledger; the next four are assets.
    for index in range(5):
        size = int.from_bytes(bundle[offset : offset + 4], "big")
        offset += 4
        if index:
            positions.append(offset + size // 2)
        offset += size
    positions.append(offset)  # the raw source follows the assets
    for position in positions:
        changed = bytearray(bundle)
        changed[position] ^= 1
        damaged = bytes(changed)
        with refused():
            reports.replay_bundle(damaged, sha(damaged), checked, READERS)


@pytest.mark.parametrize("damage", ["object_missing", "object_corrupt"])
def test_recovery_never_replaces_committed_agreement(tmp_path, monkeypatch, damage):
    with Store(tmp_path / "store") as store:
        ledger = Ledger(tmp_path / "ledger.jsonl")
        frozen = freeze(store, ledger, [row("target", [1, 2, 3])])

        def crash(*args):
            raise RuntimeError("crash")

        with monkeypatch.context() as m:
            m.setattr(reports, "_result", crash)
            with pytest.raises(RuntimeError, match="crash"):
                reports.commit(store, ledger, OPERATOR, frozen, READERS)
        head = ledger.head()
        path = store.root / "assets" / (ledger.events()[1]["outputs"]["agreement"] + ".json")
        if damage == "object_missing":
            path.unlink()
        else:
            path.write_bytes(b"corrupt")
        with refused(damage):
            reports.commit(store, ledger, OPERATOR, head["hash"], READERS)
        assert head == ledger.head()
        assert not path.exists() if damage == "object_missing" else path.read_bytes() == b"corrupt"


@pytest.mark.parametrize("index", [0, 3])
def test_bounded_local_metadata(tmp_path, index):
    with Store(tmp_path / "store") as store:
        ledger = Ledger(tmp_path / "ledger.jsonl")
        head = finished(store, ledger, [row("target", [1, 2, 3])])
        event = ledger.events()[index]
        pin = event["outputs"]["verification"] if index else event["inputs"]["contract"]
        with (store.root / "assets" / (pin + ".json")).open("wb") as stream:
            stream.truncate(64 << 20)
        with refused():
            reports.replay(store, ledger, head, READERS)


def test_legacy_report_candidate_remains_byte_identical(tmp_path):
    rows = [row("target", [10, 20, 30]), row("other", [8, 20, 31])]
    contract, pin, sources = fixture(rows)
    with Store(tmp_path / "store") as store:
        ledger = Ledger(tmp_path / "ledger.jsonl")
        first = reports.freeze(store, ledger, OPERATOR, contract, pin, sources)
        candidate = reports.commit(store, ledger, OPERATOR, first, READERS)
        events = ledger.events()
        expected = {
            "schema": "bettong.report-candidate/1",
            "scope": "declared_frame_only",
            "contract": pin,
            "agreement": events[1]["outputs"]["agreement"],
            "candidates": 1,
            "matches": [],
            "differences": [[2, 0, -1]],
        }
        assert events[2]["outputs"]["candidate"] == sha(canonical_json_bytes(expected))
        last = reports.recheck(store, ledger, VERIFIER, candidate, READERS)
        assert reports.replay(store, ledger, last, READERS) == expected


@pytest.mark.parametrize("exit_zero", [False, True])
def test_darwin_boot_final_peak_check_runs_on_normal_return_and_sys_exit(exit_zero):
    import builtins
    from types import SimpleNamespace

    class PeakExceeded(Exception):
        pass

    checks = []

    def terminate(code):
        raise PeakExceeded(code)

    def run_path(*args, **kwargs):
        if exit_zero:
            raise SystemExit(0)

    class Event:
        def wait(self, timeout):
            return True

        def set(self):
            pass

    class Thread:
        def __init__(self, *args, **kwargs):
            pass

        def start(self):
            pass

    def usage(who):
        checks.append(who)
        return SimpleNamespace(ru_maxrss=1 << 30)

    modules = {
        "os": SimpleNamespace(_exit=terminate),
        "resource": SimpleNamespace(
            RUSAGE_SELF=0, RLIMIT_FSIZE=1, setrlimit=lambda *args: None, getrusage=usage
        ),
        "runpy": SimpleNamespace(run_path=run_path),
        "sys": SimpleNamespace(platform="darwin", exit=lambda code: (_ for _ in ()).throw(SystemExit(code))),
        "threading": SimpleNamespace(Event=Event, Thread=Thread),
    }
    original_import = builtins.__import__

    def importer(name, *args, **kwargs):
        return modules[name] if name in modules else original_import(name, *args, **kwargs)

    namespace = {"__builtins__": {**vars(builtins), "__import__": importer}}
    with pytest.raises(PeakExceeded):
        exec(compile(reports._BOOT, "<reader-boot>", "exec"), namespace)
    assert checks == [0]
