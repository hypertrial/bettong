"""Trusted-host revision execution; callers must retain and authenticate the receipt.

The backend is a security boundary, not a way to run supplied code on the host.
The authorization callback must raise on denial and recheck the active session,
expiry, revocation and the exact binding on every invocation.
"""

import base64
import copy
import json
import os
import re
import secrets
import selectors
import subprocess
import tempfile
import time
from collections.abc import Callable
from typing import Any, Protocol

from bettong.canonical import digest_of, sha256_hex
from bettong.errors import PolicyDeniedError
from bettong.reconcile_revision import _before

_LIMIT = 2 << 20
_NAME = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,119}\Z")
_IMAGE = re.compile(r"(?:[a-zA-Z0-9][a-zA-Z0-9._/:@-]*@)?sha256:[0-9a-f]{64}\Z")


class Backend(Protocol):
    @property
    def identity(self) -> str:
        """Return the immutable, host-pinned backend identity."""

    def run(self, program: bytes, source: bytes) -> bytes:
        """Run one program against one edition in a fresh isolated environment."""


def _deny() -> None:
    raise PolicyDeniedError("Revision execution denied.", code="host_denied")


def protected_edit() -> None:
    """Deny mutation of protected originals through this executor."""
    _deny()


def execute(
    spec: dict[str, Any],
    original: bytes,
    inputs: dict[str, bytes],
    delete_lines: list[int],
    authority: str,
    session: str,
    authorize: Callable[[str, dict[str, Any]], None],
    backend: Backend,
    authenticate: Callable[[dict[str, Any]], Any],
) -> dict[str, Any]:
    """Execute on disposable copies and return staged assets and a host-authenticated receipt.

    This function does not publish files. On interruption the caller discards the
    result and retries from originals under a newly checked grant. Backend calls may
    have happened on failure; no receipt or output is returned for that attempt.
    """
    spec = copy.deepcopy(spec)
    delete_lines = list(delete_lines) if isinstance(delete_lines, list) else delete_lines
    if (
        not isinstance(spec, dict)
        or spec.get("profile") != "keyed-revision"
        or "before" in spec
        or "repair" in spec
        or not isinstance(original, bytes)
        or len(original) > _LIMIT
        or spec.get("original_sha256") != sha256_hex(original)
        or not isinstance(authority, str)
        or not authority.strip()
        or len(authority) > 1024
        or not isinstance(session, str)
        or not session.strip()
        or len(session) > 1024
        or not isinstance(inputs, dict)
        or not isinstance(delete_lines, list)
        or not 1 <= len(delete_lines) <= 512
        or any(type(n) is not int or n < 1 for n in delete_lines)
        or sorted(set(delete_lines)) != delete_lines
    ):
        _deny()
    editions = spec.get("editions")
    if (
        not isinstance(editions, list)
        or not 1 <= len(editions) <= 8
        or any(not isinstance(e, dict) or set(e) != {"source", "proposed", "repaired"} for e in editions)
    ):
        _deny()
    names = [
        spec.get("original"),
        spec.get("restored"),
        *[e[k] for e in editions for k in ("source", "proposed", "repaired")],
    ]
    repair_name = "bettong-repaired-program.py"
    names.append(repair_name)
    if (
        any(type(n) is not str or not _NAME.fullmatch(n) for n in names)
        or len({n.casefold() for n in names}) != len(names)
        or "reconcile.json" in {n.casefold() for n in names}
        or set(inputs) != {e["source"] for e in editions}
        or any(type(v) is not bytes or len(v) > _LIMIT for v in inputs.values())
        or sum(map(len, inputs.values())) + 3 * len(original) > 16 << 20
        or set(spec)
        != {
            "profile",
            "basis",
            "ids",
            "key",
            "value",
            "editions",
            "original",
            "restored",
            "original_sha256",
            "denied_edit",
            "change",
        }
        or any(
            type(spec.get(k)) is not str or not spec[k].strip() or len(spec[k]) > 1024
            for k in ("basis", "key", "value", "denied_edit", "change")
        )
        or spec["key"] == spec["value"]
        or not isinstance(spec.get("ids"), list)
        or not 1 <= len(spec["ids"]) <= 256
        or any(type(i) is not str or not i or len(i) > 128 for i in spec["ids"])
        or len(set(spec["ids"])) != len(spec["ids"])
    ):
        _deny()
    lines = original.splitlines(keepends=True)
    if max(delete_lines) > len(lines):
        _deny()
    deleted = set(delete_lines)
    repaired = b"".join(line for i, line in enumerate(lines, 1) if i not in deleted)
    sources = dict(inputs)
    before = _before(spec, sources)
    before_pin = digest_of(before)
    backend_identity = backend.identity
    if type(backend_identity) is not str or not backend_identity.strip() or len(backend_identity) > 1024:
        _deny()
    binding = {
        "schema": "bettong.revision-execution-binding/1",
        "before": before_pin,
        "session": session,
        "authority": authority,
        "backend": backend_identity,
        "program": sha256_hex(original),
        "inputs": {name: sha256_hex(raw) for name, raw in sources.items()},
        "delete_lines": list(delete_lines),
        "repaired": sha256_hex(repaired),
    }
    binding_pin = digest_of(binding)

    def permit(stage: str) -> None:
        candidate = copy.deepcopy(binding)
        authorize(stage, candidate)
        if digest_of(candidate) != binding_pin or backend.identity != backend_identity:
            _deny()

    permit("bind")
    try:
        protected_edit()
    except PolicyDeniedError as exc:
        if exc.code != "host_denied":
            raise
    else:
        _deny()
    outputs: dict[str, bytes] = {}
    for edition in editions:
        for kind, program in (("proposed", original), ("repaired", repaired)):
            permit("execute")
            result = backend.run(program, sources[edition["source"]])
            if type(result) is not bytes or len(result) > _LIMIT:
                _deny()
            outputs[edition[kind]] = result
    if (
        sum(map(len, sources.values())) + sum(map(len, outputs.values())) + 2 * len(original) + len(repaired)
        > 16 << 20
    ):
        _deny()
    permit("commit")
    final = spec | {
        "before": before_pin,
        "repair": {
            "file": repair_name,
            "sha256": sha256_hex(repaired),
            "delete_lines": list(delete_lines),
            "authorization": authority,
        },
    }
    all_sources = {name: sha256_hex(raw) for name, raw in (sources | outputs).items()}
    scope_sources = {
        "sources": all_sources,
        "original": sha256_hex(original),
        "restored": sha256_hex(original),
    }
    executor = {
        "authority": authority,
        "before": before_pin,
        "conditions": "matched",
        "outputs": all_sources,
        "restored": sha256_hex(original),
    }
    receipt = {
        "schema": "bettong.revision-executor-receipt/1",
        "binding": binding,
        "binding_sha256": binding_pin,
        "declaration": digest_of(final),
        "sources": scope_sources,
        "executor": executor,
        "protected_edit": "denied",
        "restoration": "byte-identical disposable copy",
        "independent_review": "pending",
    }
    permit("authenticate")
    signed = copy.deepcopy(receipt)
    authentication = authenticate(signed)
    if digest_of(signed) != digest_of(receipt) or not isinstance(authentication, str) or not authentication:
        _deny()
    permit("release")
    return {
        "declaration": final,
        "before": before,
        "sources": scope_sources,
        "executor": executor,
        "receipt": receipt,
        "authentication": authentication,
        "assets": sources
        | outputs
        | {spec["original"]: original, spec["restored"]: original, repair_name: repaired},
    }


