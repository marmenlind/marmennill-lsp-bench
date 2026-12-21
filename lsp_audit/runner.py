"""End-to-end audit orchestrator across workspaces and CLI entrypoint."""

from __future__ import annotations

import argparse
import time
from pathlib import Path

from lsp_audit.cursor_fuzz import run_cursor_fuzz, select_audit_files
from lsp_audit.edit_fuzz import run_edit_fuzz
from lsp_audit.metamorphic import run_metamorphic_checks
from lsp_audit.protocol_client import ProtocolClient
from lsp_audit.protocol_validator import LineCache
from lsp_audit.report import deduplicate_findings, write_audit_reports
from lsp_audit.types import AuditConfig, Finding, RepoAuditResult, StatsTracker
import random


def audit_workspace(
    repo_name: str,
    workspace: Path,
    server_cmd: str | list[str],
    cfg: AuditConfig,
) -> RepoAuditResult:
    """Run cursor fuzzing, metamorphic checks, and edit-stream fuzzing on one repo."""
    t0 = time.perf_counter()
    stats = StatsTracker()
    findings: list[Finding] = []
    cache = LineCache()
    rng = random.Random(cfg.seed)
    ws = workspace.resolve()
    files = select_audit_files(ws, rng, cfg.max_files)

    client = ProtocolClient(server_cmd, ws, drop_privs=cfg.drop_privs, lsp_cache_dir=cfg.lsp_cache_dir)
    caps = {}
    stderr_tail: list[str] = []
    try:
        _, init_err = client.initialize(cfg.init_timeout_s)
        caps = dict(client.server_capabilities)
        if init_err:
            is_crash = not client.is_alive() or "stdout closed" in init_err or "Truncated" in init_err
            cid = "FUZZ-CRASH" if is_crash else "FUZZ-TIMEOUT"
            stats.record_fail(cid)
            findings.append(Finding(
                cid,
                "critical", repo_name, ".", 0, 0,
                "Server failed during initialize", init_err, {},
            ))
            stderr_tail = list(client.stderr_tail)
            return RepoAuditResult(
                repo=repo_name, workspace=str(ws), server_cmd=str(server_cmd),
                seed=cfg.seed, duration_s=time.perf_counter() - t0,
                capabilities=caps, stats=stats.as_dict(), findings=findings,
                vacuous_checks=stats.vacuous_checks(), server_stderr_tail=stderr_tail,
            )

        f1, scans = run_cursor_fuzz(client, ws, files, repo_name, cfg, cache, stats)
        findings.extend(f1)

        if not client.is_alive():
            client.shutdown()
            client = ProtocolClient(server_cmd, ws, drop_privs=cfg.drop_privs, lsp_cache_dir=cfg.lsp_cache_dir)
            _, re_err = client.initialize(cfg.init_timeout_s)
            if re_err:
                stderr_tail = list(client.stderr_tail)
                return RepoAuditResult(
                    repo=repo_name, workspace=str(ws), server_cmd=str(server_cmd),
                    seed=cfg.seed, duration_s=time.perf_counter() - t0,
                    capabilities=caps, stats=stats.as_dict(), findings=findings,
                    vacuous_checks=stats.vacuous_checks(), server_stderr_tail=stderr_tail,
                )

        f2 = run_metamorphic_checks(client, ws, files, scans, repo_name, cfg, cache, stats)
        findings.extend(f2)

        f3, client = run_edit_fuzz(client, server_cmd, ws, files, scans, repo_name, cfg, cache, stats)
        findings.extend(f3)
        stderr_tail = list(client.stderr_tail)
    finally:
        client.shutdown()

    return RepoAuditResult(
        repo=repo_name,
        workspace=str(ws),
        server_cmd=str(server_cmd),
        seed=cfg.seed,
        duration_s=time.perf_counter() - t0,
        capabilities=caps,
        stats=stats.as_dict(),
        findings=findings,
        vacuous_checks=stats.vacuous_checks(),
        server_stderr_tail=stderr_tail,
    )


def _parse_repo_arg(raw: str) -> tuple[str, Path]:
    if "=" in raw:
        name, p = raw.split("=", 1)
        return name.strip(), Path(p.strip())
    p = Path(raw)
    return p.name, p


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Run Crystal LSP audit across one or more workspaces.")
    ap.add_argument("--server-cmd", "--server", dest="server_cmd", required=True, help="LSP command to launch (e.g. 'marmennill --stdio')")
    ap.add_argument("--workspace", "--repo", dest="workspace", action="append", required=True, help="name=path or path (repeatable)")
    ap.add_argument("--out-dir", default="audit-reports")
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--max-files", type=int, default=8)
    ap.add_argument("--cursors-per-file", type=int, default=12)
    ap.add_argument("--edit-steps", type=int, default=5)
    ap.add_argument("--request-timeout", type=float, default=5.0)
    ap.add_argument("--init-timeout", type=float, default=60.0)
    ap.add_argument("--no-minimizer", action="store_true")
    ap.add_argument("--drop-privs", action="store_true")
    ap.add_argument("--lsp-cache-dir", default="/tmp/audit-lsp-cache")
    ap.add_argument("--fail-on-findings", action="store_true", help="exit non-zero if any findings are reported")
    args = ap.parse_args(argv)

    cfg = AuditConfig(
        seed=args.seed,
        max_files=args.max_files,
        cursors_per_file=args.cursors_per_file,
        request_timeout_s=args.request_timeout,
        init_timeout_s=args.init_timeout,
        edit_steps=args.edit_steps,
        enable_minimizer=not args.no_minimizer,
        drop_privs=args.drop_privs,
        lsp_cache_dir=args.lsp_cache_dir,
    )
    results = []
    for raw in args.workspace:
        name, ws = _parse_repo_arg(raw)
        print(f"Running audit on [{name}] ({ws})...", flush=True)
        res = audit_workspace(name, ws, args.server_cmd, cfg)
        print(f"  done [{name}] in {res.duration_s:.1f}s: findings={len(res.findings)} vacuous={len(res.vacuous_checks)}", flush=True)
        results.append(res)
    jpath, mpath = write_audit_reports(results, Path(args.out_dir))
    print(f"Wrote {jpath} and {mpath}")
    for r in results:
        unique = deduplicate_findings(r.findings)
        print(f"  [{r.repo}] duration={r.duration_s:.1f}s findings={len(unique)} unique ({len(r.findings)} total) vacuous={len(r.vacuous_checks)}")
        for f in unique:
            occ = f.repro.get("occurrences", 1)
            print(f"    [{f.severity.upper()}] {f.check_id} {f.file}:{f.line_0b + 1}:{f.col_utf16} (x{occ}): {f.summary}")
    if args.fail_on_findings and any(r.findings for r in results):
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
