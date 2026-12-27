"""Publish one committed private corrected edition and advance its pointer."""

import os
import time
from pathlib import Path
from typing import Any

from bettong import stream_delivery, stream_edition, stream_transfer
from bettong.canonical import digest_of, sync_directory
from bettong.store import Store
from bettong.stream import _hash, _require


def release(
    store: Store,
    destination: Path,
    edition: dict[str, Any],
    outputs: dict[str, str],
    deadline: float,
    *,
    previous: str,
    previous_delivery: Path,
    previous_destination: str,
) -> None:
    """Publish an already committed correction, preserving its prior delivery."""
    store.require_writer()
    _require(_hash(previous) and _hash(previous_destination) and _hash(outputs["edition"]))
    digest = outputs["edition"]
    stage = stream_edition._staging(destination, digest)
    prior = store.get_asset(previous)
    _require(
        previous != digest
        and digest_of(prior) == previous
        and digest_of(edition) == digest
        and store.get_asset(digest) == edition
        and prior["status"] == "promoted"
        and edition["schema"] == "bettong.hourly-corrected-edition/1"
        and edition["status"] == "promoted"
        and edition["claim"]["csv_delivery"] == "on-demand-v1"
        and edition["bindings"]["supersedes"] == previous
        and edition["claim"]["supersedes"] == prior["claim_digest"]
        and outputs["claim"] == edition["claim_digest"]
        and destination != stage
        and not destination.name.startswith(".bettong-")
        and not destination.is_relative_to(store.root)
        and not store.root.is_relative_to(destination)
        and not destination.is_relative_to(previous_delivery)
        and not previous_delivery.is_relative_to(destination)
        and not stage.is_relative_to(previous_delivery)
        and not previous_delivery.is_relative_to(stage)
        and stream_edition._destination(destination) == outputs["destination"]
        and stream_edition._destination(previous_delivery) == previous_destination
        and store.get_pointer("latest") is None
        and store.get_pointer("candidate") is None
        and time.monotonic() < deadline
    )
    current = store.get_pointer("stream_latest")
    _require(current in (previous, digest))
    stream_delivery.check(previous_delivery, prior, deadline=deadline)
    if not os.path.lexists(destination):
        _require(current == previous)
        stream_delivery.check(stage, edition, deadline=deadline)
        _require(
            stream_edition._destination(destination) == outputs["destination"]
            and stream_edition._destination(previous_delivery) == previous_destination
            and store.get_pointer("stream_latest") == previous
        )
        stream_transfer._publish(stage, destination)
    _require(not os.path.lexists(stage))
    sync_directory(destination.parent)
    stream_delivery.check(destination, edition, deadline=deadline)
    stream_delivery.check(previous_delivery, prior, deadline=deadline)
    _require(
        stream_edition._destination(destination) == outputs["destination"]
        and stream_edition._destination(previous_delivery) == previous_destination
        and store.get_pointer("stream_latest") == current
        and store.get_pointer("latest") is None
        and store.get_pointer("candidate") is None
        and time.monotonic() < deadline
    )
    if current == previous:
        store.set_pointer(
            "stream_latest", digest, lambda saved: digest_of(saved) == digest and saved == edition
        )
    _require(store.get_pointer("stream_latest") == digest)
    stream_delivery.check(previous_delivery, prior, deadline=deadline)
    stream_delivery.check(destination, edition, deadline=deadline)
    _require(
        stream_edition._destination(destination) == outputs["destination"]
        and stream_edition._destination(previous_delivery) == previous_destination
        and store.get_pointer("stream_latest") == digest
        and store.get_pointer("latest") is None
        and store.get_pointer("candidate") is None
        and time.monotonic() < deadline
    )
