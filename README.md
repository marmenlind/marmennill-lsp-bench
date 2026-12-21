# marmennill-lsp-bench

Standalone home for **LSP Audit** and the compiler-sampled benchmark suite used while building [Marmennill](https://github.com/marmenlind/marmennill).

This repo is kept separate so anyone working on Crystal language servers can inspect the methodology, run checks, or submit pull requests for server configs and scoring fixes without pulling down all of Marmennill. Both tools use the Python standard library only (Python 3.10+).

## 1. LSP Audit (`lsp_audit/`)

An automated fuzzer and sanity checker you can point at any Crystal LSP binary and any Crystal repo. It needs no Docker container and no Crystal compiler:

- Fuzzes real `.cr` files across code, comments, and strings to catch crashes, timeouts, out-of-bounds UTF-16 ranges, and bogus results inside comments or strings.
- Checks that features agree with each other, like definition/reference round-trips, querying different spots on the same identifier, and shifting lines in an unsaved buffer.
- Sends broken in-memory edits, CRLF/Unicode text, undo cycles, and `$/cancelRequest` bursts, then shrinks any crash or hang into a small reproducer.

### Run LSP Audit

```sh
python3 -m lsp_audit \
  --server "microlite --stdio" \
  --repo /path/to/crystal-project
```

Or install the `crystal-lsp-audit` command locally:

```sh
pip install -e .
crystal-lsp-audit --server "marmennill --stdio" --repo /path/to/crystal-project
```

Reports are written to `audit-reports/` as both JSON and Markdown, including a check coverage matrix that flags any check that ran zero times. Common options:

- `--repo NAME=/path/to/repo` (repeatable) to audit multiple repos in one run.
- `--max-files 8`, `--cursors-per-file 12`, `--edit-steps 5`, `--seed 42` to adjust depth and determinism.
- `--request-timeout 5`, `--init-timeout 60` for slower cold startups.
- `--fail-on-findings` to exit non-zero in CI when findings are reported.

## 2. Compiler-Sampled Benchmarks (`benchmarks/`)

760 deterministic `v1` probes across four pinned Crystal repos (`lavinmq`, `marmennill`, `kemal`, `crystal-db`), sampled from stock `Crystal::Compiler` (`seed=20261217`), plus a six-language cross-ecosystem workload.

- Methodology and CLI reference: [benchmarks/README.md](./benchmarks/README.md)
- Latest Crystal LSP results: [benchmarks/RESULTS.md](./benchmarks/RESULTS.md)
- Latest cross-language results: [benchmarks/CROSS_LANGUAGE.md](./benchmarks/CROSS_LANGUAGE.md)

### Benchmark your own server on a pinned project

Pass optional project names to `setup_corpora.sh` (or omit them to fetch all four) and point `--server` at your LSP binary:

```sh
benchmarks/setup_corpora.sh kemal crystal-db lavinmq
python3 benchmarks/run_benchmarks.py --project kemal --server mylsp=/path/to/mylsp --verbose
```

### Reproduce timed runs in Docker

Benchmark runs use Linux `/proc` for process-tree RSS sampling and benefit from consistent CPU and memory caps. Build the included Crystal 1.22.3 image and run inside a capped container:

```sh
docker build -t crystal-lsp-bench .
docker run --rm --cpus=6 --memory=8g \
  -v "$PWD:/workspace" \
  crystal-lsp-bench bash -lc '
    benchmarks/setup_corpora.sh
    python3 benchmarks/sample_probes.py --check
    python3 benchmarks/verify_probes.py
    python3 benchmarks/run_benchmarks.py --server marmennill=/path/to/marmennill --server microlite=/path/to/microlite
  '
```

You can also sample and benchmark your own Crystal repository without fetching the four pinned repos:

```sh
python3 benchmarks/sample_probes.py --repo /path/to/my_app --output /tmp/my_probes.json
python3 benchmarks/verify_probes.py --repo /path/to/my_app --probes /tmp/my_probes.json
python3 benchmarks/run_benchmarks.py --repo /path/to/my_app --probes /tmp/my_probes.json --server mylsp=/path/to/mylsp
```

## Offline self-tests

Both suites include offline unit tests (including a mock LSP with 16 fault-injection modes for `lsp_audit`):

```sh
python3 -m unittest discover -s lsp_audit/tests -t . -v
python3 -m unittest discover -s benchmarks -v
```

Only run trusted repositories and LSP binaries. Crystal compilation can execute macros and shell commands. Pull requests for server adapters, fairness fixes, or new conformance checks are welcome.
