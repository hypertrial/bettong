# Changelog

## 1.0.0

- Canonical JSON, SHA-256 helpers, and digest sealing with tamper detection.
- Exact rational parsing and scaling to integers; no float-derived verdicts.
- JSON Schemas for contracts, data sources, evidence, audit reports, manifests, ledger events, attestations, exceptions, capabilities, and run state, validated on load.
- Hash-pinned contracts with frozen and prospective modes.
- Content-addressed store, bounded HTTPS-only fetch with host allowlist, and policy loaded from committed config.
- Solver verdicts (SAT, UNSAT, UNKNOWN, TIMEOUT, ERROR, UNAVAILABLE) with an optional Z3 runner and a fake solver for tests.
- Evidence sealing and replay, audit coverage checks, golden regression, and negative controls.
- Publication candidates, separate verifier attestation, promotion gates, and offline replay kits.
- Hash-chained ledger with resumable run state.
- `bettong` CLI with JSON envelopes and documented exit codes.
- `bettong init` scaffold for a new investigation inside a consumer repository.
