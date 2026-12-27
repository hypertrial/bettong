"""Validate a draft release against an annotated tag's explicit SHA-256 manifest.

This module reads local data only and requires no credentials.
"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

VERSION = re.compile(r"v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\Z")
DIGEST = re.compile(r"[0-9a-f]{64}\Z")


def manifest(tag: str, annotation: str, release: dict) -> dict[str, str]:
    match = VERSION.fullmatch(tag)
    if not match:
        raise ValueError("invalid tag")
    version = tag[1:]
    # Deliberately strict: annotation consists exclusively of three checksum lines.
    entries = annotation.splitlines()
    expected: dict[str, str] = {}
    for line in entries:
        parts = line.split("  ")
        if len(parts) != 2 or not DIGEST.fullmatch(parts[0]):
            raise ValueError("invalid annotation")
        digest, name = parts
        if name in expected or Path(name).name != name:
            raise ValueError("duplicate or unsafe filename")
        expected[name] = digest
    mac = re.compile(rf"bettong-{re.escape(version)}-py312-none-macosx_[0-9]+_[0-9]+_arm64\.whl\Z")
    linux = re.compile(rf"bettong-{re.escape(version)}-py312-none-manylinux_[0-9]+_[0-9]+_x86_64\.whl\Z")
    names = set(expected)
    if (
        len(names) != 3
        or f"bettong-{version}.tar.gz" not in names
        or sum(bool(mac.fullmatch(n)) for n in names) != 1
        or sum(bool(linux.fullmatch(n)) for n in names) != 1
    ):
        raise ValueError("invalid artifact set")
    if release.get("draft") is not True or release.get("tag_name") != tag:
        raise ValueError("release is not matching draft")
    assets = release.get("assets")
    if not isinstance(assets, list) or len(assets) != 3:
        raise ValueError("invalid assets")
    asset_names = [a.get("name") for a in assets if isinstance(a, dict)]
    if len(asset_names) != 3 or len(set(asset_names)) != 3 or set(asset_names) != names:
        raise ValueError("asset identity mismatch")
    return expected


def validate(tag: str, annotation: str, release: dict, directory: Path) -> None:
    expected = manifest(tag, annotation, release)
    if {p.name for p in directory.iterdir()} != set(expected):
        raise ValueError("download set mismatch")
    for name, digest in expected.items():
        path = directory / name
        if path.is_symlink() or not path.is_file():
            raise ValueError("invalid artifact file")
        with path.open("rb") as f:
            actual = hashlib.file_digest(f, "sha256").hexdigest()
        if actual != digest:
            raise ValueError("artifact digest mismatch")


def fetch(repo: str, tag: str, commit: str, directory: Path) -> None:
    """Only download prevalidated asset IDs. Never run the incoming files."""
    import subprocess

    def api(path: str) -> dict:
        return json.loads(subprocess.check_output(["gh", "api", f"repos/{repo}/{path}"]))

    def binding() -> str:
        ref = api("git/ref/tags/" + tag)["object"]
        if ref["type"] != "tag" or api("git/ref/heads/main")["object"]["sha"] != commit:
            raise ValueError("expected annotated tag on main")
        return ref["sha"]

    if not VERSION.fullmatch(tag) or not re.fullmatch("[a-f0-9]{40}", commit):
        raise ValueError("unexpected ref")
    oid = binding()
    obj = api("git/tags/" + oid)
    if obj["tag"] != tag or obj["object"]["type"] != "commit" or obj["object"]["sha"] != commit:
        raise ValueError("tag target changed")
    annotation = obj["message"]
    pages = json.loads(
        subprocess.check_output(["gh", "api", "--paginate", "--slurp", f"repos/{repo}/releases?per_page=100"])
    )
    (release,) = [r for page in pages for r in page if r["tag_name"] == tag and r["draft"] is True]
    manifest(tag, annotation, release)
    directory.mkdir()
    for asset in release["assets"]:
        asset_id = asset["id"]
        if (
            type(asset_id) is not int
            or asset_id <= 0
            or asset["state"] != "uploaded"
            or not 0 < asset["size"] <= 512 * 1024**2
        ):
            raise ValueError("invalid asset metadata")
        with (directory / asset["name"]).open("xb") as out:
            subprocess.run(
                [
                    "gh",
                    "api",
                    "-H",
                    "Accept: application/octet-stream",
                    f"repos/{repo}/releases/assets/{asset_id}",
                ],
                stdout=out,
                check=True,
            )
            if out.tell() != asset["size"]:
                raise ValueError("wrong size")
    validate(tag, annotation, release, directory)
    if binding() != oid:
        raise ValueError("tag moved")
    print(oid)


if __name__ == "__main__":
    import os

    fetch(
        os.environ["GITHUB_REPOSITORY"],
        os.environ["GITHUB_REF_NAME"],
        os.environ["GITHUB_SHA"],
        Path("release"),
    )
