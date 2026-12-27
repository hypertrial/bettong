# Step 0 second feasibility executable

This private crate is isolated from the Python package. It exercises one fixed synthetic rule profile and does not implement the public v3 engine. It assumes controlled files, one writer and a separately trusted orchestrator. It has no network or solver dependency at run time.

## Build and test

Use a Rust toolchain supporting edition 2024. The trial stores the generated dependency lock with the external build receipt, outside the investigation-free repository. Restore that file as `Cargo.lock` to reproduce the tested dependencies. Its SHA-256 is `a0805efda30530cb7b33752d5cb3cac6c6f63606feebc84c1816ba6e3ff7f7fd`. A fresh development build can create a new lock with `cargo generate-lockfile`.

Run these commands in the crate directory. The integration suite needs Python 3.12, PyArrow, pytest and the zstd command. Set `BETTONG_ENGINE` to the executable path if the build uses a custom target directory.

```sh
cargo build --locked --release
cargo test --locked --release
cargo clippy --locked --release --all-targets -- -D warnings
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

The plan is compact sorted UTF-8 JSON without a trailing newline. It contains `schema` equal to `bettong.step0/1`, `part`, `contract`, `parent`, `sources`, `units`, `hourly`, `first`, `last` and `population`. The population digest covers the ordered unit strings, each followed by LF. Each part contains at most 300,000 units and 100,000,000 hourly rows.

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

The first directory has the original daily and hourly Parquet files, their two SHA-256 hashes in source.json and the independently constructed frame. Use a fresh DuckDB connection to read the same sources and send three consecutive Arrow IPC streams to PIPE in frame, daily and hourly order. Each stream requires an explicit terminator. Limit each second-reader batch on the pipe to 262,144 rows. The trial requests batches of 65,536 rows. Close the pipe after the last stream. The engine verifies the source hashes, schema, complete ordered values, frame and row counts before evaluation. Attestation repeats both reads and evaluation. Offline replay verifies the same hashes, proof and all decisions from local files.

Use this path only for controlled synthetic parts with up to 100,000 units and 2,400,000 rows. The first reader retains up to 384 MiB of Arrow batches per worker, checked after decoding. This is a bound on retained arrays and does not constrain allocations from a hostile input. The other commands retain their incremental reader for larger units.

## Exact profile

A value is an optional minus sign, one through sixteen integer digits, a decimal point and one digit. Empty text and `-999` are missing. Keys must cover 00 through 23. Retain present values with flag V or E. I, C and M exclude rows. Shape reasons come first, followed by missing cells, unlisted codes and empty selections. A missing published number or no present hourly number gives an unavailable final verdict while preserving the reading reason.

In integer tenths, let n be the retained count, s the sum, m the maximum and p the publication. The mean fits when the absolute difference between n times p and s is at most n. The maximum fits when p and m differ by at most one. On a contradiction double the tolerance and record the wider outcome. The decimal and part bounds keep the products and sum below 10 to the power 26. All use signed 128-bit integers with overflow checks enabled.

## Logical bytes

Encode every cell as a little-endian unsigned 32-bit byte length and its unmodified UTF-8 bytes. The logical type is utf8, including the original numeric spelling. A leaf hashes the literal `bettong.step0/1/leaf`, then four encoded strings for part, table, column and utf8, followed by the zero-based chunk index and row count as little-endian unsigned 64-bit integers, followed by that column's cells. Chunk order precedes column order. Use 65,536 hourly rows, 4,096 daily rows or 8,192 pairs per chunk. Hash the final short chunk with its actual count. For an empty table emit one zero-row leaf per column.

Hash each pair of raw 32-byte digests after the literal `bettong.step0/1/node`. Carry an odd node forward unchanged. A tree with no leaves hashes `bettong.step0/1/empty`. The proof contains frame, daily and hourly roots in that order, the full plan, result root, counts and maximum length. The independent byte vector in `src/tree.rs` pins one leaf. The format stores roots and supports full recomputation. It does not provide random-access membership proofs.

The compressed TSV is headerless. Columns are unit, claim, verdict, reason, reading, reading reason, wider result, wider reason, review and exclusions. Absent fields are empty and each record ends in LF. The verifier compares the entire decoded stream and rejects trailing records.
