# marmennill-lsp-bench

Testing and benchmarking tools for Crystal language servers, built alongside [Marmennill](https://github.com/marmenlind/marmennill).

[Why](#why) / [LSP Audit](#lsp-audit) / [Benchmarks](#benchmarks) / [Limitations](#limitations) / [Contributing](./CONTRIBUTING.md)

Both tools use the Python standard library and require Python 3.10 or later:

- **[LSP Audit](./lsp_audit/README.md):** An automated fuzzer and protocol checker you can point at any Crystal LSP binary and any Crystal repository. Needs no Crystal compiler and no Docker.
- **[Benchmarks](./benchmarks/README.md):** 760 compiler-sampled probes across four pinned Crystal repositories (`lavinmq`, `marmennill`, `kemal`, `crystal-db`), plus a six-language cross-ecosystem workload.

**Project status:** Active 0.x tooling used in daily development on Marmennill. Expect scoring refinements as more Crystal language servers are tested against it.

## Why?

While building Marmennill, I ran into two separate testing problems. Compiler-sampled benchmarks check whether a language server infers the right types on clean code, yet real editor bugs often live elsewhere: crashes on broken syntax, out-of-bounds UTF-16 ranges, bogus jumps inside comments or strings, and diagnostics that stick after undo.

I split both tools out of the main Marmennill repository for one practical reason. If you maintain another Crystal LSP, you can run these checks, inspect every probe, or fix a server config without pulling down Marmennill.

I am not pitching this as an official standard for Crystal. A single benchmark is never enough, and complementary suites like [Microlite's compiler definition suite](https://github.com/nobodywasishere/microlite/tree/main/bench) test different things. This is the exact harness I use, kept in the open so its numbers can be reproduced and challenged.

## LSP Audit

Point `lsp_audit` at any stdio LSP command and any Crystal repository to try to break the server:

- Fuzzes real `.cr` files across code, comments, and strings to catch crashes, timeouts, bad UTF-16 ranges, and bogus results outside code.
- Checks that features agree with each other, including definition and reference round-trips, cursor stability across an identifier, and unsaved line shifts.
- Replays broken in-memory edits, CRLF and Unicode offsets, undo cycles, and `$/cancelRequest` bursts, then shrinks any crash or hang into a small reproducer.

Run it directly from a checkout with no install step:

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

Each run writes JSON and Markdown reports to `audit-reports/` and prints unique findings to stdout. Any check that ran zero times is flagged as vacuous so skipped checks cannot look like passes. Pass `--fail-on-findings` to exit non-zero in CI. See [lsp_audit/README.md](./lsp_audit/README.md) for all 23 check IDs, sample output, and CLI flags.

## Benchmarks

The Crystal benchmark draws 190 `v1` probes per project (seed `20261217`) from stock `Crystal::Compiler` across definitions, type definitions, hover, references, completion, rename, inlay hints, and unsaved edits.

- Scoring rules and CLI reference: [benchmarks/README.md](./benchmarks/README.md)
- Latest Crystal LSP results: [benchmarks/RESULTS.md](./benchmarks/RESULTS.md)
- Separate six-language run: [benchmarks/CROSS_LANGUAGE.md](./benchmarks/CROSS_LANGUAGE.md)

### Benchmark a single server

Pass one or more project names to `setup_corpora.sh` to fetch a subset, then point `--server` at your binary:

```sh
benchmarks/setup_corpora.sh kemal crystal-db lavinmq
python3 benchmarks/run_benchmarks.py \
  --project kemal \
  --server mylsp=/path/to/mylsp \
  --verbose
```

You can also sample and benchmark any local Crystal shard without fetching the pinned repositories:

```sh
python3 benchmarks/sample_probes.py --repo /path/to/my_app --output /tmp/my_probes.json
python3 benchmarks/verify_probes.py --repo /path/to/my_app --probes /tmp/my_probes.json
python3 benchmarks/run_benchmarks.py --repo /path/to/my_app --probes /tmp/my_probes.json --server mylsp=/path/to/mylsp
```

### Reproduce timed runs in Docker

Timing and memory measurements read Linux `/proc` and need consistent CPU and memory limits. Build the included Crystal 1.22.3 image and run inside a capped container:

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

## Limitations

- **Trusted inputs only:** Crystal compilation can execute macros and shell commands. Only run these tools against repositories and LSP binaries you trust.
- **What LSP Audit skips:** `lsp_audit` checks protocol safety, self-consistency, and edit resilience. It does not check whether inferred types are accurate, and it speaks stdio directly rather than testing editor plugins.
- **Compiler-oracle bias in `v1` benchmarks:** `compiler_facts.cr` only observes code instantiated from one entry point. Exact-multiset scoring on `references` and `rename` can mark a static analyzer wrong when it finds valid uses in uncalled methods or `spec/`.
- **Targetless libraries:** `kemal` and `crystal-db` use small driver files during probe sampling so stock `Crystal::Compiler` has an entry point. Language servers still see the unmodified library tree.
- **Unannounced WIP servers:** Published tables exclude servers whose authors have asked to hold off before public release.

## Self-tests and license

Both suites include offline unit tests, including a mock LSP with 16 fault-injection modes for `lsp_audit`:

```sh
python3 -m unittest discover -s lsp_audit/tests -t . -v
python3 -m unittest discover -s benchmarks -v
```

Licensed under the [MIT License](./LICENSE). See [CONTRIBUTING.md](./CONTRIBUTING.md) before opening a pull request.
