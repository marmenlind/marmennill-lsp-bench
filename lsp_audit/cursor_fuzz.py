"""Stratified cursor & file-level protocol fuzzer + negative-zone leak detector."""

from __future__ import annotations

import random
from pathlib import Path
from typing import Any

from lsp_audit.crystal_lex import sample_stratified_cursors, scan_crystal_file, zone_at
from lsp_audit.protocol_client import ProtocolClient, path_to_uri
from lsp_audit.protocol_validator import (
    LineCache,
    extract_uri_ranges,
    validate_diagnostics_list,
    validate_document_symbols,
    validate_folding_ranges,
    validate_local_ranges,
    validate_locations_response,
    validate_selection_ranges,
    validate_semantic_tokens,
)
from lsp_audit.types import AuditConfig, CrystalFileScan, Finding, StatsTracker


def _cap_enabled(caps: dict[str, Any], key: str) -> bool:
    val = caps.get(key)
    return bool(val)


def select_audit_files(workspace: Path, rng: random.Random, max_files: int) -> list[Path]:
    """Select diverse .cr files deterministically, preferring src/ over spec/ and lib/."""
    all_cr = [p for p in workspace.rglob("*.cr") if "/lib/" not in p.as_posix() and "/.git/" not in p.as_posix()]
    src_cr = [p for p in all_cr if "/spec/" not in p.as_posix() and "/specs/" not in p.as_posix()]
    pool = sorted(src_cr if src_cr else all_cr)
    if len(pool) <= max_files:
        return pool
    with_zones: list[Path] = []
    other: list[Path] = []
    for p in pool:
        txt = p.read_text(encoding="utf-8", errors="replace")
        has_rich = ("#" in txt) and ('"' in txt) and ("class " in txt or "module " in txt or "def " in txt)
        (with_zones if has_rich else other).append(p)
    rng.shuffle(with_zones)
    rng.shuffle(other)
    picked = (with_zones + other)[:max_files]
    return sorted(picked)


def _check_rpc(
    client: ProtocolClient,
    method: str,
    params: Any,
    timeout: float,
    repo: str,
    rel: str,
    line_0b: int,
    col_utf16: int,
    stats: StatsTracker,
    findings: list[Finding],
    *,
    crash_id: str = "FUZZ-CRASH",
    timeout_id: str = "FUZZ-TIMEOUT",
) -> tuple[Any, bool]:
    res, lat_ms, timed_out, err_code, err_msg = client.request(method, params, timeout=timeout)
    if not client.is_alive():
        stats.record_fail(crash_id)
        findings.append(Finding(
            crash_id, "critical", repo, rel, line_0b, col_utf16,
            f"Server crashed on {method}",
            f"exit_code={client.exit_code()}, err={err_msg}",
            {"method": method, "line_0b": line_0b, "col_utf16": col_utf16},
        ))
        return None, False
    stats.record_pass(crash_id)
    if timed_out:
        stats.record_fail(timeout_id)
        findings.append(Finding(
            timeout_id, "error", repo, rel, line_0b, col_utf16,
            f"{method} timed out after {lat_ms:.0f}ms",
            f"Exceeded {timeout}s request timeout.",
            {"method": method, "line_0b": line_0b, "col_utf16": col_utf16},
        ))
        return None, False
    stats.record_pass(timeout_id)
    if err_code is not None and err_code not in (-32800, -32601):
        stats.record_fail("PROTO-PROTOCOL-ERROR")
        findings.append(Finding(
            "PROTO-PROTOCOL-ERROR", "error", repo, rel, line_0b, col_utf16,
            f"Unexpected JSON-RPC error from {method}",
            f"code={err_code} message={err_msg}",
            {"method": method, "code": err_code, "message": err_msg},
        ))
        return None, True
    stats.record_pass("PROTO-PROTOCOL-ERROR")
    return res, True


