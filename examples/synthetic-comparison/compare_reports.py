"""Reproduce a tie from a frozen, synthetic three-report instrument panel."""

import csv
import hashlib
import io
import sys
from pathlib import Path

from bettong.projection import record, replay

FRAME = ("target", "first", "second")
SOURCE = b"target,10,20,30\nfirst,10,20,40\nsecond,10,20,30\n"


def panel(source: bytes) -> bytes:
    """Two parsers for this fixture's simple unquoted integer format."""
    if not source.endswith(b"\n"):
        raise ValueError("Incomplete panel")
    primary = []
    for line in source.split(b"\n")[:-1]:
        key, *fields = line.decode("ascii").split(",")
        primary.append((key, tuple(fields), tuple(int(item) for item in fields)))
    secondary = []
    for name, length, width, control in csv.reader(io.StringIO(source.decode("ascii")), strict=True):
        secondary.append((name, (length, width, control), (int(length), int(width), int(control))))
    return record(
        FRAME,
        primary,
        secondary,
        names=("length", "width", "control"),
        units=("mm", "mm", "mm"),
        fields=2,
        sources=(("panel", hashlib.sha256(source).hexdigest()),),
    )


if __name__ == "__main__":
    data = panel(SOURCE)
    digest = hashlib.sha256(data).hexdigest()
    result = replay(data, digest)
    if result.matches != ("first", "second") or result.differences != ((0, 0, -10), (0, 0, 0)):
        raise ValueError("Unexpected synthetic result")
    with Path(sys.argv[1]).open("xb") as output:
        output.write(data)
    print(digest)
