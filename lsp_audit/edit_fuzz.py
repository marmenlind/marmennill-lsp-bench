"""Edit-stream & $/cancelRequest resilience fuzzer with optional ddmin minimization."""

from __future__ import annotations

import random
import time
from pathlib import Path
from typing import Any

from lsp_audit.crystal_lex import CrystalFileScan, scan_crystal_file
from lsp_audit.minimizer import ddmin_steps
from lsp_audit.protocol_client import ProtocolClient, path_to_uri
from lsp_audit.protocol_validator import LineCache, extract_uri_ranges, validate_diagnostics_list
from lsp_audit.types import AuditConfig, Finding, StatsTracker


def _build_step_pool(rng: random.Random) -> list[dict[str, Any]]:
    pool: list[dict[str, Any]] = [
        {"op": "dot_completion"},
        {"op": "broken_def"},
        {"op": "unclosed_string"},
        {"op": "delete_end"},
        {"op": "crlf_unicode"},
    ]
    rng.shuffle(pool)
    return pool


def _apply_step(text: str, step: dict[str, Any]) -> tuple[str, int]:
    """Return (mutated_text, query_line_0b) purely in-memory."""
    op = step["op"]
    lines = text.splitlines()
    n = len(lines)
    if op == "dot_completion":
        return text.rstrip("\r\n") + "\n__audit_x = 1\n__audit_x.\n", n + 1
    if op == "broken_def":
        return text.rstrip("\r\n") + "\ndef __audit_broken(\n", n
    if op == "unclosed_string":
        return text.rstrip("\r\n") + '\n__audit_s = "unterminated\n', n
    if op == "delete_end":
        for i in range(len(lines) - 1, -1, -1):
            if lines[i].strip() == "end":
                mut = "\n".join(lines[:i] + lines[i + 1 :]) + "\n"
                return mut, max(0, i - 1)
        return text.rstrip("\r\n") + "\nif true\n  __audit_y = 1\n", n + 1
    if op == "crlf_unicode":
        crlf_body = text.replace("\r\n", "\n").replace("\n", "\r\n")
        return "# \U0001f680 \u03b1\u03b2\u03b3\r\n" + crlf_body, min(1, n)
    return text, 0


def _check_diag_version_monotonic(
    events: list[dict[str, Any]],
    max_seen: list[int],
    repo: str,
    rel: str,
    stats: StatsTracker,
    findings: list[Finding],
) -> None:
    if not events:
        return
    for ev in events:
        ver = ev.get("version")
        if ver is None:
            continue
        if max_seen and ver < max_seen[0]:
            stats.record_fail("EDIT-STALE-DIAG-VERSION")
            findings.append(Finding(
                "EDIT-STALE-DIAG-VERSION", "error", repo, rel, 0, 0,
                "Non-monotonic publishDiagnostics version",
                f"Received diagnostic version {ver} after version {max_seen[0]}.",
                {"version": ver, "max_seen_version": max_seen[0]},
            ))
            return
        if not max_seen or ver > max_seen[0]:
            if max_seen:
                max_seen[0] = ver
            else:
                max_seen.append(ver)
    stats.record_pass("EDIT-STALE-DIAG-VERSION")


def _minimize_sequence(
    server_cmd: str | list[str],
    workspace: Path,
    fp: Path,
    orig_text: str,
    steps: list[dict[str, Any]],
    target_mode: str,
    cfg: AuditConfig,
) -> list[dict[str, Any]]:
    """Replay subsequences against fresh server instances to isolate minimal trigger."""
    if len(steps) <= 1:
        return list(steps)

    def _fails(cand: list[dict[str, Any]]) -> bool:
        cl = ProtocolClient(server_cmd, workspace, drop_privs=cfg.drop_privs, lsp_cache_dir=cfg.lsp_cache_dir)
        try:
            _, init_err = cl.initialize(cfg.init_timeout_s)
            if init_err:
                return False
            uri, _ = cl.did_open(fp, text=orig_text)
            cur = orig_text
            for st in cand:
                seq0 = cl.diag_seq(uri)
                cur, qline = _apply_step(cur, st)
                cl.did_change(fp, cur)
                if cl.server_capabilities.get("hoverProvider"):
                    _, _, to, _, _ = cl.request(
                        "textDocument/hover",
                        {"textDocument": {"uri": uri}, "position": {"line": qline, "character": 0}},
                        cfg.request_timeout_s,
                    )
                    if not cl.is_alive():
                        return target_mode == "crash"
                    if to and target_mode == "timeout":
                        return True
                else:
                    time.sleep(0.05)
                if not cl.is_alive():
                    return target_mode == "crash"
                cl.wait_diagnostics(uri, min(1.5, cfg.diag_wait_timeout_s), after_seq=seq0, settle_s=0.1)
            if target_mode == "stuck_diag":
                rseq = cl.diag_seq(uri)
                cl.did_change(fp, orig_text)
                diags, got, _ = cl.wait_diagnostics(uri, cfg.diag_wait_timeout_s, after_seq=rseq, settle_s=cfg.diag_settle_s)
                return got and any(int(d.get("severity", 1)) == 1 for d in diags)
            return False
        finally:
            cl.shutdown()

    return ddmin_steps(steps, _fails)


