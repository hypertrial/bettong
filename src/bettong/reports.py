"""Bounded report comparisons on frozen sources, separate from publication.

Only pass reviewed, trusted local Python reader programs. They run as the
caller, never from an evidence bundle. A fresh interpreter is not a sandbox.
"""

import io
import re
import secrets
import subprocess
import sys
import tempfile
from fractions import Fraction
from pathlib import Path
from typing import Any

from bettong.canonical import canonical_json_bytes, digest_of, loads_strict, read_failure, sha256_hex
from bettong.conversion import verify
from bettong.correspondence import Row, compare
from bettong.engine import installed_engine, installed_proof
from bettong.errors import ValidationError
from bettong.leanbridge import check_lines, check_program, kill_group, wait_for_exit
from bettong.ledger import Actor, Ledger
from bettong.store import Store, _open_no_follow

_LIMIT = 8 << 20
_PHASES = ("freeze", "agreement", "candidate", "recheck")
_SPEC = {"schema", "investigation", "edition", "sources", "readers", "frame", "names", "units", "fields"}
_BOOT = """import os,resource,runpy,sys,threading
limit=1<<30
if sys.platform=="linux":
    resource.setrlimit(resource.RLIMIT_AS,(limit,limit))
elif sys.platform=="darwin":
    # Darwin does not enforce RLIMIT_AS. Reject observed excess including
    # the high water mark before exit, even if the allocation was freed.
    done=threading.Event()
    def check_peak():
        if resource.getrusage(resource.RUSAGE_SELF).ru_maxrss>=limit:
            os._exit(70)
    def monitor():
        while not done.wait(0.01):
            check_peak()
    threading.Thread(target=monitor,daemon=True).start()
else:
    sys.exit(71)
resource.setrlimit(resource.RLIMIT_FSIZE, (8388608,8388608))
try:
    runpy.run_path('reader.py',run_name='__main__')
finally:
    if sys.platform=="darwin":
        check_peak()
        done.set()
"""


def _require(ok: bool) -> None:
    if not ok:
        raise ValidationError("Invalid report inputs, comparison or ledger binding.", code="reports_invalid")


def _label(x: Any, limit: int = 128) -> bool:
    return type(x) is str and 0 < len(x) <= limit and x.isprintable() and bool(x.strip())


def _pin(x: Any) -> bool:
    return type(x) is str and re.fullmatch("[a-f0-9]{64}", x) is not None


def _validate(c: Any) -> None:
    _require(
        type(c) is dict and set(c) == _SPEC and c["schema"] in ("bettong.reports/1", "bettong.reports.lean/1")
    )
    _require(
        _label(c["edition"])
        and _label(c["investigation"])
        and re.fullmatch("[a-z][a-z0-9-]{1,63}", c["investigation"]) is not None
    )
    names, units, fields = c["names"], c["units"], c["fields"]
    _require(
        type(names) is list
        and type(units) is list
        and 1 <= len(names) == len(units) <= 64
        and all(map(_label, names + units))
        and len(set(names)) == len(names)
    )
    _require(type(fields) is int and 1 <= fields <= len(names))
    readers = c["readers"]
    _require(
        type(readers) is list and len(readers) == 2 and all(map(_pin, readers)) and readers[0] != readers[1]
    )
    sources = c["sources"]
    _require(type(sources) is list and 1 <= len(sources) <= 64)
    for item in sources:
        _require(
            type(item) is list
            and len(item) == 3
            and _label(item[0])
            and _pin(item[1])
            and type(item[2]) is int
            and item[2] >= 0
        )
    _require(len({s[0] for s in sources}) == len(sources) and sum(s[2] for s in sources) <= 64 << 20)
    frame = c["frame"]
    _require(type(frame) is list and 1 <= len(frame) <= 1025)
    for row in frame:
        _require(type(row) is list and len(row) == 4 and all(_label(x, 512) for x in row[:3]))
        _require(type(row[3]) is list and len(row[3]) == len(names))
        for scale in row[3]:
            _require(
                type(scale) is list
                and len(scale) == 3
                and all(type(v) is int and v.bit_length() <= 4096 for v in scale)
                and scale[0] != 0
                and scale[2] > 0
            )
    _require(len({r[0] for r in frame}) == len(frame))


