"""Bettong: agent-operated harness for frozen, exact, replayable data investigations."""

__version__ = "2.0.0.dev0"  # first: the modules below read it

from bettong.audit import build_audit, check_coverage
from bettong.canonical import canonical_json_bytes, seal_record, sha256_hex, verify_seal
from bettong.cli import capability_manifest
from bettong.contracts import (
    contract_content_sha256,
    load_contract,
    load_registry,
    rules_digest,
    validate_registry,
)
from bettong.errors import (
    BettongError,
    BlockedError,
    PolicyDeniedError,
    PreconditionError,
    ValidationError,
)
from bettong.evidence import build_evidence, replay_evidence
from bettong.exact import parse_rational, scale_to_integers
from bettong.fetch import fetch_url, ingest_bytes
from bettong.leanbridge import LeanBridge, check_agreement
from bettong.ledger import Actor, Ledger, RunState, build_attestation, verify_attestation
from bettong.pipeline import (
    acquire_sources,
    attest_publication,
    build_audit_report,
    build_publication_candidate,
    check_population,
    compare_readers,
    decode_population,
    freeze_contract,
    open_correction,
    promote_publication,
    qualify_investigation,
    record_example,
    register_sources,
    replay_evidence_record,
    replay_evidence_records,
    validate_population,
)
from bettong.policy import GateResult, Policy, can_promote
from bettong.publication import build_manifest, claim_digest_for, validate_manifest
from bettong.regression import RegressionCase, check_golden, qualify, run_negative_controls
from bettong.replaykit import build_replay_kit, verify_replay_kit
from bettong.scaffold import init_investigation
from bettong.solver import FakeSolver, SolverResult, Verdict, run_solver
from bettong.store import Store

__all__ = [
    "Actor",
    "BettongError",
    "BlockedError",
    "FakeSolver",
    "GateResult",
    "LeanBridge",
    "Ledger",
    "Policy",
    "PolicyDeniedError",
    "PreconditionError",
    "RegressionCase",
    "RunState",
    "SolverResult",
    "Store",
    "ValidationError",
    "Verdict",
    "__version__",
    "acquire_sources",
    "attest_publication",
    "build_attestation",
    "build_audit",
    "build_audit_report",
    "build_evidence",
    "build_manifest",
    "build_publication_candidate",
    "build_replay_kit",
    "can_promote",
    "canonical_json_bytes",
    "capability_manifest",
    "check_agreement",
    "check_coverage",
    "check_golden",
    "check_population",
    "claim_digest_for",
    "compare_readers",
    "contract_content_sha256",
    "decode_population",
    "fetch_url",
    "freeze_contract",
    "ingest_bytes",
    "init_investigation",
    "load_contract",
    "load_registry",
    "open_correction",
    "parse_rational",
    "promote_publication",
    "qualify",
    "qualify_investigation",
    "record_example",
    "register_sources",
    "replay_evidence",
    "replay_evidence_record",
    "replay_evidence_records",
    "rules_digest",
    "run_negative_controls",
    "run_solver",
    "scale_to_integers",
    "seal_record",
    "sha256_hex",
    "validate_manifest",
    "validate_population",
    "validate_registry",
    "verify_attestation",
    "verify_replay_kit",
    "verify_seal",
]
