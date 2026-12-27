# Step 0 third feasibility executable

This private crate is isolated from the Python package. It exercises one fixed synthetic rule profile and does not implement the public v3 engine. It assumes controlled files, one writer and a separately trusted orchestrator. It has no network or solver dependency at run time.

## Build and test

Use a Rust toolchain supporting edition 2024. The trial stores the generated dependency lock with the external build receipt, outside the investigation-free repository. Restore that file as `Cargo.lock` to reproduce the tested dependencies. Its SHA-256 is `05b8284f8eba649ffd2106ff122512a95abfad0b6baefd38e8eb7a6407b4d80c`. A fresh development build can create a new lock with `cargo generate-lockfile`.

Run these commands in the crate directory on macOS ARM64. The extension link flags below are for this platform. The integration suite needs Python 3.12, PyArrow, pytest and the zstd command. Run each prototype's suite separately. The repository's `make check` covers the Python package and does not collect the private crates' integration tests.

```sh
cargo fmt --check
cargo build --locked --release --bin bettong-engine
PYO3_BUILD_EXTENSION_MODULE=1 PYO3_PYTHON="$(command -v python)" cargo rustc --locked --release --lib --features native -- -C link-arg=-Wl,-undefined,dynamic_lookup
release="${CARGO_TARGET_DIR:-target}/release"
cp "$release/libbettong_engine.dylib" "$release/bettong_native.so"
export PYTHONPATH="$release"
export BETTONG_ENGINE="$release/bettong-engine"
cargo test --locked --release
cargo clippy --locked --release --all-targets -- -D warnings
PYO3_PYTHON="$(command -v python)" cargo clippy --locked --release --features native --lib -- -D warnings
python -m pytest -q tests
```

## Trial protocol

Each reader emits a separate directory. Tables have non-null UTF-8 values in the following column order. Logical nulls, added or missing columns, other types and strings above 128 bytes are refused. Keep the original text including spaces. Tabs, newlines, carriage returns and NUL are outside this profile.

| File | Columns | Order |
| --- | --- | --- |
| frame.parquet | unit, claim | unit, then daily-max and daily-mean |
| daily.parquet | unit, mean, max | unique increasing unit |
| hourly.parquet | unit, hour, value, flag | unit, then hour |
| source.json | object mapping source name to SHA-256 | canonical JSON |

The orchestrator fixes the rules and supply chain. It independently checks the source manifest, population and part ranges before accepting an edition. The executable treats contract and history digests as opaque bindings. It does not compile arbitrary contracts, authenticate reader processes or enforce a ledger.

The plan is compact sorted UTF-8 JSON without a trailing newline. It contains `schema` equal to `bettong.step0/1`, `part`, `contract`, `parent`, `sources`, `units`, `hourly`, `first`, `last` and `population`. For an edition, `parent` is the empty string for the original or the previous edition digest for a correction. The orchestrator validates this link. The population digest covers the ordered unit strings, each followed by LF. Each part contains at most 300,000 units and 100,000,000 hourly rows.

```text
bettong-engine decide FIRST SECOND PLAN OUT
bettong-engine attest FIRST OUT PLAN ROOT REREAD
bettong-engine replay FIRST OUT PLAN ROOT
```

The first command requires a new output directory. It compares both readers before computing results, writes compressed decisions and a final proof summary, and returns the SHA-256 of that summary. Preserve this value separately. Never trust an incomplete directory or recover the expected digest from the files being checked. Attestation checks a new second-reader materialization and recomputes every result from it. Replay reads only local evidence and recomputes every decision. Neither command needs source CSV files or a reader. Inputs must stay immutable during verification.

## Streaming comparison for bounded parts

```text
bettong-engine stream-decide FIRST PLAN OUT PIPE
bettong-engine stream-attest FIRST PLAN OUT PIPE ROOT
bettong-engine stream-replay FIRST PLAN OUT ROOT
```

