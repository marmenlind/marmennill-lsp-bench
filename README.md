# marmennill-lsp-bench

Testing and benchmarking tools for Crystal language servers, extracted from [Marmennill](https://github.com/marmenlind/marmennill) and its private testing lab.

[What is here](#what-is-here) / [LSP Audit](#lsp-audit) / [Benchmarks](#benchmarks) / [Limitations](#limitations) / [Contributing](./CONTRIBUTING.md)

> This repository was extracted and documented by an AI assistant on behalf of Olle Marmenlind.

## What is here

Both suites use the Python standard library only (Python 3.10 or later) and solve two different problems:

- **[LSP Audit](./lsp_audit/README.md):** An automated fuzzer and protocol checker you can point at any Crystal LSP binary and any Crystal repo. No Crystal compiler and no Docker required.
- **[Benchmarks](./benchmarks/README.md):** 1,265 compiler-sampled `v2` probes across four pinned Crystal repos (`lavinmq`, `marmennill`, `kemal`, `crystal-db`), plus a six-language comparison workload.

Keeping them in a standalone repo lets any Crystal LSP author run either suite, inspect every probe, or open a PR for a server config or scoring edge case without touching Marmennill. It is not an official Crystal standard. Complementary suites like [Microlite's compiler definition suite](https://github.com/nobodywasishere/microlite/tree/main/bench) test different things.

**Status:** Active 0.x tooling. Expect scoring and check refinements as more Crystal language servers are tested against it.

## LSP Audit

Point `lsp_audit` at any stdio LSP command and any Crystal repository to try to break the server:

- Fuzzes real `.cr` files across code, comments, and strings to catch crashes, timeouts, out-of-bounds UTF-16 ranges, and bogus results outside code.
- Checks that features agree with each other, including definition and reference round-trips, cursor stability across an identifier, and unsaved line shifts.
- Replays broken in-memory edits, CRLF and Unicode offsets, undo cycles, and `$/cancelRequest` bursts, then shrinks any crash or hang into a small reproducer.

Run directly from a checkout:

```sh
python3 -m lsp_audit \
  --server "microlite --stdio" \
  --repo /path/to/crystal-project
```

Or install the `crystal-lsp-audit` entry point locally:

```sh
pip install -e .
crystal-lsp-audit --server "marmennill --stdio" --repo /path/to/crystal-project
```

Each run writes JSON and Markdown reports to `audit-reports/` and prints unique findings to stdout. Any check that ran zero times is listed as vacuous so skipped checks cannot pass silently. Add `--fail-on-findings` to exit non-zero in CI. See [lsp_audit/README.md](./lsp_audit/README.md) for all 23 check IDs, sample output, and CLI flags.

## Benchmarks

The Crystal benchmark draws 318 `v2` probes each on `lavinmq`, `marmennill`, and `crystal-db` and 311 on `kemal` (1,265 total, seed `20261217`) from stock `Crystal::Compiler`. It covers 18 tested LSP providers (plus `prepareRename`) out of 26 tracked providers, along with completion ranking, broken-syntax recovery, cross-file unsaved edits, non-symbol checks, live diagnostics, and save cycles.

- Scoring rules and CLI flags: [benchmarks/README.md](./benchmarks/README.md)
- Full Crystal LSP notes and run conditions: [benchmarks/RESULTS.md](./benchmarks/RESULTS.md)
- Full cross-language notes and reproduction steps: [benchmarks/CROSS_LANGUAGE.md](./benchmarks/CROSS_LANGUAGE.md)

### Crystal LSP comparison

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="./benchmarks/assets/crystal-overview-dark.svg">
  <source media="(prefers-color-scheme: light)" srcset="./benchmarks/assets/crystal-overview-light.svg">
  <img alt="Crystal LSP overview across 1,265 probes (suite v2)" src="./benchmarks/assets/crystal-overview-light.svg" width="100%">
</picture>

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="./benchmarks/assets/crystal-systems-dark.svg">
  <source media="(prefers-color-scheme: light)" srcset="./benchmarks/assets/crystal-systems-light.svg">
  <img alt="Crystal LSP capabilities, binary size, diagnostics, save cycles, library configs, and CLI comparison" src="./benchmarks/assets/crystal-systems-light.svg" width="100%">
</picture>

<details>
<summary>Per-repository breakdown (lavinmq, marmennill, kemal, crystal-db)</summary>
<br>
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="./benchmarks/assets/crystal-projects-dark.svg">
  <source media="(prefers-color-scheme: light)" srcset="./benchmarks/assets/crystal-projects-light.svg">
  <img alt="Crystal LSP per-project breakdown across lavinmq, marmennill, kemal, and crystal-db" src="./benchmarks/assets/crystal-projects-light.svg" width="100%">
</picture>
</details>

### Cross-language comparison

Seven workloads across six languages (27.5k–37.4k nonblank production LOC each), measured offline under seccomp with verified-only latency and Linux `/proc` process-tree memory.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="./benchmarks/assets/cross-language-scorecard-dark.svg">
  <source media="(prefers-color-scheme: light)" srcset="./benchmarks/assets/cross-language-scorecard-light.svg">
  <img alt="Cross-language LSP benchmark performance, readiness, latency, and full memory breakdown" src="./benchmarks/assets/cross-language-scorecard-light.svg" width="100%">
</picture>

<details>
<summary>Pinned repositories, 30-probe validity gate, diagnostics, and editor features</summary>
<br>
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="./benchmarks/assets/cross-language-features-dark.svg">
  <source media="(prefers-color-scheme: light)" srcset="./benchmarks/assets/cross-language-features-light.svg">
  <img alt="Cross-language pinned repositories, 30-probe response gate breakdown, diagnostics, editor features, and binary size" src="./benchmarks/assets/cross-language-features-light.svg" width="100%">
</picture>
</details>

### Benchmark a single server

Pass project names to `setup_corpora.sh` to fetch only the repos you want, then point `--server` at your binary:

```sh
benchmarks/setup_corpora.sh kemal crystal-db lavinmq
python3 benchmarks/run_benchmarks.py \
  --project kemal \
  --server mylsp=/path/to/mylsp \
  --verbose
```

To sample and benchmark any local Crystal shard without fetching the pinned repos:

```sh
python3 benchmarks/sample_probes.py --repo /path/to/my_app --output /tmp/my_probes.json
python3 benchmarks/verify_probes.py --repo /path/to/my_app --probes /tmp/my_probes.json
python3 benchmarks/run_benchmarks.py --repo /path/to/my_app --probes /tmp/my_probes.json --server mylsp=/path/to/mylsp
```

### Reproduce timed runs in Docker

Timing and memory measurements read Linux `/proc` and need consistent CPU and memory caps. Build the included Crystal 1.22.3 image and run inside a capped container:

```sh
docker build -t crystal-lsp-bench .
docker run --rm --cpus=6 --memory=8g \
  -v "$PWD:/workspace" \
  crystal-lsp-bench bash -lc '
    benchmarks/setup_corpora.sh
    python3 benchmarks/sample_probes.py --check
    python3 benchmarks/verify_probes.py
    python3 benchmarks/run_benchmarks.py --server clear-ls=/path/to/clear-ls --server marmennill=/path/to/marmennill --server microlite=/path/to/microlite
  '
```

## Limitations

- **Trusted inputs only:** Crystal compilation can execute macros and shell commands. Only run these tools against repos and LSP binaries you trust.
- **What LSP Audit does not check:** `lsp_audit` checks protocol safety, self-consistency, and edit resilience. It does not check whether inferred types are right, and it speaks stdio directly rather than testing editor plugins.
- **Compiler-oracle bias in `v2` benchmarks:** `compiler_facts.cr` only observes code instantiated from one entry point. Exact-multiset scoring on `references` and `rename` can penalize static analyzers for finding legitimate uses in uncalled methods or `spec/`.
- **Targetless libraries:** `kemal` and `crystal-db` use small driver files during probe sampling so stock `Crystal::Compiler` has an entry point. Language servers still see the unmodified library tree, with optional per-server entry-point configs measured alongside default sessions.

## Self-tests and license

Both suites include offline unit tests, including a mock LSP with 16 fault-injection modes for `lsp_audit`:

```sh
python3 -m unittest discover -s lsp_audit/tests -t . -v
python3 -m unittest discover -s benchmarks -v
```

Licensed under the [MIT License](./LICENSE). See [CONTRIBUTING.md](./CONTRIBUTING.md) before opening a pull request.
