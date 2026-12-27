import hashlib
import time
from pathlib import Path

import pytest

from bettong import stream_corrected_files, stream_transfer
from bettong.canonical import digest_of
from bettong.errors import ValidationError


def test_blocked_qualification_assets_survive_retry_and_transport(tmp_path: Path) -> None:
    sources = tmp_path / "source"
    sources.mkdir(mode=0o700)
    inventory: dict[str, Path] = {}

    def create(data: bytes) -> str:
        sha = hashlib.sha256(data).hexdigest()
        path = sources / (sha + ".json")
        path.write_bytes(data)
        path.chmod(0o600)
        return sha

    blocked_review = create(b"blocked review")
    blocked_qualification = create(b"blocked qualification")
    successful_review = create(b"successful review")
    successful_qualification = create(b"successful qualification")
    ledger = sources / "ledger"
    ledger.write_bytes(b"ledger")
    ledger.chmod(0o600)
    inventory["ledger.jsonl"] = ledger

    def asset(sha: str) -> None:
        inventory["assets/" + sha + ".json"] = sources / (sha + ".json")

    events = [
        {"phase": "qualify_investigation", "status": "blocked", "outputs": {"review": "old"}},
        {"phase": "open_correction", "status": "ok", "outputs": {}},
        {
            "phase": "qualify_investigation",
            "status": "blocked",
            "outputs": {
                "review": blocked_review,
                "stream_qualification": blocked_qualification,
                "qualify_investigation_charge": "charge",
            },
        },
        {
            "phase": "qualify_investigation",
            "status": "ok",
            "outputs": {
                "review": successful_review,
                "stream_qualification": successful_qualification,
            },
        },
    ]
    deadline = time.monotonic() + 30
    stream_corrected_files._blocked_assets(events, asset, deadline)
    asset(successful_review)
    asset(successful_qualification)
    assert len(inventory) == 5
    trusted = digest_of(stream_transfer.snapshot(inventory, deadline=deadline))
    output = tmp_path / "portable"
    stream_transfer.export(inventory, output, trusted=trusted, deadline=deadline, reserve=lambda _: None)
    checked = stream_transfer.verify(output, trusted=trusted, deadline=deadline)
    assert checked["assets/" + blocked_review + ".json"]["sha256"] == blocked_review
    assert checked["assets/" + blocked_qualification + ".json"]["sha256"] == blocked_qualification
    (output / "assets" / (blocked_review + ".json")).unlink()
    with pytest.raises(ValidationError):
        stream_transfer.verify(output, trusted=trusted, deadline=deadline)
