# Offline token append pilot

Use this standalone CPU tool to check exact token IDs for long append-only
sessions. It has no connection to MCP, SQLite or the context
packer's length estimate. It makes no requests and requires no API key.
Its repeated full encodings are intentional validation work.

## Build and replay

Use Rust 1.94.0 on Linux with C and C++ build tools, an offline Cargo cache
for the locked platform dependencies, and a local Qwen3-8B `tokenizer.json`.
No model weights are needed. The tokenizer must match revision
`b968826d9c46dd6066d109eabc6255188de91218` and SHA-256
`aeb13307a71acd8fe81861d94ad54ab689df773318809eed3cbe794b4492dae4`.
Keep the file and build output outside this repository. Run from this directory.

```sh
export TOKTIER_CARGO_LOCK="$PWD/Cargo.lock"
export CARGO_TARGET_DIR="$(mktemp -d)"
cargo test --release --locked --offline -j 1
cargo build --release --locked --offline -j 1
pilot="$CARGO_TARGET_DIR/release/token-append-pilot"
model=/absolute/path/to/tokenizer.json
"$pilot" --check-parity "$model"
printf '%s\n' '"hel"' '"lo"' | "$pilot" --check-parity "$model" --stdin
```

The default replay generates 40,960 Unicode characters and 256 suffixes.
It splits words, combining accents, emoji, CRLF and chat delimiters across
appends. Controls exercise independent sessions with concurrent appends,
rejection of a changed or shortened prefix, continued use after rejection,
explicit overwrite and reopening a deleted session. The long replay must
reuse a nonempty prefix at least once.

For a separate local trial, `--stdin` reads one JSON string per line. Supply
a seed, then at least one suffix. Use small trusted synthetic inputs. Pass
already formatted text, including any chat markers. No template or special
tokens are added. To change earlier text, start a new run with a fresh seed.
The program buffers the entire transcript and re-encodes it at each step.

## Interpret the result

Exit 0 with a JSON `parity: true` result means the patched IDs, session
snapshot, full TokTier 0.3.3 and Hugging Face tokenizers 0.22.2
`encode_fast` all matched the full `encode(text, false)` IDs at every step.
The reference is a separate full call. TokTier may use the same HF library
for fallback. A fallback can still reuse a prefix. Inspect `append_paths`
and `appends_reusing_ids` together. The default has 257 states. The two-line
example has two states and ends with one token for `hello`.

`trace_sha256` hashes each state's token count (little-endian u64) followed
by its IDs (little-endian u32), in order. Compare this across restarts.
`total_us` sums each method's time including the seed and ID buffer updates.
It excludes startup, the reference checks and output. These fixed-order
diagnostics share one process and vary with host load. They establish no
production speedup, memory savings or benefit over a length estimate.

On a mismatch, unsupported artifact or other failure, discard the run and
use full encoding for exact IDs. Leave the existing budget estimator in
place. The tool installs no service. Stop invoking it to roll back.

The lockfile pins dependency versions and checksums. TokTier and HF
tokenizers use Apache-2.0. See TokTier's NOTICE and its bundled Gigatoken
MIT attribution. Review all dependency and tokenizer terms before any
redistribution. This pilot includes source only.