def _run_cancel_burst(
    client: ProtocolClient,
    fp: Path,
    text: str,
    repo: str,
    rel: str,
    cfg: AuditConfig,
    stats: StatsTracker,
    findings: list[Finding],
) -> None:
    uri = path_to_uri(fp)
    for k in range(4):
        client.did_change(fp, text + f"\n# burst_{k}\n")
    method = "textDocument/hover" if client.server_capabilities.get("hoverProvider") else "textDocument/references"
    params: dict[str, Any] = {"textDocument": {"uri": uri}, "position": {"line": 0, "character": 0}}
    if method == "textDocument/references":
        params["context"] = {"includeDeclaration": True}
    req_id, q, t0 = client.send_async_request(method, params)
    client.cancel(req_id)
    _, lat_ms, timed_out, err_code, err_msg = client.await_request(req_id, q, t0, cfg.request_timeout_s, cancel_on_timeout=False)
    if not client.is_alive():
        stats.record_fail("EDIT-CRASH")
        findings.append(Finding("EDIT-CRASH", "critical", repo, rel, 0, 0, "Server crashed on rapid change + $/cancelRequest", str(err_msg), {"op": "rapid_cancel"}))
        return
    if timed_out or (err_code is not None and err_code != -32800):
        stats.record_fail("EDIT-CANCEL-ERROR")
        findings.append(Finding(
            "EDIT-CANCEL-ERROR", "error", repo, rel, 0, 0,
            f"Unexpected response after $/cancelRequest on {method}",
            f"timed_out={timed_out} lat={lat_ms:.0f}ms code={err_code} msg={err_msg}",
            {"method": method},
        ))
    else:
        stats.record_pass("EDIT-CANCEL-ERROR")


