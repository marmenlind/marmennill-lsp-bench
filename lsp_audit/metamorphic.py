"""Metamorphic self-consistency checkers for Crystal LSP responses."""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any

from lsp_audit.crystal_lex import CrystalFileScan, scan_crystal_file, zone_at
from lsp_audit.protocol_client import ProtocolClient, path_to_uri, uri_to_path
from lsp_audit.protocol_validator import LineCache, extract_uri_ranges
from lsp_audit.types import AuditConfig, Finding, StatsTracker, TokenSpan


def _norm_path_key(uri: str, workspace: Path) -> str:
    p = uri_to_path(uri)
    if p is None:
        return uri
    try:
        return p.resolve().relative_to(workspace.resolve()).as_posix()
    except ValueError:
        return os.path.normpath(str(p))


def _span_tuple(uri: str, rng: dict[str, Any], workspace: Path) -> tuple[str, int, int, int, int]:
    s, e = rng["start"], rng["end"]
    return (_norm_path_key(uri, workspace), int(s["line"]), int(s["character"]), int(e["line"]), int(e["character"]))


def _spans_overlap(a: dict[str, Any], b: dict[str, Any]) -> bool:
    a0, a1 = (a["start"]["line"], a["start"]["character"]), (a["end"]["line"], a["end"]["character"])
    b0, b1 = (b["start"]["line"], b["start"]["character"]), (b["end"]["line"], b["end"]["character"])
    return a0 <= b1 and b0 <= a1


def _extract_hover_text(res: Any) -> str:
    if not isinstance(res, dict):
        return ""
    contents = res.get("contents")
    if isinstance(contents, str):
        return re.sub(r"\s+", " ", contents).strip()
    if isinstance(contents, dict):
        return re.sub(r"\s+", " ", str(contents.get("value") or "")).strip()
    if isinstance(contents, list):
        parts = [c.get("value", "") if isinstance(c, dict) else str(c) for c in contents]
        return re.sub(r"\s+", " ", " ".join(parts)).strip()
    return ""


def _eligible_code_tokens(scan: CrystalFileScan, limit: int) -> list[TokenSpan]:
    cands = [
        sp for sp in scan.spans
        if sp.zone == "code_ident"
        and not sp.is_keyword
        and not sp.is_macro_decl_line
        and not sp.is_named_tuple_key
        and sp.text not in ("new", "initialize", "super")
        and not sp.text.startswith("!")
    ]
    uses = [sp for sp in cands if not sp.is_def_name]
    defs = [sp for sp in cands if sp.is_def_name]
    unique_uses: list[TokenSpan] = []
    seen_use: set[str] = set()
    extra_uses: list[TokenSpan] = []
    for sp in uses:
        if sp.text not in seen_use:
            seen_use.add(sp.text)
            unique_uses.append(sp)
        else:
            extra_uses.append(sp)
    ordered = unique_uses + defs + extra_uses
    if len(ordered) <= limit:
        return ordered
    if len(unique_uses) >= limit:
        step = len(unique_uses) / float(limit)
        return [unique_uses[int(i * step)] for i in range(limit)]
    return ordered[:limit]


