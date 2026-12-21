# Contributing

This is a personal project I maintain in my free time alongside [Marmennill](https://github.com/marmenlind/marmennill). Thank you for taking a minute to read this before opening an issue or pull request.

## What pull requests help most

- **Server adapters and configs:** Better launch flags, readiness progress tokens, or workspace config wiring for Crystal language servers in `benchmarks/`.
- **Scoring and false-positive fixes:** Cases where `benchmarks/probe.py` penalizes a valid response or `lsp_audit` flags valid LSP behavior as an error.
- **New `lsp_audit` checks:** Objective protocol, UTF-16, or edit-resilience checks paired with a fault-injection mode in `lsp_audit/tests/mock_lsp.py` and verified against at least two real Crystal LSPs.

Please open an issue before making large changes to the frozen `v1` probe set or scoring rules so we can agree on the scope first.

## Reporting false positives or bugs

Please search open and closed issues first. When filing a report, include:

- The language server name, version or commit, and launch command.
- The target Crystal repository and commit.
- The exact command you ran (`python3 -m lsp_audit ...` or `python3 benchmarks/run_benchmarks.py ...`).
- The failing finding from `audit-*.json` or the `--verbose` miss output.

## AI usage

Marmennill and the tools in this repository are built with heavy AI assistance, so AI is welcome as a tool here. For outside contributions, I ask three things:

- **Disclose it:** Mention the tool you used and roughly how much of the change was AI-assisted.
- **Understand the change:** Be able to explain what your code does and why it handles edge cases without relying on an agent to answer review questions.
- **Edit what you post:** Review and trim AI-written issues and pull request descriptions before submitting. Short, direct reports are much easier to review than generated walls of text.

## Running tests locally

Run both offline test suites from the repository root before opening a pull request:

```sh
python3 -m unittest discover -s lsp_audit/tests -t . -v
python3 -m unittest discover -s benchmarks -v
```

Note that `lsp_audit/tests/test_lex_and_protocol.py` enforces a 450-line ceiling on every module inside `lsp_audit/` to keep checks small and readable.