def run_edit_fuzz(
    client: ProtocolClient,
    server_cmd: str | list[str],
    workspace: Path,
    files: list[Path],
    scans: dict[Path, CrystalFileScan],
    repo: str,
    cfg: AuditConfig,
    cache: LineCache,
    stats: StatsTracker,
) -> tuple[list[Finding], ProtocolClient]:
    """Mutate open buffers purely via LSP notifications, testing crash/timeout/cancel/revert."""
    findings: list[Finding] = []
    rng = random.Random(cfg.seed + 101)
    max_edit_files = max(1, min(3, len(files)))

    for fp in files[:max_edit_files]:
        if not client.is_alive():
            client.shutdown()
            client = ProtocolClient(server_cmd, workspace, drop_privs=cfg.drop_privs, lsp_cache_dir=cfg.lsp_cache_dir)
            _, init_err = client.initialize(cfg.init_timeout_s)
            if init_err:
                break

        rel = fp.relative_to(workspace).as_posix()
        orig_text = fp.read_text(encoding="utf-8", errors="replace")
        uri = path_to_uri(fp)
        cache.put_text(uri, orig_text)
        max_seen_ver: list[int] = []

        seq0 = client.diag_seq(uri)
        client.did_open(fp, text=orig_text)
        base_diags, got0, ev0 = client.wait_diagnostics(uri, cfg.diag_wait_timeout_s, after_seq=seq0, settle_s=cfg.diag_settle_s)
        if got0:
            _check_diag_version_monotonic(ev0, max_seen_ver, repo, rel, stats, findings)
            findings.extend(validate_diagnostics_list(base_diags, uri, cache, repo, rel, stats))
        base_has_errors = any(int(d.get("severity", 1)) == 1 for d in base_diags)
        if base_has_errors:
            continue

        steps = _build_step_pool(rng)[: max(1, min(cfg.edit_steps, 5))]
        cur_text = orig_text
        executed_steps: list[dict[str, Any]] = []
        aborted = False
        outstanding_error_diag = False

        for step in steps:
            executed_steps.append(step)
            seq_before = client.diag_seq(uri)
            cur_text, qline = _apply_step(cur_text, step)
            cache.put_text(uri, cur_text)
            client.did_change(fp, cur_text)
            diags, got_d, evs = client.wait_diagnostics(uri, min(1.5, cfg.diag_wait_timeout_s), after_seq=seq_before, settle_s=0.1)
            if got_d:
                _check_diag_version_monotonic(evs, max_seen_ver, repo, rel, stats, findings)
                findings.extend(validate_diagnostics_list(diags, uri, cache, repo, rel, stats))
                outstanding_error_diag = any(int(d.get("severity", 1)) == 1 for d in diags)

            method = "textDocument/completion" if step["op"] == "dot_completion" and client.server_capabilities.get("completionProvider") else "textDocument/hover"
            if method == "textDocument/hover" and not client.server_capabilities.get("hoverProvider"):
                continue
            qchar = len(cur_text.splitlines()[qline]) if step["op"] == "dot_completion" and qline < len(cur_text.splitlines()) else 0
            _, lat_ms, to, _, err_msg = client.request(
                method,
                {"textDocument": {"uri": uri}, "position": {"line": qline, "character": qchar}},
                cfg.request_timeout_s,
            )
            if not client.is_alive():
                stats.record_fail("EDIT-CRASH")
                min_steps = _minimize_sequence(server_cmd, workspace, fp, orig_text, executed_steps, "crash", cfg) if cfg.enable_minimizer else executed_steps
                findings.append(Finding(
                    "EDIT-CRASH", "critical", repo, rel, qline, qchar,
                    f"Server crashed during edit sequence ({step['op']})",
                    f"exit_code={client.exit_code()} err={err_msg}",
                    {"steps": executed_steps, "minimized_steps": min_steps},
                ))
                aborted = True
                break
            stats.record_pass("EDIT-CRASH")
            if to:
                stats.record_fail("EDIT-TIMEOUT")
                min_steps = _minimize_sequence(server_cmd, workspace, fp, orig_text, executed_steps, "timeout", cfg) if cfg.enable_minimizer else executed_steps
                findings.append(Finding(
                    "EDIT-TIMEOUT", "error", repo, rel, qline, qchar,
                    f"{method} timed out ({lat_ms:.0f}ms) during edit ({step['op']})",
                    f"Timed out after {cfg.request_timeout_s}s.",
                    {"steps": executed_steps, "minimized_steps": min_steps},
                ))
                aborted = True
                break
            stats.record_pass("EDIT-TIMEOUT")
            if step["op"] == "crlf_unicode" and client.server_capabilities.get("definitionProvider"):
                cres, _, cto, cec, _ = client.request(
                    "textDocument/definition",
                    {"textDocument": {"uri": uri}, "position": {"line": 0, "character": 2}},
                    cfg.request_timeout_s,
                )
                if not cto and cec is None:
                    if extract_uri_ranges(cres):
                        stats.record_fail("FUZZ-COMMENT-LEAK")
                        findings.append(Finding(
                            "FUZZ-COMMENT-LEAK", "warning", repo, rel, 0, 2,
                            "textDocument/definition resolved inside injected UTF-16 comment",
                            f"Returned {cres}", {"op": "crlf_unicode"},
                        ))
                    else:
                        stats.record_pass("FUZZ-COMMENT-LEAK")

        if aborted:
            continue

        _run_cancel_burst(client, fp, cur_text, repo, rel, cfg, stats, findings)
        if not client.is_alive():
            continue

        with client._diag_cond:
            evs_now = client._diag_events.get(uri)
            if evs_now:
                outstanding_error_diag = any(int(d.get("severity", 1)) == 1 for d in evs_now[-1]["diagnostics"])
                rev_seq = int(evs_now[-1]["seq"])
            else:
                rev_seq = int(getattr(client, "_diag_seq", {}).get(uri, 0))
        cache.put_text(uri, orig_text)
        client.did_change(fp, orig_text)
        rev_diags, got_rev, ev_rev = client.wait_diagnostics(uri, cfg.diag_wait_timeout_s, after_seq=rev_seq, settle_s=cfg.diag_settle_s)
        if got_rev:
            _check_diag_version_monotonic(ev_rev, max_seen_ver, repo, rel, stats, findings)
        if (got_rev and any(int(d.get("severity", 1)) == 1 for d in rev_diags)) or (not got_rev and outstanding_error_diag):
            stats.record_fail("EDIT-STUCK-DIAG")
            min_steps = _minimize_sequence(server_cmd, workspace, fp, orig_text, executed_steps, "stuck_diag", cfg) if cfg.enable_minimizer else executed_steps
            detail = (
                "No post-revert diagnostic clearing notification received after earlier error diagnostics"
                if not got_rev
                else f"Remaining errors: {[d.get('message') for d in rev_diags if int(d.get('severity', 1)) == 1][:3]}"
            )
            findings.append(Finding(
                "EDIT-STUCK-DIAG", "error", repo, rel, 0, 0,
                "Error diagnostics stuck after full buffer revert",
                detail,
                {"steps": executed_steps, "minimized_steps": min_steps},
            ))
        else:
            stats.record_pass("EDIT-STUCK-DIAG")

        client.did_close(fp)
    return findings, client