def _check_def_ref_roundtrip(
    client: ProtocolClient,
    workspace: Path,
    uri: str,
    rel: str,
    sp: TokenSpan,
    cache: LineCache,
    repo: str,
    cfg: AuditConfig,
    stats: StatsTracker,
    findings: list[Finding],
) -> None:
    if not client.server_capabilities.get("definitionProvider") or not client.server_capabilities.get("referencesProvider"):
        return
    if sp.is_qualified_segment:
        return
    pos = {"line": sp.line_0b, "character": sp.start_utf16}
    def_res, _, to, err_c, _ = client.request("textDocument/definition", {"textDocument": {"uri": uri}, "position": pos}, cfg.request_timeout_s)
    if to or err_c is not None:
        return
    pairs = extract_uri_ranges(def_res)
    if len(pairs) != 1:
        return
    t_uri, t_rng = pairs[0]
    t_rel = _norm_path_key(t_uri, workspace)
    if t_rel.startswith(("/", "lib/", "stdlib:")) or ":\\" in t_rel or ":/" in t_rel:
        return
    t_line = int(t_rng["start"]["line"])
    t_col = int(t_rng["start"]["character"])
    if t_rel == rel and t_line == sp.line_0b:
        return
    t_lines = cache.get_lines(t_uri)
    if t_lines is None or t_line >= len(t_lines):
        return
    tline_txt = t_lines[t_line]
    if "{%" in tline_txt or "{{" in tline_txt or re.match(
        r"^\s*(?:private\s+|protected\s+)?(?:class_)?(?:getter|property|properties|setter|record|delegate|annotation)\b",
        tline_txt,
    ):
        return

    ref_params = {"textDocument": {"uri": t_uri}, "position": {"line": t_line, "character": t_col}, "context": {"includeDeclaration": True}}
    ref_res, _, to2, err_c2, _ = client.request("textDocument/references", ref_params, cfg.request_timeout_s)
    if to2 or err_c2 is not None:
        return
    ref_pairs = extract_uri_ranges(ref_res)
    use_rng = {"start": {"line": sp.line_0b, "character": sp.start_utf16}, "end": {"line": sp.line_0b, "character": sp.end_utf16}}
    found = any(_norm_path_key(ru, workspace) == rel and _spans_overlap(rr, use_rng) for ru, rr in ref_pairs)
    if found:
        stats.record_pass("META-DEF-REF-ROUNDTRIP")
        return

    after_open_info = ""
    t_path = uri_to_path(t_uri)
    if not ref_pairs and t_path is not None and t_path.is_file() and t_uri not in client._opened_versions:
        client.did_open(t_path)
        ref2_res, _, to3, err3, _ = client.request("textDocument/references", ref_params, cfg.request_timeout_s)
        client.did_close(t_path)
        if not to3 and err3 is None:
            ref2_pairs = extract_uri_ranges(ref2_res)
            found2 = any(_norm_path_key(ru, workspace) == rel and _spans_overlap(rr, use_rng) for ru, rr in ref2_pairs)
            after_open_info = f"; after didOpen: {len(ref2_pairs)} hits, caller_present={found2}"

    stats.record_fail("META-DEF-REF-ROUNDTRIP")
    findings.append(Finding(
        "META-DEF-REF-ROUNDTRIP", "warning", repo, rel, sp.line_0b, sp.start_utf16,
        f"Definition -> References roundtrip broken for '{sp.text}'",
        f"definition jumped to {t_rel}:{t_line + 1}, references there had {len(ref_pairs)} hits and omitted caller{after_open_info}.",
        {"symbol": sp.text, "target": f"{t_rel}:{t_line + 1}:{t_col}"},
    ))


def _check_refs_and_highlights(
    client: ProtocolClient,
    workspace: Path,
    uri: str,
    rel: str,
    scan: CrystalFileScan,
    sp: TokenSpan,
    repo: str,
    cfg: AuditConfig,
    stats: StatsTracker,
    findings: list[Finding],
) -> None:
    if not client.server_capabilities.get("referencesProvider"):
        return
    td_pos = {"textDocument": {"uri": uri}, "position": {"line": sp.line_0b, "character": sp.start_utf16}}
    r_true_raw, _, to1, e1, _ = client.request("textDocument/references", {**td_pos, "context": {"includeDeclaration": True}}, cfg.request_timeout_s)
    if to1 or e1 is not None:
        return
    r_true = extract_uri_ranges(r_true_raw)
    if not r_true:
        return
    r_false_raw, _, to2, e2, _ = client.request("textDocument/references", {**td_pos, "context": {"includeDeclaration": False}}, cfg.request_timeout_s)
    if to2 or e2 is not None:
        return
    r_false = extract_uri_ranges(r_false_raw)

    set_true = {_span_tuple(u, r, workspace) for u, r in r_true}
    set_false = {_span_tuple(u, r, workspace) for u, r in r_false}
    if len(set_true) != len(r_true) or len(set_false) != len(r_false) or not set_false.issubset(set_true):
        stats.record_fail("META-REF-SUBSET")
        findings.append(Finding(
            "META-REF-SUBSET", "error", repo, rel, sp.line_0b, sp.start_utf16,
            f"references includeDeclaration subset/uniqueness violated for '{sp.text}'",
            f"len(true)={len(r_true)} (unique {len(set_true)}), len(false)={len(r_false)} (unique {len(set_false)}), diff={len(set_false - set_true)}",
            {"symbol": sp.text},
        ))
    else:
        stats.record_pass("META-REF-SUBSET")

    if client.server_capabilities.get("documentHighlightProvider"):
        hl_raw, _, to3, e3, _ = client.request("textDocument/documentHighlight", td_pos, cfg.request_timeout_s)
        if to3 or e3 is not None or not isinstance(hl_raw, list) or not hl_raw:
            return
        same_file_refs = [r for u, r in r_true if _norm_path_key(u, workspace) == rel]
        bad_hl = False
        reason = ""
        for h in hl_raw:
            rng = h.get("range") if isinstance(h, dict) else None
            if not isinstance(rng, dict):
                continue
            hl_line, hl_col = int(rng["start"]["line"]), int(rng["start"]["character"])
            z, is_req = zone_at(scan, hl_line, hl_col)
            if z in ("comment", "string_plain") and not is_req:
                bad_hl = True
                reason = f"highlight fell in {z} at {hl_line + 1}:{hl_col}"
                break
            if any(t.line_0b == hl_line and t.start_utf16 == hl_col and t.is_named_tuple_key for t in scan.spans_on_line(hl_line)):
                bad_hl = True
                reason = f"highlight bled onto NamedTuple key at {hl_line + 1}:{hl_col}"
                break
            if same_file_refs and not any(_spans_overlap(rng, rr) for rr in same_file_refs):
                bad_hl = True
                reason = f"highlight at {hl_line + 1}:{hl_col} has no matching same-file reference"
                break
        if bad_hl:
            stats.record_fail("META-HIGHLIGHT-CONSISTENCY")
            findings.append(Finding("META-HIGHLIGHT-CONSISTENCY", "warning", repo, rel, sp.line_0b, sp.start_utf16,
                                    f"Inconsistent documentHighlight for '{sp.text}'", reason, {"symbol": sp.text}))
        else:
            stats.record_pass("META-HIGHLIGHT-CONSISTENCY")


