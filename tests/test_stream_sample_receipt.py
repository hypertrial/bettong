"""Exercise sampling against real multi-part column and decision artifacts."""

import hashlib
import time
from dataclasses import replace

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from bettong.canonical import canonical_json_bytes, digest_of
from bettong.errors import ValidationError
from bettong.stream import Part, ReaderOutput, _agreement
from bettong.stream_phase import Edition, Evidence, FrozenPart
from bettong.stream_sample import check_sample


def draw(n, candidate, salt):
    """Independent implementation of the published ordinal stream."""
    seed = canonical_json_bytes(["bettong.uniform-ordinal-shake256/1", n, candidate, salt])
    words = (
        int.from_bytes(block[i : i + 8], "big")
        for block in (hashlib.shake_256(seed + j.to_bytes(8, "big")).digest(65536) for j in range(100))
        for i in range(0, len(block), 8)
    )
    left = min(n, max(10000, (n + 99) // 100))
    chosen = []
    for i in range(n):
        available = n - i
        if left == available:
            chosen.extend(range(i, n))
            break
        if not left:
            break
        threshold = (1 << 64) % available
        word = next(words)
        while word < threshold:
            word = next(words)
        if word % available < left:
            chosen.append(i)
            left -= 1
    return chosen


def output(unit, claim):
    return (
        "\t".join((unit, claim, "UNAVAILABLE", "no_records", "undecided", "no_records", "", "", "", ""))
        + "\n"
    ).encode()


@pytest.fixture
def sample(tmp_path):
    plan, engine, marker = "a" * 64, "b" * 64, "c" * 64
    sizes = (1, 10050)
    parts, readers, agreements, results = [], [], [], []
    folder = tmp_path / "results"
    folder.mkdir(mode=0o700)
    for index, count in enumerate(sizes):
        keys = [f"widget/{index}{i:05d}" for i in range(count)]
        reader_dir = tmp_path / f"reader-{index}"
        reader_dir.mkdir(mode=0o700)
        pq.write_table(
            pa.table({"unit": keys, "mean": ["1.0"] * count, "max": ["1.0"] * count}),
            reader_dir / "daily.parquet",
        )
        pq.write_table(
            pa.table({name: pa.array([], type=pa.string()) for name in ("unit", "hour", "value", "flag")}),
            reader_dir / "hourly.parquet",
        )
        pq.write_table(
            pa.table(
                {
                    "unit": [k for k in keys for _ in range(2)],
                    "claim": [c for _ in keys for c in ("daily-max", "daily-mean")],
                }
            ),
            reader_dir / "frame.parquet",
        )
        part = Part(plan, f"p{index}", "hourly", count, 0, keys[0], keys[-1], "d" * 64, "e" * 64)
        roots = {"frame": "1" * 64, "daily": "2" * 64, "hourly": "3" * 64}
        reader = ReaderOutput(reader_dir, {"daily": part.daily, "hourly": part.hourly})
        parts.append(FrozenPart(part, roots["frame"]))
        readers.append(reader)
        agreement = _agreement(part, roots, 0)
        agreement["digest"] = digest_of(agreement)
        agreements.append((agreement, reader.inventory(part)))
        dest = folder / f"part-{index:06d}"
        dest.mkdir(mode=0o700)
        path = dest / "decisions.tsv.zst"
        logical = hashlib.sha256()
        with pa.output_stream(str(path), compression="zstd") as stream:
            for key in keys:
                pair = output(key, "daily-max") + output(key, "daily-mean")
                logical.update(pair)
                stream.write(pair)
        results.append(
            {
                "part": part.part,
                "decision_sha256": logical.hexdigest(),
                "roots": roots,
                "artifact": {"sha256": hashlib.sha256(path.read_bytes()).hexdigest()},
            }
        )
    edition = Edition(plan, engine, tuple(parts), sum(sizes), 0)
    trusted = edition.digest()
    agree_path = tmp_path / "agreement.jsonl"
    agree_path.write_bytes(
        b"".join(
            canonical_json_bytes({"edition": trusted, "agreement": a, "readers": [inv, inv]}) + b"\n"
            for a, inv in agreements
        )
    )
    agree_sha = hashlib.sha256(agree_path.read_bytes()).hexdigest()
    result_path = folder / "results.jsonl"
    result_path.write_bytes(
        b"".join(
            canonical_json_bytes({"edition": trusted, "marker": marker, "agreements": agree_sha, "result": r})
            + b"\n"
            for r in results
        )
    )
    evidence = Evidence(agree_sha, marker, hashlib.sha256(result_path.read_bytes()).hexdigest())
    return edition, trusted, readers, agree_path, result_path, evidence


def test_check_sample_multi_part_and_evidence_refusal(sample):
    edition, trusted, readers, agreements, results, evidence = sample
    candidate, head = "4" * 64, "5" * 64
    binding = digest_of([trusted, candidate, head, evidence.agreements, evidence.marker, evidence.results])
    for number in range(1000):
        salt = f"{number:064x}"
        chosen = draw(edition.units, binding, salt)
        if 0 not in chosen:
            break
    else:
        pytest.fail("no unselected first part found")
    receipt = check_sample(
        edition,
        trusted,
        readers,
        agreements=agreements,
        results=results,
        evidence=evidence,
        candidate=candidate,
        head=head,
        salt=salt,
        deadline=time.monotonic() + 120,
    )
    selected = hashlib.sha256()
    answers = hashlib.sha256()
    for ordinal in chosen:
        key = f"widget/1{ordinal - 1:05d}"
        selected.update(canonical_json_bytes([ordinal, key]) + b"\n")
        answers.update(output(key, "daily-max") + output(key, "daily-mean"))
    assert receipt["selected"] == selected.hexdigest()
    assert receipt["reference"] == answers.hexdigest()
    assert receipt["units"] == 10000 and receipt["pairs"] == 20000
    assert receipt["by_claim"] == {
        c: {"attempted": 10000, "completed": 10000, "excluded": 0} for c in ("daily-max", "daily-mean")
    }
    assert receipt["exclusions"] == []
    with pytest.raises(ValidationError):
        check_sample(
            edition,
            trusted,
            readers,
            agreements=agreements,
            results=results,
            evidence=replace(evidence, marker="0" * 64),
            candidate=candidate,
            head=head,
            salt=salt,
            deadline=time.monotonic() + 120,
        )

    artifact = results.parent / "part-000001" / "decisions.tsv.zst"
    artifact.write_bytes(artifact.read_bytes()[:-1])
    with pytest.raises(ValidationError):
        check_sample(
            edition,
            trusted,
            readers,
            agreements=agreements,
            results=results,
            evidence=evidence,
            candidate=candidate,
            head=head,
            salt=salt,
            deadline=time.monotonic() + 120,
        )
