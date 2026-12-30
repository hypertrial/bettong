"""Trusted-side, resumable reconciliation. The external directory is a trust root, not a sandbox."""

import fcntl
import os
import re
import stat
import tempfile
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from bettong import reconcile, reconcile_index
from bettong import reconcile_handoff as handoff
from bettong.canonical import canonical_json_bytes, digest_of, loads_strict
from bettong.errors import BettongError, BlockedError, PolicyDeniedError
from bettong.store import guard_git_destination

type Document = dict[str, Any]
type Grant = Callable[[str, str, str], str | None]
_ACTIONS = {
    "frozen": "investigate",
    "investigated": "verify",
    "replayed": "verify",
    "handed_off": "independent review",
}


@contextmanager
def _locked(vault: Path, ref: str) -> Iterator[Path]:
    """Lock a pre-existing, private host vault. No path components come from source data."""
    if not isinstance(ref, str) or not re.fullmatch("[a-z][a-z0-9_-]{0,47}", ref):
        from bettong.reconcile_declaration import DeclarationError

        raise DeclarationError("reference_invalid")
    try:
        info = vault.lstat()
        root = vault.resolve(strict=True)
        if (
            not stat.S_ISDIR(info.st_mode)
            or info.st_mode & 0o077
            or info.st_uid != os.getuid()
            or root.is_relative_to(Path.cwd())
            or Path.cwd().is_relative_to(root)
        ):
            raise reconcile._invalid()
        guard_git_destination(root)
        fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            if not os.path.samestat(info, os.fstat(fd)):
                raise reconcile._mismatch()
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise BlockedError("Vault busy.", code="vault_busy", retryable=True) from None
            yield root / (ref + ".json")
        finally:
            os.close(fd)
    except OSError:
        raise reconcile._mismatch() from None


def _write(path: Path, data: Document) -> None:
    raw = canonical_json_bytes({"record": data, "sha256": digest_of(data)})
    if len(raw) > reconcile._MAX_ASSET:
        raise reconcile._invalid()
    fd, temp = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, path)
    finally:
        Path(temp).unlink(missing_ok=True)


def _read(path: Path) -> Document:
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise reconcile._mismatch()
    envelope = loads_strict(reconcile._read(path, reconcile._MAX_ASSET))
    if not isinstance(envelope, dict) or not isinstance(envelope.get("record"), dict):
        raise reconcile._mismatch()
    data: Document = envelope["record"]
    if (
        digest_of(data) != envelope.get("sha256")
        or data.get("schema") != "bettong.workflow/1"
        or data.get("ref") != path.stem
        or data.get("state") not in _ACTIONS
        or data.get("case") != digest_of(str(Path.cwd()))
    ):
        raise reconcile._mismatch()
    return data


def _state(data: Document) -> Document:
    return {
        k: data[k]
        for k in (
            "ref",
            "plan",
            "freeze",
            "state",
            "evidence",
            "report",
            "index",
            "blocked",
            "scope",
            "exploratory",
        )
        if k in data
    } | {
        "schema": "bettong.workflow-status/1",
        "next_action": "Resolve blocker and resume" if "blocked" in data else _ACTIONS[data["state"]],
        "qualification": "pending",
        "independent_review": "pending",
    }


def status(vault: Path, ref: str) -> Document:
    """Describe retained pins, without asserting a fresh verification."""
    with _locked(vault, ref) as path:
        return _state(_read(path)) | {"mode": "stored receipt"}


def _access(data: Document, authorize: Grant | None, stage: str) -> None:
    if data.get("grant_required") is not False:
        if authorize is None:
            raise PolicyDeniedError("Host authorization required.", code="host_denied")
        if authorize(stage, data["plan"], data["freeze"]) != data["policy"]:
            raise PolicyDeniedError("Host authorization mismatch.", code="host_denied")


def lookup(vault: Path, ref: str, *, authorize: Grant | None = None, **selectors: Any) -> Document:
    with _locked(vault, ref) as path:
        data = _read(path)
        if authorize is not None and data.get("grant_required") is False:
            raise PolicyDeniedError("Protected receipt required.", code="host_denied")
        _access(data, authorize, "handoff")
        if data["state"] != "handed_off" or "blocked" in data:
            raise reconcile._mismatch()
        result = reconcile_index.lookup(
            data["plan"],
            data["evidence"],
            data["report"],
            data["index"],
            identity=data["identity"],
            **selectors,
        )
        _access(data, authorize, "handoff")
        return result