def _check_token_span(
    client: ProtocolClient,
    workspace: Path,
    uri: str,
    rel: str,
    sp: TokenSpan,
    repo: str,
    cfg: AuditConfig,
    stats: StatsTracker,
    findings: list[Finding],
) -> None:
    if sp.end_utf16 - sp.start_utf16 < 3 or sp.is_qualified_segment:
        return
    p_start = {"textDocument": {"uri": uri}, "position": {"line": sp.line_0b, "character": sp.start_utf16}}
    p_end = {"textDocument": {"uri": uri}, "position": {"line": sp.line_0b, "character": sp.end_utf16 - 1}}
    ok_check = True
    if client.server_capabilities.get("definitionProvider"):
        r1, _, t1, e1, _ = client.request("textDocument/definition", p_start, cfg.request_timeout_s)
        r2, _, t2, e2, _ = client.request("textDocument/definition", p_end, cfg.request_timeout_s)
        if not (t1 or t2 or e1 is not None or e2 is not None):
            s1 = {(_norm_path_key(u, workspace), int(r["start"]["line"])) for u, r in extract_uri_ranges(r1)}
            s2 = {(_norm_path_key(u, workspace), int(r["start"]["line"])) for u, r in extract_uri_ranges(r2)}
            if s1 != s2:
                ok_check = False
                stats.record_fail("META-TOKEN-SPAN")
                findings.append(Finding(
                    "META-TOKEN-SPAN", "warning", repo, rel, sp.line_0b, sp.start_utf16,
                    f"definition differs between start and end of '{sp.text}'",
                    f"start={sorted(s1)} vs end-1={sorted(s2)}",
                    {"symbol": sp.text, "start_col": sp.start_utf16, "end_col": sp.end_utf16 - 1},
                ))
    if ok_check and client.server_capabilities.get("hoverProvider"):
        h1, _, t1, e1, _ = client.request("textDocument/hover", p_start, cfg.request_timeout_s)
        h2, _, t2, e2, _ = client.request("textDocument/hover", p_end, cfg.request_timeout_s)
        if not (t1 or t2 or e1 is not None or e2 is not None):
            tx1, tx2 = _extract_hover_text(h1), _extract_hover_text(h2)
            if tx1 != tx2:
                ok_check = False
                stats.record_fail("META-TOKEN-SPAN")
                findings.append(Finding(
                    "META-TOKEN-SPAN", "warning", repo, rel, sp.line_0b, sp.start_utf16,
                    f"hover differs across token span of '{sp.text}'",
                    f"start={tx1!r} vs end-1={tx2!r}",
                    {"symbol": sp.text},
                ))
    if ok_check:
        stats.record_pass("META-TOKEN-SPAN")


