# What Bettong cannot catch

Bettong checks the rule and evidence it is given. A passing result is not proof that the source documents, domain
interpretation or underlying data are true. Read this guide alongside [the architecture limits](ARCHITECTURE.md#known-limits).

## Rules and readers

- Two readers can make the same mistake. Agreement checks consistency, not the truth of the source or its transcription.
- A worked example can expose a disagreement with the contract, but a shared misunderstanding can survive. The author
  must independently read the source documents and must not inspect the contract or lab code.
- A lab checker can report wrong recomputed values or population counts. Bettong does not establish that those values
  match every input row. An unavailable unit remains `UNAVAILABLE` even when its counts differ.
- A missing value is not zero. `UNKNOWN`, `UNAVAILABLE`, `TIMEOUT` and `ERROR` are different outcomes and are not
  evidence of a contradiction.
- Separate claims do not prove joint feasibility. Put equations that share latent values in one reading when they
  must all hold at once.
- A record identifies one source file. A reported table drawn from several files can have incomplete source attribution.

## Numbers and precision

With `{"printed": "text"}`, a whole number ending in zero such as `50` could be rounded to units or tens.
Bettong returns `UNKNOWN` with `decimals_unclear`. Writing `50.0` would assert a different precision.
Keep the original text. Declare a fixed number of places or a constant radius only when the documents support it.

Check the source's input grammar separately. Bettong accepts forms such as `05`, `+5` and `.5` and can decide
long decimals within the [rule limits](RULES.md#caps). A stricter source format may reject these strings.
Test those refusals separately from arithmetic agreement on shared inputs.

## Replay and history

- A replay kit does not contain the second reader or the full population's row packs. Replay cannot prove that a row
  was not omitted before the evidence was sealed. It does not verify ledger history or document originals.
- Compare the kit's claim digest and status with the published edition. Checksums establish integrity, not authorship.
  Some records need a lab replay adapter or a solver. An inconclusive replay is not a verified result.
- The generic solver replay does not replace an independent re-decider required by a contract. Use the lab's replay
  path when that check is needed.
- The ledger and saved state work together to detect some history changes. A hash chain alone cannot detect a rewritten
  or truncated end. Losing the data root prevents correction of an edition recorded there.
- Session identifiers are text. Use separate sessions with genuine independence for authors, operators, falsifiers
  and the attesting verifier.

## External programs

- Both external readers and re-deciders run trusted programs. Bettong stops helpers in their process group.
  A helper that leaves the group or a program whose supervisor is forcibly killed can survive. Use a separate
  sandbox for untrusted code. Executable hashes do not cover dependencies or a replacement restored between checks.
- A second reader has an 8 GiB output limit and a 64 MiB line limit.

## Capacity and disclosure

- Use 1 to 256 workers. With no explicit count, Bettong subtracts two from the usable CPU count and clamps
  the result to that range.

- `bettong check` gives a sizing explanation from available information. Unknown population sizes, controls, retries
  and source sizes need separate allowance. A hard kill can lose recorded spend for the interrupted phase.
- Acquisition budgets and the store's byte cap are separate. Stored packs and scratch space need disk capacity even
  when acquired sources fit the acquisition budget.
- A remote-backed checkout is safe for output only when the entire destination is ignored and contains no tracked
  descendants. For private review sheets and restricted kits or publications, use the stricter existing mode-0700
  directory outside Git. These safeguards do not prevent later copying or disclosure by an authorized user.
- Full examples and compact examples have the same checked shape and coverage requirements. The compact notation
  does not remove schema limits, infer missing cases or make a historical artifact compatible with a newer schema.
  The current example schema permits at most 1,000 cases and 100 files per case. Check the schemas for other bounds.
