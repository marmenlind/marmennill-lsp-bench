"""Deduplication and JSON/Markdown report writer for lsp_audit."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from lsp_audit.types import ALL_CHECK_IDS, Finding, RepoAuditResult


def deduplicate_findings(findings: list[Finding]) -> list[Finding]:
    """Deduplicate findings by (check_id, repo, file, summary) keeping first repro."""
    seen: dict[tuple[str, str, str, str], Finding] = {}
    for f in findings:
        key = (f.check_id, f.repo, f.file, f.summary)
        if key not in seen:
            repro = dict(f.repro)
            repro.setdefault("occurrences", 1)
            seen[key] = Finding(
                check_id=f.check_id,
                severity=f.severity,
                repo=f.repo,
                file=f.file,
                line_0b=f.line_0b,
                col_utf16=f.col_utf16,
                summary=f.summary,
                detail=f.detail,
                repro=repro,
            )
        else:
            seen[key].repro["occurrences"] = int(seen[key].repro.get("occurrences", 1)) + 1
    return list(seen.values())


def write_audit_reports(
    results: list[RepoAuditResult],
    out_dir: Path,
    *,
    timestamp_tag: str | None = None,
) -> tuple[Path, Path]:
    """Write machine-readable JSON and human-readable Markdown audit reports."""
    out_dir.mkdir(parents=True, exist_ok=True)
    ts = timestamp_tag or datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    json_path = out_dir / f"audit-{ts}.json"
    md_path = out_dir / f"audit-{ts}.md"

    deduped_results: list[RepoAuditResult] = []
    for r in results:
        deduped_results.append(
            RepoAuditResult(
                repo=r.repo,
                workspace=r.workspace,
                server_cmd=r.server_cmd,
                seed=r.seed,
                duration_s=r.duration_s,
                capabilities=r.capabilities,
                stats=r.stats,
                findings=deduplicate_findings(r.findings),
                vacuous_checks=r.vacuous_checks,
                server_stderr_tail=r.server_stderr_tail,
            )
        )

    payload: dict[str, Any] = {
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "repos": [r.to_dict() for r in deduped_results],
    }
    json_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")

    lines: list[str] = [
        f"# Crystal LSP Audit Report ({ts})",
        "",
        "## Repo Summary",
        "",
        "| Repo | Duration | Executed Checks | Passed | Failed | Unique Findings | Vacuous Checks |",
        "|---|---:|---:|---:|---:|---:|---|",
    ]
    for r in deduped_results:
        tot_exec = sum(s.executed for s in r.stats.values())
        tot_pass = sum(s.passed for s in r.stats.values())
        tot_fail = sum(s.failed for s in r.stats.values())
        vac = ", ".join(r.vacuous_checks) if r.vacuous_checks else "none"
        lines.append(
            f"| `{r.repo}` | {r.duration_s:.1f}s | {tot_exec} | {tot_pass} | {tot_fail} | {len(r.findings)} | {vac} |"
        )

    lines.extend(["", "## Check Coverage Matrix", "", "| Check ID | " + " | ".join(r.repo for r in deduped_results) + " |"])
    lines.append("|---|" + "|".join("---:" for _ in deduped_results) + "|")
    for cid in ALL_CHECK_IDS:
        row = [cid]
        for r in deduped_results:
            st = r.stats.get(cid)
            cell = f"{st.passed}/{st.executed}" if st else "0/0"
            if st and st.failed:
                cell += f" (**{st.failed} fail**)"
            row.append(cell)
        lines.append("| " + " | ".join(row) + " |")

    lines.extend(["", "## Findings"])
    any_findings = False
    for r in deduped_results:
        if not r.findings:
            continue
        any_findings = True
        lines.extend(["", f"### `{r.repo}` ({len(r.findings)} unique)"])
        for idx, f in enumerate(r.findings, 1):
            occ = f.repro.get("occurrences", 1)
            lines.append(
                f"{idx}. **[{f.severity.upper()}] `{f.check_id}`** — `{f.file}:{f.line_0b + 1}:{f.col_utf16}` (x{occ}): {f.summary}"
            )
            lines.append(f"   - Detail: {f.detail}")
            if f.repro:
                brief = {k: v for k, v in f.repro.items() if k != "occurrences"}
                if brief:
                    lines.append(f"   - Repro: `{json.dumps(brief, ensure_ascii=False)[:300]}`")
    if not any_findings:
        lines.extend(["", "Zero findings detected."])

    md_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return json_path, md_path