def _check_shift_and_undo(
    client: ProtocolClient,
    workspace: Path,
    fp: Path,
    rel: str,
    scan: CrystalFileScan,
    tokens: list[TokenSpan],
    repo: str,
    cfg: AuditConfig,
    stats: StatsTracker,
    findings: list[Finding],
) -> None:
    uri = path_to_uri(fp)
    orig_text = fp.read_text(encoding="utf-8", errors="replace")
    probe_tok = None
    orig_def: list[tuple[str, int]] = []
    orig_hov = ""
    for tok in tokens:
        if client.server_capabilities.get("definitionProvider"):
            dr, _, to, ec, _ = client.request("textDocument/definition", {"textDocument": {"uri": uri}, "position": {"line": tok.line_0b, "character": tok.start_utf16}}, cfg.request_timeout_s)
            if not to and ec is None:
                pairs = extract_uri_ranges(dr)
                if pairs:
                    orig_def = [(_norm_path_key(u, workspace), int(r["start"]["line"])) for u, r in pairs]
                    probe_tok = tok
                    break
        if client.server_capabilities.get("hoverProvider"):
            hr, _, to, ec, _ = client.request("textDocument/hover", {"textDocument": {"uri": uri}, "position": {"line": tok.line_0b, "character": tok.start_utf16}}, cfg.request_timeout_s)
            txt = _extract_hover_text(hr)
            if not to and ec is None and txt:
                orig_hov = txt
                probe_tok = tok
                break
    if probe_tok is None:
        return

    after_seq = client.diag_seq(uri)
    client.did_change(fp, "\n\n" + orig_text)
    client.wait_diagnostics(uri, cfg.diag_wait_timeout_s, after_seq=after_seq, settle_s=cfg.diag_settle_s)
    shifted_pos = {"textDocument": {"uri": uri}, "position": {"line": probe_tok.line_0b + 2, "character": probe_tok.start_utf16}}
    shift_ok = True
    if orig_def:
        dr2, _, to, ec, _ = client.request("textDocument/definition", shifted_pos, cfg.request_timeout_s)
        if to or ec is not None:
            shift_ok = False
            stats.record_fail("META-LINE-SHIFT")
            findings.append(Finding("META-LINE-SHIFT", "error", repo, rel, probe_tok.line_0b, probe_tok.start_utf16,
                                    f"Line shift +2 definition request failed for '{probe_tok.text}'",
                                    f"timed_out={to} error={ec}", {"symbol": probe_tok.text}))
        else:
            shifted_def = {(_norm_path_key(u, workspace), int(r["start"]["line"])) for u, r in extract_uri_ranges(dr2)}
            expected = {(p, ln + 2 if p == rel else ln) for p, ln in orig_def}
            if shifted_def != expected:
                shift_ok = False
                stats.record_fail("META-LINE-SHIFT")
                findings.append(Finding("META-LINE-SHIFT", "error", repo, rel, probe_tok.line_0b, probe_tok.start_utf16,
                                        f"Line shift +2 did not preserve definition for '{probe_tok.text}'",
                                        f"expected={sorted(expected)}, got={sorted(shifted_def)}", {"symbol": probe_tok.text}))
    elif orig_hov:
        hr2, _, to, ec, _ = client.request("textDocument/hover", shifted_pos, cfg.request_timeout_s)
        if to or ec is not None or _extract_hover_text(hr2) != orig_hov:
            shift_ok = False
            stats.record_fail("META-LINE-SHIFT")
            findings.append(Finding("META-LINE-SHIFT", "error", repo, rel, probe_tok.line_0b, probe_tok.start_utf16,
                                    f"Line shift +2 altered hover for '{probe_tok.text}'",
                                    f"timed_out={to} error={ec} expected={orig_hov!r}, got={_extract_hover_text(hr2)!r}", {"symbol": probe_tok.text}))
    if shift_ok:
        stats.record_pass("META-LINE-SHIFT")

    undo_seq = client.diag_seq(uri)
    client.did_change(fp, orig_text)
    diags_after, got_undo_diag, _ = client.wait_diagnostics(uri, cfg.diag_wait_timeout_s, after_seq=undo_seq, settle_s=cfg.diag_settle_s)
    undo_ok = True
    if got_undo_diag and any(int(d.get("severity", 1)) == 1 for d in diags_after):
        undo_ok = False
        stats.record_fail("META-UNDO-RESTORE")
        findings.append(Finding("META-UNDO-RESTORE", "error", repo, rel, 0, 0,
                                "Error diagnostics remained after reverting +2 line shift",
                                f"Remaining error count: {sum(1 for d in diags_after if int(d.get('severity', 1)) == 1)}", {}))
    if undo_ok and orig_def:
        dr3, _, to, ec, _ = client.request("textDocument/definition", {"textDocument": {"uri": uri}, "position": {"line": probe_tok.line_0b, "character": probe_tok.start_utf16}}, cfg.request_timeout_s)
        if to or ec is not None:
            undo_ok = False
            stats.record_fail("META-UNDO-RESTORE")
            findings.append(Finding("META-UNDO-RESTORE", "error", repo, rel, probe_tok.line_0b, probe_tok.start_utf16,
                                    f"Undo definition request failed for '{probe_tok.text}'",
                                    f"timed_out={to} error={ec}", {}))
        else:
            restored = {(_norm_path_key(u, workspace), int(r["start"]["line"])) for u, r in extract_uri_ranges(dr3)}
            if restored != set(orig_def):
                undo_ok = False
                stats.record_fail("META-UNDO-RESTORE")
                findings.append(Finding("META-UNDO-RESTORE", "error", repo, rel, probe_tok.line_0b, probe_tok.start_utf16,
                                        f"Undo did not restore definition for '{probe_tok.text}'",
                                        f"expected={sorted(orig_def)}, got={sorted(restored)}", {}))
    elif undo_ok and orig_hov:
        hr3, _, to, ec, _ = client.request("textDocument/hover", {"textDocument": {"uri": uri}, "position": {"line": probe_tok.line_0b, "character": probe_tok.start_utf16}}, cfg.request_timeout_s)
        if to or ec is not None or _extract_hover_text(hr3) != orig_hov:
            undo_ok = False
            stats.record_fail("META-UNDO-RESTORE")
            findings.append(Finding("META-UNDO-RESTORE", "error", repo, rel, probe_tok.line_0b, probe_tok.start_utf16,
                                    f"Undo did not restore hover for '{probe_tok.text}'",
                                    f"timed_out={to} error={ec} expected={orig_hov!r}, got={_extract_hover_text(hr3)!r}", {}))
    if undo_ok:
        stats.record_pass("META-UNDO-RESTORE")