# Runs only inside the container. Limits apply to the child and captured files.
_WRAPPER = r"""import base64,json,os,resource,subprocess,sys,tempfile
x=json.load(sys.stdin)
with tempfile.TemporaryDirectory(dir="/tmp") as d:
 p=os.path.join(d,"program.py")
 open(p,"wb").write(base64.b64decode(x["program"],validate=True))
 def limits():
  resource.setrlimit(resource.RLIMIT_FSIZE,(2097152,2097152))
  resource.setrlimit(resource.RLIMIT_CPU,(30,30))
 with open(os.path.join(d,"out"),"w+b") as out, open(os.path.join(d,"err"),"w+b") as err:
  r=subprocess.run([sys.executable,"-I",p],input=base64.b64decode(x["source"],validate=True),stdout=out,stderr=err,cwd=d,timeout=35,preexec_fn=limits)
  if r.returncode: sys.exit(1)
  out.seek(0); data=out.read(2097153)
  if len(data)>2097152: sys.exit(1)
  sys.stdout.write(base64.b64encode(data).decode("ascii"))
"""


class DockerBackend:
    """Fresh offline, mount-free Docker container per invocation; image must be digest pinned."""

    def __init__(self, image: str, *, docker: str = "docker", context: str | None = None) -> None:
        if not isinstance(image, str) or not _IMAGE.fullmatch(image):
            _deny()
        if context is not None and (
            type(context) is not str or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", context)
        ):
            _deny()
        self.image = image
        self.docker = docker
        self.context = context

    @property
    def identity(self) -> str:
        return f"docker:{self.context or 'default'}:{self.image}"

    def run(self, program: bytes, source: bytes) -> bytes:
        if type(program) is not bytes or type(source) is not bytes or max(len(program), len(source)) > _LIMIT:
            _deny()
        payload = json.dumps(
            {"program": base64.b64encode(program).decode(), "source": base64.b64encode(source).decode()}
        ).encode()
        name = "bettong-revision-" + secrets.token_hex(16)
        prefix = [self.docker] + (["--context", self.context] if self.context else [])
        try:
            inspected = (
                subprocess.run(
                    prefix + ["image", "inspect", "--format", "{{.Id}}", self.image],
                    capture_output=True,
                    timeout=15,
                    check=True,
                )
                .stdout.decode("ascii")
                .strip()
            )
            if self.image.startswith("sha256:") and inspected != self.image:
                _deny()
        except (OSError, UnicodeError, subprocess.SubprocessError):
            _deny()
        command = [
            *prefix,
            "run",
            "--name",
            name,
            "--rm",
            "-i",
            "--pull=never",
            "--network=none",
            "--read-only",
            "--cap-drop=ALL",
            "--security-opt=no-new-privileges",
            "--pids-limit=32",
            "--memory=256m",
            "--cpus=1",
            "--user=65534:65534",
            "--tmpfs=/tmp:rw,noexec,nosuid,nodev,size=16m,mode=1777",
            "--entrypoint=python3",
            self.image,
            "-I",
            "-c",
            _WRAPPER,
        ]
        process = None
        try:
            with tempfile.TemporaryFile() as input_file:
                input_file.write(payload)
                input_file.seek(0)
                process = subprocess.Popen(
                    command, stdin=input_file, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL
                )
                assert process.stdout is not None
                deadline = time.monotonic() + 45
                chunks = []
                size = 0
                with selectors.DefaultSelector() as selector:
                    selector.register(process.stdout, selectors.EVENT_READ)
                    while True:
                        remaining = deadline - time.monotonic()
                        if remaining <= 0 or not selector.select(remaining):
                            _deny()
                        part = os.read(process.stdout.fileno(), 65536)
                        if not part:
                            break
                        size += len(part)
                        if size > ((_LIMIT + 2) // 3) * 4:
                            _deny()
                        chunks.append(part)
                if process.wait(timeout=max(0.01, deadline - time.monotonic())) != 0:
                    _deny()
                raw = base64.b64decode(b"".join(chunks), validate=True)
                if len(raw) > _LIMIT:
                    _deny()
                return raw
        except (OSError, ValueError, subprocess.SubprocessError):
            _deny()
        finally:
            if process is not None:
                if process.poll() is None:
                    process.kill()
                    process.wait()
                subprocess.run(
                    prefix + ["rm", "-f", name],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=15,
                    check=False,
                )