def _event(c: dict[str, Any], actor: Actor, index: int, outputs: dict[str, str]) -> dict[str, Any]:
    return dict(
        investigation=c["investigation"],
        actor=actor.to_dict(),
        phase="reports",
        action=_PHASES[index],
        status="ok",
        inputs={"contract": digest_of(c)},
        outputs=outputs,
        error=None,
    )


def freeze(
    store: Store, ledger: Ledger, actor: Actor, contract: bytes, pin: str, sources: tuple[bytes, ...]
) -> str:
    """Commit the exact study declaration and all sources to an empty ledger."""
    _require(
        actor.role == "operator"
        and type(contract) is bytes
        and len(contract) <= _LIMIT
        and sha256_hex(contract) == pin
    )
    c = loads_strict(contract)
    _validate(c)
    _require(
        contract == canonical_json_bytes(c) and type(sources) is tuple and len(sources) == len(c["sources"])
    )
    for data, (_, digest, size) in zip(sources, c["sources"], strict=True):
        _require(type(data) is bytes and len(data) == size and sha256_hex(data) == digest)
    for data, (_, digest, size) in zip(sources, c["sources"], strict=True):
        _require(store.ingest_stream([data]) == (digest, size))
    _require(store.put_asset(c) == pin)
    return str(ledger.append(_event(c, actor, 0, {}), expected_head={})["hash"])


def _asset(store: Store, pin: str) -> Any:
    _require(_pin(pin))
    path = store._object("assets", pin + ".json")
    try:
        with open(path, "rb", opener=_open_no_follow) as stream:
            data = stream.read(_LIMIT + 1)
    except OSError as exc:
        raise read_failure(path, exc) from exc
    _require(len(data) <= _LIMIT and sha256_hex(data) == pin)
    value = loads_strict(data)
    _require(canonical_json_bytes(value) == data)
    return value


def _load(store: Store, ledger: Ledger, head: str, count: int) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    events = ledger.events()
    _require(len(events) == count and events[-1]["hash"] == head)
    pin = events[0]["inputs"].get("contract")
    _require(_pin(pin))
    c = _asset(store, pin)
    _validate(c)
    _require(digest_of(c) == pin and len(canonical_json_bytes(c)) <= _LIMIT)
    for i, event in enumerate(events):
        actor = Actor(**event["actor"])
        if i == 3:
            _separate(events[0]["actor"], actor)
        else:
            _require(actor.role == "operator" and actor.to_dict() == events[0]["actor"])
        expected = _event(c, actor, i, event["outputs"])
        _require(all(event.get(k) == v for k, v in expected.items()))
        _require(set(event["outputs"]) == [set(), {"agreement"}, {"candidate"}, {"verification"}][i])
    return c, events


def _raw(store: Store, c: dict[str, Any]) -> tuple[bytes, ...]:
    result = []
    for _, pin, size in c["sources"]:
        with store.raw_path(pin).open("rb") as stream:
            data = stream.read(size + 1)
        _require(len(data) == size and sha256_hex(data) == pin)
        result.append(data)
    return tuple(result)


def _run(program: bytes, sources: tuple[bytes, ...]) -> Any:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        (root / "reader.py").write_bytes(program)
        for i, data in enumerate(sources):
            (root / f"{i}.raw").write_bytes(data)
        with tempfile.TemporaryFile() as out:
            with subprocess.Popen(
                [sys.executable, "-I", "-B", "-S", "-c", _BOOT],
                cwd=root,
                env={},
                stdin=subprocess.DEVNULL,
                stdout=out,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            ) as child:
                try:
                    _require(wait_for_exit(child, 60))
                finally:
                    kill_group(child.pid)
                _require(child.wait() == 0)
            out.seek(0)
            payload = out.read(_LIMIT + 1)
            _require(len(payload) < _LIMIT)
            return loads_strict(payload)


def _agree(store: Store, c: dict[str, Any], readers: tuple[bytes, bytes]) -> list[Row]:
    _require(
        type(readers) is tuple
        and len(readers) == 2
        and all(type(p) is bytes and 0 < len(p) <= _LIMIT for p in readers)
        and [sha256_hex(p) for p in readers] == c["readers"]
    )
    frame = c["frame"]
    runs = []
    for program in readers:
        data = _run(program, _raw(store, c))
        _require(type(data) is list and len(data) == len(frame))
        rows: list[Row] = []
        for item, decl in zip(data, frame, strict=True):
            _require(
                type(item) is list
                and len(item) == 5
                and item[:3] == decl[:3]
                and type(item[3]) is list
                and type(item[4]) is list
            )
            rows.append((item[0], tuple(item[3]), tuple(item[4])))
        # Bind scales to the already verified frame ordinal, including long occurrence IDs.
        verify(
            ((str(i), raw, values) for i, (_, raw, values) in enumerate(rows)),
            tuple((str(i), tuple(tuple(scale) for scale in r[3])) for i, r in enumerate(frame)),
        )
        runs.append(rows)
    _require(runs[0] == runs[1])
    _raw(store, c)
    return runs[0]


