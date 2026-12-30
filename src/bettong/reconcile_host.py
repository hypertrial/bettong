"""Trusted-side dispatch for an externally isolated reconciliation operator.

This module is not a sandbox. The host must prevent the operator from accessing
its process, case directory, vault, and grant file by an independent boundary.
"""

import os
import re
import stat
import threading
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from bettong import reconcile
from bettong.canonical import digest_of, loads_strict
from bettong.errors import PolicyDeniedError

_LOCK = threading.Lock()
_PIN = re.compile(r"[0-9a-f]{64}\Z")
_STAGES = frozenset({"investigate", "verify", "handoff"})


def _denied() -> PolicyDeniedError:
    return PolicyDeniedError("Host authorization denied.", code="host_denied")


def _private(path: Path, *, directory: bool) -> None:
    info = path.lstat()
    kind = stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode)
    if not kind or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise _denied()
    if not directory and info.st_nlink != 1:
        raise _denied()


@dataclass(frozen=True)
class HostCase:
    """Host-configured paths and independently pinned scope, never operator supplied."""

    case: Path
    vault: Path
    grant: Path
    ref: str
    plan: str
    freeze: str
    members: tuple[str, ...]
    policy: dict[str, object] | None = None
    # The trusted supervisor supplies the active isolated session ID on every access.
    isolated_session: Callable[[], str | None] | None = None
    # Authenticates host-retained receipts and returns them; never operator supplied.
    revision_receipts: Callable[[], list[dict[str, object]]] | None = None

    def authorize(self, stage: str, plan: str, freeze: str) -> str:
        """Re-read the host grant at every boundary, including after process restart."""
        try:
            session = self.isolated_session() if self.isolated_session else None
            if type(session) is not str or not session.strip():
                raise _denied()
            if stage not in _STAGES or plan != self.plan or freeze != self.freeze:
                raise _denied()
            if not _PIN.fullmatch(plan) or not _PIN.fullmatch(freeze):
                raise _denied()
            if not self.grant.is_absolute():
                raise _denied()
            fd = os.open(self.grant, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(fd, "rb") as stream:
                info = os.fstat(stream.fileno())
                if (
                    not stat.S_ISREG(info.st_mode)
                    or info.st_uid != os.getuid()
                    or info.st_mode & 0o077
                    or info.st_nlink != 1
                    or info.st_size > 65536
                ):
                    raise _denied()
                raw = stream.read(65537)
                if len(raw) > 65536:
                    raise _denied()
                grant = loads_strict(raw)
            if not isinstance(grant, dict) or set(grant) - {"revision_receipts"} != {
                "schema",
                "operation",
                "session",
                "policy",
                "members",
                "plan",
                "freeze",
                "expires",
                "revoked",
            }:
                raise _denied()
            expiry = grant["expires"]
            if not isinstance(expiry, str) or not expiry.endswith("Z"):
                raise _denied()
            until = datetime.fromisoformat(expiry[:-1] + "+00:00")
            if (
                grant["schema"] != "bettong.host-grant/1"
                or grant["operation"] != "reconcile"
                or grant["session"] != session
                or self.policy is None
                or grant["policy"] != digest_of(self.policy)
                or grant["members"] != list(self.members)
                or not self.members
                or len(set(self.members)) != len(self.members)
                or grant["plan"] != plan
                or grant["freeze"] != freeze
                or grant["revoked"] is not False
                or datetime.now(UTC) >= until
            ):
                raise _denied()
            jobs = self.policy.get("jobs")
            if not isinstance(jobs, list) or not jobs:
                raise _denied()
            included = set()
            from bettong.reconcile_obligations import _text

            for job in jobs:
                if not isinstance(job, dict) or not all(
                    _text(job.get(key)) for key in ("id", "authority", "selection", "units", "interpretation")
                ):
                    raise _denied()
                for member in job["members"]:
                    if not isinstance(member, dict) or not all(
                        _text(member.get(key)) for key in ("id", "authority", "basis")
                    ):
                        raise _denied()
                    if member["decision"] == "included":
                        included.add(member["id"])
                    elif member["decision"] != "excluded":
                        raise _denied()
            if included != set(self.members):
                raise _denied()
            revision_jobs = [j for j in jobs if "executor" in j]
            if revision_jobs:
                if self.revision_receipts is None or type(grant.get("revision_receipts")) is not list:
                    raise _denied()
                try:
                    receipts = self.revision_receipts()
                except Exception:
                    raise _denied() from None
                if not isinstance(receipts, list) or len(receipts) != len(revision_jobs):
                    raise _denied()
                if [digest_of(r) for r in receipts] != grant["revision_receipts"]:
                    raise _denied()
                # Avoid reconcile._read: its access hook calls back into authorize.
                fd = os.open(self.case / "reconcile.json", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
                with os.fdopen(fd, "rb") as stream:
                    info = os.fstat(stream.fileno())
                    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > 65536:
                        raise _denied()
                    declaration = loads_strict(stream.read(65537))
                if digest_of(declaration) != self.policy["declaration"]:
                    raise _denied()
                if declaration.get("profile") == "suite":
                    from bettong.reconcile_suite import _jobs

                    specs = [spec for _, spec in _jobs(declaration)]
                else:
                    specs = [declaration]
                if not isinstance(specs, list) or len(specs) != len(jobs):
                    raise _denied()
                if any(
                    (spec.get("profile") == "keyed-revision") != ("executor" in job)
                    for spec, job in zip(specs, jobs, strict=True)
                ):
                    raise _denied()
                selected = [spec for spec, job in zip(specs, jobs, strict=True) if "executor" in job]
                for receipt, job, spec in zip(receipts, revision_jobs, selected, strict=True):
                    if not isinstance(receipt, dict) or not isinstance(spec, dict):
                        raise _denied()
                    binding = receipt.get("binding")
                    repair = spec.get("repair")
                    if not isinstance(binding, dict) or not isinstance(repair, dict):
                        raise _denied()
                    if (
                        spec.get("profile") != "keyed-revision"
                        or receipt.get("schema") != "bettong.revision-executor-receipt/1"
                        or receipt.get("binding_sha256") != digest_of(binding)
                        or receipt.get("declaration") != digest_of(spec)
                        or receipt.get("sources") != job.get("sources")
                        or receipt.get("executor") != job.get("executor")
                        or binding.get("session") != session
                        or binding.get("authority") != job["executor"]["authority"]
                        or binding.get("authority") != repair.get("authorization")
                        or job["executor"].get("before") != spec.get("before")
                        or job["executor"].get("conditions") != "matched"
                        or job["executor"].get("outputs") != job["sources"]["sources"]
                        or job["executor"].get("restored") != spec.get("original_sha256")
                        or job["sources"].get("original") != spec.get("original_sha256")
                        or job["sources"].get("restored") != spec.get("original_sha256")
                        or binding.get("before") != spec.get("before")
                        or binding.get("program") != spec.get("original_sha256")
                        or binding.get("delete_lines") != repair.get("delete_lines")
                        or binding.get("repaired") != repair.get("sha256")
                        or binding.get("inputs")
                        != {e["source"]: job["sources"]["sources"][e["source"]] for e in spec["editions"]}
                        or receipt.get("protected_edit") != "denied"
                        or receipt.get("restoration") != "byte-identical disposable copy"
                    ):
                        raise _denied()
            else:
                if "revision_receipts" in grant:
                    raise _denied()
                if self.policy.get("schema") == "bettong.scope/1":
                    fd = os.open(self.case / "reconcile.json", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
                    with os.fdopen(fd, "rb") as stream:
                        info = os.fstat(stream.fileno())
                        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > 65536:
                            raise _denied()
                        declaration = loads_strict(stream.read(65537))
                    if digest_of(declaration) != self.policy["declaration"]:
                        raise _denied()
                    if declaration.get("profile") == "suite":
                        from bettong.reconcile_suite import _jobs

                        specs = [spec for _, spec in _jobs(declaration)]
                    else:
                        specs = [declaration]
                    if any(spec.get("profile") == "keyed-revision" for spec in specs):
                        raise _denied()

            return str(grant["policy"])
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            raise _denied() from None

    def run(self, *, resume: bool = False) -> dict[str, str]:
        """Run the one fixed workflow and return an opaque operator response."""
        try:
            self.authorize("investigate", self.plan, self.freeze)
            _private(self.case, directory=True)
            _private(self.vault, directory=True)
            if not all(path.is_absolute() for path in (self.case, self.vault, self.grant)):
                raise _denied()
            case = self.case.resolve(strict=True)
            vault = self.vault.resolve(strict=True)
            if case == vault or case in vault.parents or vault in case.parents:
                raise _denied()
            from bettong import reconcile_workflow

            # The workflow uses cwd for source resolution. Serialize process-wide changes.
            with _LOCK:
                previous = Path.cwd()

                def check_active() -> None:
                    self.authorize("investigate", self.plan, self.freeze)

                token = reconcile._ACCESS.set(check_active)
                try:
                    os.chdir(case)
                    # The workflow validates decisions before resolving sources and
                    # checks the resolved bindings against this grant before use.
                    reconcile_workflow.run(
                        vault, self.ref, resume=resume, authorize=self.authorize, policy=self.policy
                    )
                    self.authorize("handoff", self.plan, self.freeze)
                finally:
                    reconcile._ACCESS.reset(token)
                    os.chdir(previous)
        except Exception:
            # Never return source names, values, exception text, or host paths.
            return {"status": "unavailable"}
        return {"status": "complete"}


def pending() -> dict[str, str]:
    """Return the same view before a freeze, independent of protected inputs."""
    return {"status": "pending"}