def _run_file_level(
    client: ProtocolClient,
    uri: str,
    scan: CrystalFileScan,
    cache: LineCache,
    repo: str,
    rel: str,
    cfg: AuditConfig,
    stats: StatsTracker,
    findings: list[Finding],
) -> None:
    caps = client.server_capabilities
    td = {"uri": uri}
    file_methods = [
        ("documentSymbolProvider", "textDocument/documentSymbol", validate_document_symbols),
        ("foldingRangeProvider", "textDocument/foldingRange", validate_folding_ranges),
    ]
    for cap, method, fn in file_methods:
        if _cap_enabled(caps, cap):
            res, ok = _check_rpc(client, method, {"textDocument": td}, cfg.request_timeout_s, repo, rel, 0, 0, stats, findings)
            if ok:
                findings.extend(fn(res, uri, cache, repo, rel, stats))
    if _cap_enabled(caps, "semanticTokensProvider"):
        res, ok = _check_rpc(client, "textDocument/semanticTokens/full", {"textDocument": td}, cfg.request_timeout_s, repo, rel, 0, 0, stats, findings)
        if ok:
            findings.extend(validate_semantic_tokens(res, uri, cache, caps, repo, rel, stats))
    if _cap_enabled(caps, "documentFormattingProvider"):
        res, ok = _check_rpc(
            client, "textDocument/formatting",
            {"textDocument": td, "options": {"tabSize": 2, "insertSpaces": True}},
            cfg.request_timeout_s, repo, rel, 0, 0, stats, findings,
        )
        if ok and isinstance(res, list):
            ranges = [e["range"] for e in res if isinstance(e, dict) and isinstance(e.get("range"), dict)]
            findings.extend(validate_local_ranges(ranges, uri, cache, repo, rel, 0, 0, "textDocument/formatting", stats, allow_eof_sentinel=True))


def _check_negative_zone(
    zone: str,
    is_req: bool,
    method: str,
    res: Any,
    repo: str,
    rel: str,
    line_0b: int,
    col_u16: int,
    stats: StatsTracker,
    findings: list[Finding],
) -> None:
    if zone == "comment":
        has_data = bool(res) if method == "textDocument/documentHighlight" else bool(extract_uri_ranges(res))
        if has_data:
            stats.record_fail("FUZZ-COMMENT-LEAK")
            findings.append(Finding(
                "FUZZ-COMMENT-LEAK", "warning", repo, rel, line_0b, col_u16,
                f"{method} resolved inside comment",
                f"Returned non-empty result for comment cursor.",
                {"method": method, "result": res},
            ))
        else:
            stats.record_pass("FUZZ-COMMENT-LEAK")
    elif zone == "string_plain" and not is_req and method != "textDocument/typeDefinition":
        has_data = bool(res) if method == "textDocument/documentHighlight" else bool(extract_uri_ranges(res))
        if has_data:
            stats.record_fail("FUZZ-STRING-LEAK")
            findings.append(Finding(
                "FUZZ-STRING-LEAK", "warning", repo, rel, line_0b, col_u16,
                f"{method} resolved inside plain string literal",
                f"Returned non-empty result for non-require string cursor.",
                {"method": method, "result": res},
            ))
        else:
            stats.record_pass("FUZZ-STRING-LEAK")


