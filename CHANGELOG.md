# Changelog

## 1.0.0

- Canonical JSON, SHA-256 helpers, and digest sealing with tamper detection.
- Exact rational parsing and scaling to integers; no float-derived verdicts.
- JSON Schemas for contracts, data sources, evidence, audit reports, manifests, ledger events, attestations, exceptions, capabilities, and run state, validated on load.
- Hash-pinned contracts with exploratory, frozen and prospective modes.
- Content-addressed store, bounded HTTPS-only fetch with host allowlist, and policy loaded from committed config.
- Solver verdicts (SAT, UNSAT, UNKNOWN, TIMEOUT, ERROR, UNAVAILABLE) with an optional Z3 runner and a fake solver for tests.
- Evidence sealing and replay, audit coverage checks, golden regression, and negative controls.
- A pipeline of twelve resumable phases over lab adapters (reader, checker, independent recount, replay, formatter), with corrections of promoted editions.
- A Lean bridge that runs a lab's re-decider without a shell, and `check_agreement` to combine verdicts from several methods.
- Publication candidates, separate verifier attestation, promotion gates, and offline replay kits.
- Hash-chained ledger with resumable run state.
- `bettong` CLI with JSON envelopes and documented exit codes.
- `lab_main`, the command line of a lab's own investigation.
- `bettong init` scaffold for a new investigation inside a consumer repository, with an agent guide.
- `bettong.testing` helpers for labs, and an offline synthetic example.
