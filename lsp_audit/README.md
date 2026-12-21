# LSP Audit

> Documented by an AI assistant on behalf of Olle Marmenlind.

`lsp_audit` is an automated fuzzer and protocol checker for Crystal language servers. It talks directly to any stdio LSP binary, needs no Crystal compiler or Docker, and keeps all buffer mutations in memory without touching files on disk.

## Usage

```sh
python3 -m lsp_audit \
  --server "microlite --stdio" \
  --repo /path/to/crystal-project
```

| Flag | Default | Description |
| :--- | :--- | :--- |
| `--server`, `--server-cmd` | required | Command string to launch the LSP over stdio. |
| `--repo`, `--workspace` | required | Target repository as `path` or `name=path`. Repeat for multiple repos. |
| `--out-dir` | `audit-reports` | Directory for timestamped JSON and Markdown reports. |
| `--max-files` | `8` | Maximum `.cr` files sampled per repository (`src/` preferred over `spec/`). |
| `--cursors-per-file` | `12` | Stratified cursor positions sampled per file across code, comments, strings, and boundaries. |
| `--edit-steps` | `5` | Broken-buffer mutations applied in memory per audited file (up to 5). |
| `--seed` | `42` | Seed for file selection, cursor sampling, and edit ordering. |
| `--request-timeout` | `5.0` | Per-request timeout in seconds. |
| `--init-timeout` | `60.0` | Timeout in seconds for `initialize`. |
| `--no-minimizer` | off | Skip delta-debugging minimization on crashes, timeouts, and stuck diagnostics. |
| `--fail-on-findings` | off | Exit with status `1` if any findings are reported. |

Only features advertised in the server's `initialize` capabilities are exercised.

## Checks

### Protocol and bounds

| Check ID | What it verifies |
| :--- | :--- |
| `PROTO-INVALID-URI` | Returned `file://` URIs point to real files on disk. |
| `PROTO-OOB-RANGE` | Returned ranges have non-negative, non-inverted coordinates within line and UTF-16 length bounds. |
| `PROTO-SEMANTIC-TOKENS` | `semanticTokens/full` data arrays have valid 5-tuples, in-bounds lengths, and valid legend indices. |
| `PROTO-DOC-SYMBOL` | Document symbols have non-empty names, valid bounds, and `range` containing `selectionRange`. |
| `PROTO-FOLDING-RANGE` | Folding ranges stay within `0 <= startLine <= endLine < line_count`. |
| `PROTO-SELECTION-RANGE` | Selection range chains stay in bounds (allowing EOF `(n_lines, 0)` on newline-terminated files), nest inside each parent, and contain no cycles. |
| `PROTO-DIAG-RANGE` | Diagnostics include a non-empty message and in-bounds ranges. |
| `PROTO-PROTOCOL-ERROR` | Requests do not return unexpected JSON-RPC error codes (ignoring `-32800` cancelled and `-32601` unsupported). |

### Cursor fuzzing and non-code leaks

| Check ID | What it verifies |
| :--- | :--- |
| `FUZZ-CRASH` | Server stays alive across initialization and stratified cursor queries. |
| `FUZZ-TIMEOUT` | Requests finish within `--request-timeout`. |
| `FUZZ-COMMENT-LEAK` | `definition`, `typeDefinition`, `references`, and `documentHighlight` return empty inside `#` comments. |
| `FUZZ-STRING-LEAK` | `definition`, `references`, and `documentHighlight` return empty inside non-`require` string literals (`typeDefinition` on strings is allowed). |

### Self-consistency

| Check ID | What it verifies |
| :--- | :--- |
| `META-DEF-REF-ROUNDTRIP` | When `definition` jumps from a call site to a single project target, `references` at that target includes the call site. |
| `META-REF-SUBSET` | `references` contains no duplicates, and `includeDeclaration: false` is a subset of `includeDeclaration: true`. |
| `META-HIGHLIGHT-CONSISTENCY` | `documentHighlight` stays out of comments, plain strings, and NamedTuple keys, and aligns with same-file references. |
| `META-TOKEN-SPAN` | Querying the start versus last character of the same identifier returns matching `definition` and `hover` results. |
| `META-LINE-SHIFT` | Inserting two leading blank lines in an unsaved buffer shifts same-file `definition` targets by `+2` and preserves `hover`. |
| `META-UNDO-RESTORE` | Reverting the `+2` line shift clears errors and restores the original `definition` and `hover` results. |

### Broken edits and cancellation

| Check ID | What it verifies |
| :--- | :--- |
| `EDIT-CRASH` | Server survives broken edits (`x.`, unclosed `def`, unterminated string, deleted `end`, CRLF with astral emoji) and rapid `$/cancelRequest` bursts. |
| `EDIT-TIMEOUT` | Queries during broken edits finish within `--request-timeout`. |
| `EDIT-CANCEL-ERROR` | Cancelling an in-flight request resolves cleanly or returns `-32800` without hanging. |
| `EDIT-STUCK-DIAG` | Reverting a broken buffer back to its clean content clears error diagnostics. |
| `EDIT-STALE-DIAG-VERSION` | `publishDiagnostics` document versions never move backwards. |

When `EDIT-CRASH`, `EDIT-TIMEOUT`, or `EDIT-STUCK-DIAG` triggers, `minimizer.py` runs delta debugging against fresh server instances to isolate the smallest failing edit sequence.

## Sample output

Example run against Microlite on `kemal` (`--max-files 5 --cursors-per-file 10 --edit-steps 5`):

```text
Running audit on [kemal] (/corpora/kemal)...
  done [kemal] in 15.9s: findings=0 vacuous=2
Wrote audit-reports/audit-20261221-025754.json and audit-reports/audit-20261221-025754.md
  [kemal] duration=15.9s findings=0 unique (0 total) vacuous=2
```

In the Markdown report, `vacuous` lists checks that ran zero times (here `PROTO-SEMANTIC-TOKENS` because Microlite does not advertise semantic tokens, and `META-DEF-REF-ROUNDTRIP` when none of the 5 sampled files triggered a cross-file single-target definition).

## Self-calibration tests

Run the offline unit and fault-injection suite from the repository root:

```sh
python3 -m unittest discover -s lsp_audit/tests -t . -v
```

`lsp_audit/tests/mock_lsp.py` implements a clean mock Crystal LSP plus 16 fault-injection modes. The test suite verifies zero false positives and zero vacuous checks against the clean mock server, and verifies that each fault mode triggers its matching check ID.