def _lean(
    rows: list[Row], width: int, matches: tuple[str, ...], differences: tuple[tuple[int, ...], ...]
) -> dict[str, Any]:
    engine = installed_engine()
    proof = installed_proof(engine)
    _require("reports" in proof)
    command = [str(engine.path.with_name("bettong-check")), "--reports-v1"]
    check_program(command, proof["checker"])
    target = rows[0][2]
    lines = []
    size = 0
    for (name, _, candidate), delta in zip(rows[1:], differences, strict=True):
        question = (len(target), width, int(name in matches), *target, *candidate, *delta)
        line = " ".join(map(str, question)).encode("ascii")
        size += len(line) + 1
        _require(size <= _LIMIT)
        lines.append(line)
    # An empty search still exercises the pinned checker on the protocol
    # controls. These are never counted as observations.
    controls = [b"1 1 1 0 0 0", b"1 1 0 0 0 0", b"1 1 1 0 0 1"]
    answers = check_lines(command, 60, controls + lines)
    _require(answers == [True, False, False] + [True] * len(lines))
    check_program(command, proof["checker"])
    _require(installed_proof(engine) == proof)
    return dict(
        protocol=proof["reports"]["protocol"],
        proof=digest_of(proof),
        checker=proof["checker"],
        questions=sha256_hex(b"".join(line + b"\n" for line in lines)),
        answers=digest_of(answers[3:]),
        checked=len(lines),
        controls=len(controls),
    )


def _result(c: dict[str, Any], rows: list[Row]) -> dict[str, Any]:
    frame = tuple(r[0] for r in rows)
    result = compare(frame, rows, rows, fields=c["fields"], allow_empty=True)
    candidate: dict[str, Any] = dict(
        schema="bettong.report-candidate/1",
        scope="declared_frame_only",
        contract=digest_of(c),
        agreement=digest_of(rows),
        candidates=len(rows) - 1,
        matches=list(result.matches),
        differences=[list(x) for x in result.differences],
    )
    if c["schema"] == "bettong.reports.lean/1":
        candidate["arithmetic"] = _lean(rows, c["fields"], result.matches, result.differences)
    return candidate


def commit(store: Store, ledger: Ledger, actor: Actor, head: str, readers: tuple[bytes, bytes]) -> str:
    """Commit agreement before any result. Retry an interrupted agreement at its trusted head."""
    store.require_writer()
    count = len(ledger.events())
    _require(count in (1, 2))
    c, events = _load(store, ledger, head, count)
    _require(actor.to_dict() == events[0]["actor"])
    rows = _agree(store, c, readers)
    if count == 1:
        agreement = store.put_asset(rows)
        head = ledger.append(
            _event(c, actor, 1, {"agreement": agreement}), expected_head={"seq": 1, "hash": head}
        )["hash"]
    else:
        agreement = events[1]["outputs"]["agreement"]
        store.check_asset(agreement)
        _require(digest_of(rows) == agreement)
    result = _result(c, rows)
    _require(len(canonical_json_bytes(result)) <= _LIMIT)
    candidate = store.put_asset(result)
    return str(
        ledger.append(_event(c, actor, 2, {"candidate": candidate}), expected_head={"seq": 2, "hash": head})[
            "hash"
        ]
    )


def _separate(operator: dict[str, str], actor: Actor) -> None:
    _require(
        actor.role == "verifier"
        and actor.agent_id != operator["agent_id"]
        and actor.session_id != operator["session_id"]
    )


_ProofPair = tuple[dict[str, Any], dict[str, Any]]