The first directory has the original daily and hourly Parquet files, their two SHA-256 hashes in source.json and the independently constructed frame. Use a fresh DuckDB connection to read the same sources and send three consecutive Arrow IPC streams to PIPE in frame, daily and hourly order. Each stream requires an explicit terminator. Limit each second-reader batch on the pipe and native provider to 262,144 rows. The trial requests batches of 65,536 rows. Close the pipe after the last stream. The engine verifies the source hashes, schema, complete ordered values, frame and row counts before evaluation. Attestation repeats both reads and evaluation. Offline replay verifies the same hashes, proof and all decisions from local files.

The pipe, native module and batch replay all use bounded snapshots. Each part must have 1 to 100,000 units and at most 2,400,000 hourly rows. The first reader retains up to 384 MiB of Arrow batches per worker, checked after decoding. This is a bound on retained arrays and does not constrain allocations from a hostile input. Use `decide`, `attest` and `replay` for the larger incremental profile.

## Native comparison and replay

The native path uses the same bounded snapshot and evaluator as the pipe. Its Python module exposes `process(columns, plan_path, output, provider, expected)`. The provider must supply a new independent Arrow reader for each of frame, daily and hourly. The native module consumes one stream at a time through the Arrow C stream interface. Use only trusted Arrow implementations in worker processes. An invalid pointer from an untrusted provider is outside this interface. A fresh connection and fresh reads are required at attestation. No decision is emitted until all three streams have agreed. Pass the separate trusted proof digest as `expected` on attestation and `None` on decision.

```text
bettong-engine batch-replay PARTS JSON
```

Pass the JSON array as one argument. Each entry has a six-digit string `id` and a 64-character lowercase hexadecimal `root`. The verifier reads `columns/`, `plan.json` and `result/` under `PARTS/<id>/`. Batches are limited to 512 unique entries and 65,536 encoded bytes. Each entry independently reloads and verifies its plan, source, results and proof. Require successful exit and exactly the requested sequence of digest lines. A partial prefix cannot qualify. Before invoking batch replay, the orchestrator must authenticate the edition, match each directory ID to its plan's `part`, check `parent` and `contract`, and verify ordered ranges and total coverage. The executable uses the ID to locate files and checks the supplied proof digest. It cannot establish edition membership by itself. The kit includes the native module for build identity. Offline replay uses the standalone executable and standard library only.

## Exact profile

A value is an optional minus sign, one through sixteen integer digits, a decimal point and one digit. Empty text and `-999` are missing. Keys must cover 00 through 23. Retain present values with flag V or E. I, C and M exclude rows. Shape reasons come first, followed by missing cells, unlisted codes and empty selections. A missing published number or no present hourly number gives an unavailable final verdict while preserving the reading reason.

In integer tenths, let n be the retained count, s the sum, m the maximum and p the publication. The mean fits when the absolute difference between n times p and s is at most n. The maximum fits when p and m differ by at most one. On a contradiction double the tolerance and record the wider outcome. The decimal and part bounds keep the products and sum below 10 to the power 26. All use signed 128-bit integers with overflow checks enabled.

## Logical bytes

Encode every cell as a little-endian unsigned 32-bit byte length and its unmodified UTF-8 bytes. The logical type is utf8, including the original numeric spelling. A leaf hashes the literal `bettong.step0/1/leaf`, then four encoded strings for part, table, column and utf8, followed by the zero-based chunk index and row count as little-endian unsigned 64-bit integers, followed by that column's cells. Chunk order precedes column order. Use 65,536 hourly rows, 4,096 daily rows or 8,192 pairs per chunk. Hash the final short chunk with its actual count. For an empty table emit one zero-row leaf per column.

Hash each pair of raw 32-byte digests after the literal `bettong.step0/1/node`. Carry an odd node forward unchanged. A tree with no leaves hashes `bettong.step0/1/empty`. The proof contains frame, daily and hourly roots in that order, the full plan, result root, counts and maximum length. The independent byte vector in `src/tree.rs` pins one leaf. The format stores roots and supports full recomputation. It does not provide random-access membership proofs.

The compressed TSV is headerless. Columns are unit, claim, verdict, reason, reading, reading reason, wider result, wider reason, review and exclusions. Absent fields are empty and each record ends in LF. The verifier compares the entire decoded stream and rejects trailing records.