def _check(data: Document) -> Document:
    document = handoff.record(data["plan"])
    handoff.check_freeze(document, data["freeze"])
    return document


def run(
    vault: Path,
    ref: str,
    *,
    resume: bool = False,
    authorize: Grant | None = None,
    policy: Document | None = None,
    exploratory: bool = False,
) -> Document:
    """Start once, or resume a committed stage. Always redo proof replay on a new request."""
    from bettong.reconcile_obligations import decisions, prepare, reconcile_findings

    if exploratory == (policy is not None):
        raise BlockedError("Specify scope or explicit exploration.", code="scope_required")
    if policy is not None:
        declaration = loads_strict(reconcile._read(Path("reconcile.json"), 65536))
        if not isinstance(declaration, dict) or not isinstance(policy, dict):
            raise reconcile._invalid()
        review = decisions(policy, declaration)
        if review["state"] == "awaiting_decisions":
            raise BlockedError(
                "Unresolved decisions.",
                code="scope_required",
                next_action="Review the supplied scope with bettong prepare --scope FILE.",
            )
    with _locked(vault, ref) as path:
        if resume:
            data = _read(path)
            if policy is not None and authorize is not None and data.get("grant_required") is not True:
                raise PolicyDeniedError("Protected receipt required.", code="host_denied")
            _access(data, authorize, "investigate")
            try:
                if data.get("policy") != digest_of(policy):
                    raise reconcile._mismatch()
                document = _check(data)
                if data["state"] == "handed_off":
                    reconcile_index.lookup(
                        data["plan"], data["evidence"], data["report"], data["index"], limit=1
                    )
                    links = data["links"]
                    root = Path.cwd() / (".bettong-" + data["plan"])
                    reconcile._asset(root / links, links)
                obligations = prepare(document, policy)
                if data.get("obligations") != digest_of(obligations):
                    raise reconcile._mismatch()
            except (BettongError, OSError) as exc:
                failure = exc if isinstance(exc, BettongError) else reconcile._mismatch()
                _write(path, data | {"blocked": failure.code})
                raise failure from None
        else:
            if path.exists() or path.is_symlink():
                raise BlockedError(
                    "Reference already in use.",
                    code="reference_exists",
                    next_action="Resume this reference or use a new one.",
                )
            _, document = handoff._resolve(False)
            if policy is not None and authorize is not None:
                # A protected grant names an existing freeze. Never recreate a lost receipt.
                if authorize("investigate", document["plan"], digest_of(document)) != digest_of(policy):
                    raise PolicyDeniedError("Host authorization mismatch.", code="host_denied")
                handoff.check_freeze(document, digest_of(document))
            obligations = prepare(document, policy)
        plan = document["plan"]
        frozen = digest_of(document)
        if not resume:
            if policy is None or authorize is None:
                handoff._save(plan, document)
            handoff.check_freeze(document, frozen)
            data = {
                "schema": "bettong.workflow/1",
                "ref": ref,
                "exploratory": exploratory,
                "case": digest_of(str(Path.cwd())),
                "plan": plan,
                "freeze": frozen,
                "bindings": [digest_of(b) for b in document["bindings"]],
                "declaration": digest_of(document["declaration"]),
                "policy": digest_of(policy),
                "obligations": digest_of(obligations),
                "grant_required": policy is not None and authorize is not None,
                "state": "frozen",
                "scope": "supplied snapshot"
                if not policy or not all("inventory" in job for job in policy["jobs"])
                else "external inventory pending independent review",
            }
            _write(path, data)

        def permit(stage: str) -> None:
            if data["grant_required"]:
                _access(data, authorize, stage)
            elif authorize is not None:
                authorize(stage, plan, frozen)
            handoff.check_freeze(document, frozen)

        def advance(state: str, **pins: Any) -> None:
            nonlocal data
            updated = data | pins | {"state": state}
            updated.pop("blocked", None)
            reconcile._authorize_access()
            _write(path, updated)
            data = updated

        try:
            if data["state"] == "frozen":
                permit("investigate")
                first = reconcile.run("investigate", plan=plan)
                if first["plan"] != plan or first["mode"] != "computed":
                    raise reconcile._mismatch()
                advance("investigated", evidence=first["evidence"])
            evidence = data["evidence"]
            permit("verify")
            fresh = reconcile.run("verify", plan=plan, evidence=evidence, details=True, for_handoff=True)
            if fresh["mode"] != "replayed" or fresh["plan"] != plan or fresh["evidence"] != evidence:
                raise reconcile._mismatch()
            fresh = handoff.with_operands(document, fresh)
            coverage = reconcile_findings(obligations, fresh, policy=policy)
            if data["state"] == "investigated":
                advance("replayed", coverage=digest_of(coverage))
            elif data["coverage"] != digest_of(coverage):
                raise reconcile._mismatch()
            permit("handoff")
            links = handoff._save(
                plan,
                {
                    "schema": "bettong.coverage/1",
                    "plan": plan,
                    "freeze": frozen,
                    "evidence": evidence,
                    "policy": data["policy"],
                    "obligations": coverage,
                },
            )
            scope = (
                None
                if policy is None
                else {
                    "policy": data["policy"],
                    "population": data["scope"],
                    "links": links,
                    "jobs": policy["jobs"],
                }
            )
            result = handoff.report(document, fresh, required_freeze=frozen, scope=scope)
            outputs = {
                "report": result["report"]["sha256"],
                "index": result["index"]["sha256"],
                "links": links["sha256"],
            }
            if data["state"] == "handed_off" and any(data[k] != v for k, v in outputs.items()):
                raise reconcile._mismatch()
            identity = reconcile_index.capture_identity(plan, outputs["report"], outputs["index"])
            advance("handed_off", identity=identity, **outputs)
            summary = handoff.summary(fresh)
            missing = sum(
                link.get("disposition") == "unresolved"
                for record in coverage
                for link in record["relations"].values()
            )
            completion = {
                "local_replay": "fresh",
                "local_crosscheck": result["local_crosscheck"],
                "observations": result.pop("observations"),
                "covered_findings": result["findings"],
                "verified_checks": summary["verified"],
                "unresolved_checks": sum(job["unresolved_checks"] for job in coverage) + missing,
                "unresolved_relations": missing,
                "exceptions": summary["exception_count"],
                "remaining_operator_actions": [
                    "Read omitted exceptions by lookup if needed for the assignment."
                ]
                if summary["omitted_exception_pages"]
                else [],
                "limits": "Declared snapshot only. Keep unknowns unresolved. Revision proofs cover populations only. Independently check values, authority and execution.",
                "independent_review": "pending",
            }
            if any("buckets" in job for job in fresh.get("jobs", [fresh])):
                completion["control_provenance"] = (
                    "The count is separately supplied. Its independent derivation is unverified."
                )
            if missing:
                completion["remaining_operator_actions"].append(
                    "Check unresolved parent paths against the authorized mapping. Preserve absent populations as unknown."
                )
            return (
                summary
                | result
                | {
                    "ref": ref,
                    "completion": completion,
                    "lookup": "Use the authorized host for existing findings."
                    if data["grant_required"]
                    else f"bettong lookup --vault DIR --ref {ref} --finding N",
                    "rerun": "Request fresh replay through the authorized host."
                    if data["grant_required"]
                    else f"bettong run --vault DIR --ref {ref} --resume "
                    + ("--exploratory" if exploratory else "--scope FILE"),
                    "lookup_range": "Use the authorized host for ranges."
                    if data["grant_required"]
                    else f"bettong lookup --vault DIR --ref {ref} --start N --limit K",
                    "scope": "Cite the report digest and zero-based ordinal. Table differences are observed minus reported. Lookup reads existing evidence. Independent review remains pending.",
                    "exploratory": exploratory,
                    "state": "handed_off",
                    "coverage": links,
                    "population_scope": data["scope"],
                    "mode": "replayed",
                    "proof_execution": "fresh" if summary["verified"] else "no_decisive_checks",
                    "independent_review": "pending",
                    "qualification": "pending",
                    "next_action": "Cite report and ordinals. Transfer external pins and originals for independent review.",
                }
            )
        except BettongError as exc:
            _write(path, data | {"blocked": exc.code})
            raise