def _check_builds(proofs: _ProofPair) -> None:
    _require(type(proofs) is tuple and len(proofs) == 2)
    original, local = proofs
    for proof in proofs:
        _require(type(proof) is dict and _pin(proof.get("checker")) and _pin(proof.get("engine")))
        _require(
            set(proof) - {"joint_theorems"}
            == {
                "axioms",
                "checked",
                "checker",
                "engine",
                "lean",
                "log",
                "reports",
                "source_tree",
                "theorem",
                "toolchain",
            }
        )
    _require(original["checker"] != local["checker"])
    _require(
        canonical_json_bytes({**original, "checker": local["checker"], "engine": local["engine"]})
        == canonical_json_bytes(local)
    )
    _require(digest_of(installed_proof(installed_engine())) == digest_of(local))


def _cross_check(recorded: dict[str, Any], actual: dict[str, Any], proofs: _ProofPair) -> None:
    """Compare recorded and local evidence after authenticating the recorded candidate."""
    for result, proof in zip((recorded, actual), proofs, strict=True):
        arithmetic = result.get("arithmetic")
        _require(
            type(arithmetic) is dict
            and arithmetic.get("proof") == digest_of(proof)
            and arithmetic.get("checker") == proof["checker"]
        )
    replay_arithmetic = {
        **recorded["arithmetic"],
        "proof": digest_of(proofs[1]),
        "checker": proofs[1]["checker"],
    }
    _require(
        canonical_json_bytes({**recorded, "arithmetic": replay_arithmetic}) == canonical_json_bytes(actual)
    )


def _recompute(
    store: Store,
    c: dict[str, Any],
    events: list[dict[str, Any]],
    readers: tuple[bytes, bytes],
    proofs: _ProofPair | None = None,
) -> dict[str, Any]:
    if proofs is not None:
        _require(c["schema"] == "bettong.reports.lean/1")
        _check_builds(proofs)
    rows = _agree(store, c, readers)
    pin = events[1]["outputs"]["agreement"]
    store.check_asset(pin)
    _require(digest_of(rows) == pin)
    candidate = events[2]["outputs"]["candidate"]
    store.check_asset(candidate)
    result = _result(c, rows)
    if proofs is not None:
        recorded = _asset(store, candidate)
        _require(type(recorded) is dict and digest_of(recorded) == candidate)
        _cross_check(recorded, result, proofs)
        result = recorded
    _require(digest_of(result) == candidate)
    # Independent rational arithmetic on original tokens, including every control field.
    vectors = []
    for (_, tokens, values), decl in zip(rows, c["frame"], strict=True):
        vector = [(Fraction(t) * m + b) / d for t, (m, b, d) in zip(tokens, decl[3], strict=True)]
        _require(vector == list(values))
        vectors.append(vector)
    w = c["fields"]
    _require(
        result["matches"] == [rows[i][0] for i in range(1, len(rows)) if vectors[0][:w] == vectors[i][:w]]
    )
    _require(
        result["differences"] == [[x - y for x, y in zip(vectors[0], v, strict=True)] for v in vectors[1:]]
    )
    return result


def _verification(events: list[dict[str, Any]], result: dict[str, Any], salt: str) -> dict[str, Any]:
    _require(_pin(salt))
    receipt: dict[str, Any] = dict(
        schema="bettong.report-recheck/1",
        candidate=digest_of(result),
        head=events[2]["hash"],
        salt=salt,
        selection=digest_of([salt, result["agreement"]]),
        method="all-rows",
        checked=result["candidates"] + 1,
    )
    if "arithmetic" in result:
        receipt["arithmetic"] = result["arithmetic"]
    return receipt


def recheck(store: Store, ledger: Ledger, actor: Actor, head: str, readers: tuple[bytes, bytes]) -> str:
    """Repeat both reads and independently recompute every declared row in a distinct session."""
    store.require_writer()
    c, events = _load(store, ledger, head, 3)
    _separate(events[0]["actor"], actor)
    salt = secrets.token_hex(32)
    result = _recompute(store, c, events, readers)
    proof = store.put_asset(_verification(events, result, salt))
    return str(
        ledger.append(_event(c, actor, 3, {"verification": proof}), expected_head={"seq": 3, "hash": head})[
            "hash"
        ]
    )


def replay(store: Store, ledger: Ledger, head: str, readers: tuple[bytes, bytes]) -> dict[str, Any]:
    """Replay all sources against an external ledger head and separately trusted programs."""
    return _replay(store, ledger, head, readers, None)


