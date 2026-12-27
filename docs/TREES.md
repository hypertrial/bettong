# Logical tree format, version 1

This format commits to an ordered sequence of already-canonical record bytes. It does not sort, validate the source, prove reader agreement, or define a plan's record schema. The caller selects a nonempty domain and defines the record schema, table, part, ordering and identity. A verifier must independently establish those bindings before comparing roots. Physical file layout, writer batch boundaries and Parquet row groups do not affect the tree.

All integers in the tree framing below are unsigned 64-bit big-endian. `frame(x)` is `u64(len(x)) || x`. Text is strict UTF-8, with no Unicode normalization or whitespace changes. Concatenation is `||`, and `H` is SHA-256 returning 32 raw bytes. Counts and lengths must fit in 64 bits. The common prefix `P` is the ASCII bytes `bettong.logical-tree/1` followed by a zero byte. The context `C` is `frame(UTF8(domain)) || mode`, where mode is one byte: `00` for rows or `01` for units. Domains must distinguish the semantic purpose of each tree; mode distinguishes row and unit trees.

Split records in order into chunks of exactly 65,536 rows or 4,096 units, except for the final short chunk. For zero records there are zero chunks. For chunk number `i`, starting at zero, with records `r[0]` through `r[n-1]`, the leaf is:

```
H(P || "leaf\0" || C || u64(i) || frame(r[0]) || ... || frame(r[n-1]) || u64(n))
```

At level zero, pair adjacent leaves from left to right. The parent of `left` and `right` at level `k` is `H(P || "node\0" || C || u64(k) || left || right)`. Carry an unpaired last node unchanged to the next level; never duplicate it. Repeat until one node remains. For no chunks use `H(P || "empty\0" || C)` as that node. The final root, represented as lowercase hexadecimal, is:

```
hex(H(P || "root\0" || C || u64(total_records) || u64(total_chunks) || node))
```

The implementation maintains a hash stack and consumes the iterable once, retaining at most one caller-supplied record and logarithmically many hashes. The caller must bound each record and any memory used to produce it. Processing the final short chunk does not require retaining its records.

## Column records

`encode_record(table, part, fields)` writes the ASCII prefix `bettong.column-record/1` and zero byte, then `frame(UTF8(table)) || frame(UTF8(part)) || u64(field_count)`, followed by `frame(field)` for each encoded field in the caller's declared order. Table and part are exact, source-bound identifiers chosen by the caller. Column order and field names must come from the pinned schema; the encoder does not enforce uniqueness or validate a source schema.

`encode_field(name, kind, value, width=0, scale=0)` produces `frame(UTF8(name)) || kind_tag || width_byte || scale_i32 || status || frame(payload)`. `scale_i32` is a signed 32-bit big-endian decimal exponent: an integer payload represents that integer multiplied by ten to this power. Metadata is present even for absent and null fields. Status is `00` for the `ABSENT` sentinel, `01` for `None` (present null), and `02` for a present value. Absent and null have empty payloads; a present empty text or byte string has status `02` and an empty payload.

| Kind | Tag | Width and payload |
| --- | --- | --- |
| `text` | `01` | Width and scale zero; exact UTF-8 bytes of the supplied string. |
| `bytes` | `02` | Width and scale zero; unchanged bytes. |
| `bool` | `03` | Width and scale zero; one byte, `00` or `01`. |
| `int` | `04` | Width 1, 2, 4, 8 or 16; signed two's-complement big-endian integer. |
| `uint` | `05` | Width 1, 2, 4, 8 or 16; unsigned big-endian integer. |
| `floatbits` | `06` | Width 4 or 8, scale zero; exactly that many raw bytes in big-endian bit order. No float conversion occurs. |

For packed source values, the caller must bind the original signedness, width, byte order, scale, missing-code rules and conversion to these encodings in its plan. The encoding does not decide whether a NaN, infinity, null or code is admissible. Source text must be preserved exactly; text is never parsed and re-rendered for evidence. Float bit patterns, including NaN payloads and signed zero, remain distinct. Record fields and tree leaves are length-delimited, so absent, null and empty remain distinguishable.

For development-only structured records, callers may use `bettong.canonical.canonical_json_bytes` as the complete record byte encoding, with a separate domain that identifies that schema. Verdict-bearing numeric values must remain exact strings. Production record schemas must be specified and bound to the plan; canonical JSON alone does not establish their semantic identity.

## Test vectors

All roots below use domain `rows` and are hexadecimal SHA-256. The notation `x × n` means a stream of `n` one-byte records, each `78` in hexadecimal.

| Mode | Records | Root |
| --- | --- | --- |
| rows | empty | `731426b1c4407c402fdceade2f18cb06f518aa785ea6975159851a9879b0f5a7` |
| rows | one empty byte string | `8f46f4ba78bc7b8bd189f364655db305bffadf7d9ad555a7357a2a623b1607e5` |
| rows | `61`, `62` | `089c0c7771ceb7703fb88754c920cb929bbca26ab36df5a88efd21d1d57f8352` |
| units | `61`, `62` | `86750145f9dff052474ea579630458021c05856730e70115cf248053b6f31bc2` |
| units | `x × 8193` | `451ac7379ea0766b619f72fb3c0ca9f9b57a713a31528d7fc789d66edbd53a4a` |
| rows | `x × 65537` | `e918cc41da99072f791b6e2460e36cc0208d9d6d76e5c5a555058a9c02b694b1` |
