import hashlib
import importlib.util
from pathlib import Path

import pytest

spec = importlib.util.spec_from_file_location(
    "release_artifacts", Path(__file__).parents[1] / "scripts/release_artifacts.py"
)
assert spec and spec.loader
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


def test_draft_binding_and_refusals(tmp_path):
    names = [
        "bettong-1.2.3-py312-none-macosx_11_0_arm64.whl",
        "bettong-1.2.3-py312-none-manylinux_2_17_x86_64.whl",
        "bettong-1.2.3.tar.gz",
    ]
    for name in names:
        (tmp_path / name).write_bytes(name.encode())
    annotation = "\n".join(f"{hashlib.sha256(n.encode()).hexdigest()}  {n}" for n in names)
    release = {"draft": True, "tag_name": "v1.2.3", "assets": [{"name": n} for n in names]}
    module.validate("v1.2.3", annotation, release, tmp_path)
    for bad in (
        dict(release, draft=False),
        dict(release, tag_name="v1.2.4"),
        dict(release, assets=release["assets"] + [release["assets"][0]]),
    ):
        with pytest.raises(ValueError):
            module.validate("v1.2.3", annotation, bad, tmp_path)
    with pytest.raises(ValueError):
        module.validate("v1.2.3", annotation + "\n" + annotation.splitlines()[0], release, tmp_path)
    (tmp_path / names[0]).write_bytes(b"changed")
    with pytest.raises(ValueError):
        module.validate("v1.2.3", annotation, release, tmp_path)


@pytest.mark.parametrize(
    "fault",
    [
        "none",
        "retag",
        "moved",
        "lightweight",
        "wrong-commit",
        "extra",
        "damaged",
        "bad-length",
        "missing",
        "two-drafts",
    ],
)
def test_download_only_exact_verified_draft(tmp_path, monkeypatch, capsys, fault):
    import json
    import subprocess

    tag, commit, oid = "v3.0.0", "a" * 40, "b" * 40
    names = [
        "bettong-3.0.0-py312-none-macosx_27_0_arm64.whl",
        "bettong-3.0.0-py312-none-manylinux_2_39_x86_64.whl",
        "bettong-3.0.0.tar.gz",
    ]
    annotation = "".join(hashlib.sha256(n.encode()).hexdigest() + "  " + n + "\n" for n in names)
    assets = [dict(id=i + 1, name=name, state="uploaded", size=len(name)) for i, name in enumerate(names)]
    draft = dict(tag_name=tag, draft=True, assets=assets)
    if fault == "bad-length":
        assets[0]["size"] += 1
    if fault == "extra":
        assets.append(dict(id=4, name="../private", size=3, state="uploaded"))
    requests = []

    def read(command):
        path = command[-1]
        if path.endswith("/heads/main"):
            result = {"object": {"sha": "c" * 40 if fault == "moved" else commit}}
        elif path.endswith("/tags/" + tag):
            result = {
                "object": {
                    "type": "commit" if fault == "lightweight" else "tag",
                    "sha": "c" * 40 if fault == "retag" and requests else oid,
                }
            }
        elif path.endswith("/tags/" + oid):
            result = {
                "tag": tag,
                "object": {"type": "commit", "sha": "c" * 40 if fault == "wrong-commit" else commit},
                "message": annotation,
            }
        else:
            assert path.endswith("/releases?per_page=100")
            result = [[] if fault == "missing" else [draft] * (2 if fault == "two-drafts" else 1)]
        return json.dumps(result).encode()

    def download(command, *, stdout, check):
        assert check and "Accept: application/octet-stream" in command
        idx = int(command[-1].split("/")[-1]) - 1
        requests.append(idx)
        data = names[idx].encode()
        stdout.write(data if fault != "damaged" else b"x" * len(data))

    monkeypatch.setattr(subprocess, "check_output", read)
    monkeypatch.setattr(subprocess, "run", download)
    if fault == "none":
        module.fetch("org/repo", tag, commit, tmp_path / "release")
        assert requests == [0, 1, 2] and capsys.readouterr().out.strip() == oid
    else:
        with pytest.raises(ValueError):
            module.fetch("org/repo", tag, commit, tmp_path / "release")
        assert not capsys.readouterr().out
        if fault not in ("bad-length", "damaged", "retag"):
            assert requests == []
