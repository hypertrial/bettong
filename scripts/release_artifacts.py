"""Validate a draft release against an annotated tag's explicit SHA-256 manifest.

This module reads local data only and requires no credentials.
"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

TAG = "v4.2.1"
WHEEL = "bettong-4.2.1-py312-none-macosx_27_0_arm64.whl"


def manifest(tag: str, annotation: str, release: dict) -> dict[str, str]:
    if tag != TAG:
        raise ValueError("invalid tag")
    match = re.fullmatch(r"([0-9a-f]{64})  " + re.escape(WHEEL) + r"\n?", annotation)
    if not match:
        raise ValueError("invalid annotation")
    if release.get("draft") is not True or release.get("tag_name") != tag:
        raise ValueError("release is not matching draft")
    assets = release.get("assets")
    if not isinstance(assets, list) or len(assets) != 1:
        raise ValueError("invalid assets")
    if not isinstance(assets[0], dict) or assets[0].get("name") != WHEEL:
        raise ValueError("asset identity mismatch")
    return {WHEEL: match[1]}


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

    if tag != TAG or not re.fullmatch("[a-f0-9]{40}", commit):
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
    if release.get("target_commitish") != commit:
        raise ValueError("draft target changed")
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
