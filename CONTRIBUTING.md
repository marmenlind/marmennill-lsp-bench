# Contributing

This repository is maintained by Olle Marmenlind alongside [Marmennill](https://github.com/marmenlind/marmennill). This guide was drafted by his AI assistant.

## Pull requests that help most

- **Server adapters and configs:** Better launch flags, readiness progress tokens, or workspace config files for Crystal language servers in `benchmarks/`.
- **Fairness and false-positive fixes:** Cases where `benchmarks/probe.py` penalizes a valid reply or `lsp_audit` flags valid LSP behavior as a failure.
- **New `lsp_audit` checks:** Objective protocol, UTF-16, or edit-resilience checks paired with a fault-injection case in `lsp_audit/tests/mock_lsp.py` and verified against at least two real Crystal LSPs.

Open an issue first before changing the frozen `v1` probe set or scoring rules.

## Reporting false positives or bugs

Check open and closed issues first, then include:

- The language server name, version or commit, and launch command.
- The target Crystal repository and commit.
- The exact command you ran (`python3 -m lsp_audit ...` or `python3 benchmarks/run_benchmarks.py ...`).
- The failing finding from `audit-*.json` or the `--verbose` miss output.

## AI usage

Marmennill and the tools in this repository are built with heavy AI assistance, so AI-assisted PRs are welcome:

- **Disclose it:** State the tool you used and roughly what part it wrote.
- **Verify it yourself:** Run the offline tests and test against a real LSP binary, and be able to explain what the change does without pasting agent reasoning back into review threads.
- **Trim generated text:** Edit AI-written issues and PR descriptions down to the point instead of submitting walls of boilerplate.

## Running tests locally

Run both offline test suites from the repository root before opening a pull request:

```sh
python3 -m unittest discover -s lsp_audit/tests -t . -v
python3 -m unittest discover -s benchmarks -v
```

`lsp_audit/tests/test_lex_and_protocol.py` enforces a 450-line limit on every module inside `lsp_audit/` to keep individual checks small and readable.