def run_metamorphic_checks(
    client: ProtocolClient,
    workspace: Path,
    files: list[Path],
    scans: dict[Path, CrystalFileScan],
    repo: str,
    cfg: AuditConfig,
    cache: LineCache,
    stats: StatsTracker,
) -> list[Finding]:
    """Run all 5 metamorphic self-consistency checks across sampled files."""
    findings: list[Finding] = []
    for fp in files:
        if not client.is_alive():
            break
        rel = fp.relative_to(workspace).as_posix()
        text = fp.read_text(encoding="utf-8", errors="replace")
        scan = scans.get(fp) or scan_crystal_file(text)
        uri = path_to_uri(fp)
        cache.put_text(uri, text)
        after_seq = client.diag_seq(uri)
        client.did_open(fp, text=text)
        base_diags, _, _ = client.wait_diagnostics(uri, cfg.diag_wait_timeout_s, after_seq=after_seq, settle_s=cfg.diag_settle_s)
        if any(int(d.get("severity", 1)) == 1 for d in base_diags):
            continue  # Skip shift/undo baseline comparison if original file already has compile errors

        tokens = _eligible_code_tokens(scan, limit=min(10, max(4, cfg.cursors_per_file)))
        for tok in tokens:
            if not client.is_alive():
                break
            _check_def_ref_roundtrip(client, workspace, uri, rel, tok, cache, repo, cfg, stats, findings)
            _check_refs_and_highlights(client, workspace, uri, rel, scan, tok, repo, cfg, stats, findings)
            _check_token_span(client, workspace, uri, rel, tok, repo, cfg, stats, findings)
        if tokens and client.is_alive():
            _check_shift_and_undo(client, workspace, fp, rel, scan, tokens, repo, cfg, stats, findings)
    return findings