def _replay(
    store: Store, ledger: Ledger, head: str, readers: tuple[bytes, bytes], proofs: _ProofPair | None
) -> dict[str, Any]:
    c, events = _load(store, ledger, head, 4)
    result = _recompute(store, c, events, readers, proofs)
    pin = events[3]["outputs"]["verification"]
    record = _asset(store, pin)
    _require(type(record) is dict and digest_of(_verification(events, result, record.get("salt", ""))) == pin)
    _require(ledger.head() == {"seq": 4, "hash": head})
    if proofs is not None:
        _check_builds(proofs)
        return {
            **result,
            "offline_replay": dict(
                head=head,
                candidate=digest_of(result),
                original_proof=digest_of(proofs[0]),
                local_proof=digest_of(proofs[1]),
                local_checker=proofs[1]["checker"],
            ),
        }
    return result


_MAGIC = b"bettong.reports.bundle/1\n"
_MAX_BUNDLE = 97 << 20


def _part(data: bytes, limit: int = _LIMIT) -> bytes:
    _require(len(data) <= limit)
    return len(data).to_bytes(4, "big") + data


def export(store: Store, ledger: Ledger, head: str, readers: tuple[bytes, bytes]) -> bytes:
    """Fully replay before exporting data only. Keep the digest and ledger head separately."""
    replay(store, ledger, head, readers)
    c, events = _load(store, ledger, head, 4)
    chain = b"".join(canonical_json_bytes(e) + b"\n" for e in events)
    parts = [_MAGIC, _part(chain, 1 << 20), _part(canonical_json_bytes(c))]
    for event in events[1:]:
        (pin,) = event["outputs"].values()
        data = canonical_json_bytes(_asset(store, pin))
        _require(sha256_hex(data) == pin)
        parts.append(_part(data))
    parts.extend(_raw(store, c))
    _require(sum(map(len, parts)) <= _MAX_BUNDLE and ledger.head() == {"seq": 4, "hash": head})
    return b"".join(parts)


def replay_bundle(
    bundle: bytes,
    digest: str,
    head: str,
    readers: tuple[bytes, bytes],
    *,
    trusted_proofs: _ProofPair | None = None,
) -> dict[str, Any]:
    """Rebuild data in a disposable store. Never run programs from evidence.

    Cross-build replay requires two externally authenticated installed proof
    receipts (original, local). Only the engine and checker hashes may differ.
    """
    if trusted_proofs is not None:
        _check_builds(trusted_proofs)
        trusted_proofs = (
            loads_strict(canonical_json_bytes(trusted_proofs[0])),
            loads_strict(canonical_json_bytes(trusted_proofs[1])),
        )
    _require(
        type(bundle) is bytes and len(bundle) <= _MAX_BUNDLE and sha256_hex(bundle) == digest and _pin(head)
    )
    stream = io.BytesIO(bundle)
    _require(stream.read(len(_MAGIC)) == _MAGIC)

    def take(n: int) -> bytes:
        data = stream.read(n)
        _require(len(data) == n)
        return data

    def part(limit: int = _LIMIT) -> bytes:
        n = int.from_bytes(take(4), "big")
        _require(0 < n <= limit)
        return take(n)

    chain = part(1 << 20)
    _require(chain.count(b"\n") == 4 and chain.endswith(b"\n"))
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp).resolve()
        ledger = Ledger(path / "history.jsonl")
        ledger.path.write_bytes(chain)
        events = ledger.events()
        _require(len(events) == 4 and events[-1]["hash"] == head)
        pins = [events[0]["inputs"].get("contract")]
        for event, key in zip(events[1:], ("agreement", "candidate", "verification"), strict=True):
            pins.append(event["outputs"].get(key))
        _require(all(map(_pin, pins)) and len(set(pins)) == 4)
        assets = []
        for pin in pins:
            data = part()
            _require(sha256_hex(data) == pin)
            asset = loads_strict(data)
            _require(canonical_json_bytes(asset) == data)
            assets.append(asset)
        c = assets[0]
        _validate(c)
        sources = []
        for _, expected, size in c["sources"]:
            data = take(size)
            _require(sha256_hex(data) == expected)
            sources.append(data)
        _require(stream.read(1) == b"")
        with Store(path / "evidence", max_total_bytes=_MAX_BUNDLE) as store:
            for asset, pin in zip(assets, pins, strict=True):
                _require(store.put_asset(asset) == pin)
            for source in sources:
                store.ingest_stream([source])
            return _replay(store, ledger, head, readers, trusted_proofs)
