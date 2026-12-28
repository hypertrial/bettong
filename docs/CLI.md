# Command line

`bettong explain CODE` returns a JSON envelope with a static `code`, `description` and `next_action`. It reads no investigation data. An unrecognized code returns `explanation_unknown` with exit 2 and does not repeat the supplied value. Use `bettong capabilities` to inspect command inputs and outputs.

A recursive static scan of Python `code=` keyword arguments and the literal call sites of `_refused`, `_refuse`, `_require_out`, `_denied`, `_private_denied`, findings `_error`, `_stop_on`, and native `require` found no uncatalogued literal codes. The catalog also covers the reader and checker adapter codes, standard exception defaults, rule claim and reading codes, and the engine's literal `Error("...")` variants. Engine internal errors are not necessarily exposed unchanged by every public interface.

Dynamic codes propagated by a lab adapter or other caller cannot be enumerated as a closed set. Indirect call patterns outside the scan and future code additions also require review. Unknown codes must not be interpreted as successful checks.