def run_cursor_fuzz(
    client: ProtocolClient,
    workspace: Path,
    files: list[Path],
    repo: str,
    cfg: AuditConfig,
    cache: LineCache,
    stats: StatsTracker,
) -> tuple[list[Finding], dict[Path, CrystalFileScan]]:
    """Run stratified file + cursor protocol fuzzing; return findings and scanned files."""
    findings: list[Finding] = []
    scans: dict[Path, CrystalFileScan] = {}
    rng = random.Random(cfg.seed)
    caps = client.server_capabilities

    if _cap_enabled(caps, "workspaceSymbolProvider"):
        res, ok = _check_rpc(client, "workspace/symbol", {"query": ""}, cfg.request_timeout_s, repo, ".", 0, 0, stats, findings)
        if ok and isinstance(res, list):
            for sym in res[:25]:
                if isinstance(sym, dict) and isinstance(sym.get("location"), dict):
                    findings.extend(validate_locations_response(sym["location"], cache, repo, ".", 0, 0, "workspace/symbol", stats))

    for fp in files:
        if not client.is_alive():
            break
        rel = fp.relative_to(workspace).as_posix()
        text = fp.read_text(encoding="utf-8", errors="replace")
        scan = scan_crystal_file(text)
        scans[fp] = scan
        uri = path_to_uri(fp)
        cache.put_text(uri, text)
        after_seq = client.diag_seq(uri)
        client.did_open(fp, text=text)
        diags, got_diag, _ = client.wait_diagnostics(uri, cfg.diag_wait_timeout_s, after_seq=after_seq, settle_s=cfg.diag_settle_s)
        if got_diag:
            findings.extend(validate_diagnostics_list(diags, uri, cache, repo, rel, stats))

        _run_file_level(client, uri, scan, cache, repo, rel, cfg, stats, findings)
        if not client.is_alive():
            break

        samples = sample_stratified_cursors(scan, rng, cfg.cursors_per_file)
        for sample in samples:
            if not client.is_alive():
                break
            td_pos = {"textDocument": {"uri": uri}, "position": {"line": sample.line_0b, "character": sample.col_utf16}}
            zone, is_req = zone_at(scan, sample.line_0b, sample.col_utf16)

            for cap, method in [
                ("definitionProvider", "textDocument/definition"),
                ("typeDefinitionProvider", "textDocument/typeDefinition"),
            ]:
                if not _cap_enabled(caps, cap):
                    continue
                res, ok = _check_rpc(client, method, td_pos, cfg.request_timeout_s, repo, rel, sample.line_0b, sample.col_utf16, stats, findings)
                if ok:
                    findings.extend(validate_locations_response(res, cache, repo, rel, sample.line_0b, sample.col_utf16, method, stats))
                    _check_negative_zone(zone, is_req, method, res, repo, rel, sample.line_0b, sample.col_utf16, stats, findings)

            if _cap_enabled(caps, "referencesProvider"):
                ref_params = {**td_pos, "context": {"includeDeclaration": True}}
                res, ok = _check_rpc(client, "textDocument/references", ref_params, cfg.request_timeout_s, repo, rel, sample.line_0b, sample.col_utf16, stats, findings)
                if ok:
                    findings.extend(validate_locations_response(res, cache, repo, rel, sample.line_0b, sample.col_utf16, "textDocument/references", stats))
                    _check_negative_zone(zone, is_req, "textDocument/references", res, repo, rel, sample.line_0b, sample.col_utf16, stats, findings)

            if _cap_enabled(caps, "documentHighlightProvider"):
                res, ok = _check_rpc(client, "textDocument/documentHighlight", td_pos, cfg.request_timeout_s, repo, rel, sample.line_0b, sample.col_utf16, stats, findings)
                if ok and isinstance(res, list):
                    hl_ranges = [h["range"] for h in res if isinstance(h, dict) and isinstance(h.get("range"), dict)]
                    findings.extend(validate_local_ranges(hl_ranges, uri, cache, repo, rel, sample.line_0b, sample.col_utf16, "textDocument/documentHighlight", stats))
                    _check_negative_zone(zone, is_req, "textDocument/documentHighlight", res, repo, rel, sample.line_0b, sample.col_utf16, stats, findings)

            if _cap_enabled(caps, "hoverProvider"):
                res, ok = _check_rpc(client, "textDocument/hover", td_pos, cfg.request_timeout_s, repo, rel, sample.line_0b, sample.col_utf16, stats, findings)
                if ok and isinstance(res, dict) and isinstance(res.get("range"), dict):
                    findings.extend(validate_local_ranges([res["range"]], uri, cache, repo, rel, sample.line_0b, sample.col_utf16, "textDocument/hover", stats))

            if _cap_enabled(caps, "completionProvider"):
                _check_rpc(client, "textDocument/completion", td_pos, cfg.request_timeout_s, repo, rel, sample.line_0b, sample.col_utf16, stats, findings)

            if _cap_enabled(caps, "selectionRangeProvider"):
                sr_params = {"textDocument": {"uri": uri}, "positions": [{"line": sample.line_0b, "character": sample.col_utf16}]}
                res, ok = _check_rpc(client, "textDocument/selectionRange", sr_params, cfg.request_timeout_s, repo, rel, sample.line_0b, sample.col_utf16, stats, findings)
                if ok:
                    findings.extend(validate_selection_ranges(res, uri, cache, repo, rel, sample.line_0b, sample.col_utf16, stats))

            if _cap_enabled(caps, "signatureHelpProvider"):
                _check_rpc(client, "textDocument/signatureHelp", td_pos, cfg.request_timeout_s, repo, rel, sample.line_0b, sample.col_utf16, stats, findings)

    return findings, scans
