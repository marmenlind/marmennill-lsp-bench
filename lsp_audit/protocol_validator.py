"""Pure, side-effect-free LSP response validators."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from lsp_audit.protocol_client import uri_to_path, utf16_len
from lsp_audit.types import Finding, StatsTracker


class LineCache:
    """Lazy cache mapping file URIs to split lines for fast cross-file range checks."""

    def __init__(self) -> None:
        self._cache: dict[str, list[str] | None] = {}
        self._trailing_nl: dict[str, bool] = {}

    def put_text(self, uri: str, text: str) -> list[str]:
        self._trailing_nl[uri] = text.endswith(("\n", "\r"))
        lines = text.splitlines()
        self._cache[uri] = lines
        return lines

    def ends_with_newline(self, uri: str) -> bool:
        return bool(self._trailing_nl.get(uri, False))

    def get_lines(self, uri: str) -> list[str] | None:
        if uri in self._cache:
            return self._cache[uri]
        path = uri_to_path(uri)
        if path is None or not path.is_file():
            self._cache[uri] = None
            return None
        try:
            raw = path.read_text(encoding="utf-8", errors="replace")
            self._trailing_nl[uri] = raw.endswith(("\n", "\r"))
            lines = raw.splitlines()
        except OSError:
            lines = None
        self._cache[uri] = lines
        return lines


def check_range_in_bounds(
    rng: Any, lines: list[str], *, allow_eof_sentinel: bool = False
) -> str | None:
    """Return error string if LSP Range is malformed or out of bounds, else None."""
    if not isinstance(rng, dict):
        return f"range is not object: {type(rng).__name__}"
    start, end = rng.get("start"), rng.get("end")
    if not isinstance(start, dict) or not isinstance(end, dict):
        return "range missing start/end"
    sl, sc = start.get("line"), start.get("character")
    el, ec = end.get("line"), end.get("character")
    if not all(isinstance(x, int) and not isinstance(x, bool) for x in (sl, sc, el, ec)):
        return f"non-integer coordinates: {(sl, sc, el, ec)}"
    if sl < 0 or sc < 0 or el < 0 or ec < 0:
        return f"negative coordinates: {(sl, sc, el, ec)}"
    if (sl, sc) > (el, ec):
        return f"inverted range: {(sl, sc)} > {(el, ec)}"
    n_lines = len(lines)
    if allow_eof_sentinel and el == n_lines and ec == 0 and sl <= n_lines:
        if sl < n_lines and sc > utf16_len(lines[sl]):
            return f"start char {sc} > line length {utf16_len(lines[sl])}"
        return None
    if el >= n_lines:
        return f"end line {el} >= line count {n_lines}"
    if sl >= n_lines:
        return f"start line {sl} >= line count {n_lines}"
    s_u16 = utf16_len(lines[sl])
    e_u16 = utf16_len(lines[el])
    if sc > s_u16:
        return f"start char {sc} > UTF-16 length {s_u16} on line {sl}"
    if ec > e_u16:
        return f"end char {ec} > UTF-16 length {e_u16} on line {el}"
    return None


def _range_contains(outer: dict[str, Any], inner: dict[str, Any]) -> bool:
    os, oe = (outer["start"]["line"], outer["start"]["character"]), (outer["end"]["line"], outer["end"]["character"])
    ins, ine = (inner["start"]["line"], inner["start"]["character"]), (inner["end"]["line"], inner["end"]["character"])
    return os <= ins and ine <= oe


def extract_uri_ranges(result: Any) -> list[tuple[str, dict[str, Any]]]:
    """Extract (uri, range) pairs from Location | LocationLink | list."""
    if result is None:
        return []
    items = result if isinstance(result, list) else [result]
    out: list[tuple[str, dict[str, Any]]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        if "targetUri" in item:
            uri = str(item.get("targetUri") or "")
            rng = item.get("targetSelectionRange") or item.get("targetRange")
            if isinstance(rng, dict):
                out.append((uri, rng))
        elif "uri" in item and isinstance(item.get("range"), dict):
            out.append((str(item.get("uri") or ""), item["range"]))
    return out


def validate_locations_response(
    result: Any,
    cache: LineCache,
    repo: str,
    rel_file: str,
    line_0b: int,
    col_utf16: int,
    method: str,
    stats: StatsTracker,
) -> list[Finding]:
    findings: list[Finding] = []
    pairs = extract_uri_ranges(result)
    if not pairs:
        return findings
    for uri, rng in pairs:
        path = uri_to_path(uri)
        if path is None or not path.is_file():
            stats.record_fail("PROTO-INVALID-URI")
            findings.append(
                Finding(
                    "PROTO-INVALID-URI", "error", repo, rel_file, line_0b, col_utf16,
                    f"{method} returned nonexistent/invalid URI",
                    f"URI '{uri}' does not resolve to an existing file on disk.",
                    {"method": method, "uri": uri},
                )
            )
            continue
        stats.record_pass("PROTO-INVALID-URI")
        lines = cache.get_lines(uri)
        if lines is not None:
            err = check_range_in_bounds(rng, lines)
            if err:
                stats.record_fail("PROTO-OOB-RANGE")
                findings.append(
                    Finding(
                        "PROTO-OOB-RANGE", "error", repo, rel_file, line_0b, col_utf16,
                        f"{method} returned out-of-bounds range",
                        f"Target {uri}: {err}",
                        {"method": method, "uri": uri, "range": rng},
                    )
                )
            else:
                stats.record_pass("PROTO-OOB-RANGE")
    return findings


def validate_local_ranges(
    ranges: list[dict[str, Any]],
    file_uri: str,
    cache: LineCache,
    repo: str,
    rel_file: str,
    line_0b: int,
    col_utf16: int,
    method: str,
    stats: StatsTracker,
    *,
    allow_eof_sentinel: bool = False,
) -> list[Finding]:
    findings: list[Finding] = []
    lines = cache.get_lines(file_uri)
    if lines is None or not ranges:
        return findings
    for rng in ranges:
        err = check_range_in_bounds(rng, lines, allow_eof_sentinel=allow_eof_sentinel)
        if err:
            stats.record_fail("PROTO-OOB-RANGE")
            findings.append(
                Finding(
                    "PROTO-OOB-RANGE", "error", repo, rel_file, line_0b, col_utf16,
                    f"{method} returned out-of-bounds range",
                    err,
                    {"method": method, "range": rng},
                )
            )
        else:
            stats.record_pass("PROTO-OOB-RANGE")
    return findings


def validate_semantic_tokens(
    result: Any,
    file_uri: str,
    cache: LineCache,
    capabilities: dict[str, Any],
    repo: str,
    rel_file: str,
    stats: StatsTracker,
) -> list[Finding]:
    if result is None:
        return []
    lines = cache.get_lines(file_uri)
    if lines is None:
        return []
    data = result.get("data") if isinstance(result, dict) else None
    if not isinstance(data, list) or (len(data) % 5 != 0):
        stats.record_fail("PROTO-SEMANTIC-TOKENS")
        return [Finding(
            "PROTO-SEMANTIC-TOKENS", "error", repo, rel_file, 0, 0,
            "Invalid semanticTokens payload shape",
            f"Expected list length divisible by 5, got {type(data).__name__} len={len(data) if isinstance(data, list) else -1}.",
            {"method": "textDocument/semanticTokens/full"},
        )]
    legend = (capabilities.get("semanticTokensProvider") or {}).get("legend") or {}
    max_ttype = len(legend.get("tokenTypes") or [])
    cur_line, cur_col = 0, 0
    for idx in range(0, len(data), 5):
        dl, ds, length, ttype, tmod = data[idx : idx + 5]
        if any(not isinstance(v, int) or isinstance(v, bool) or v < 0 for v in (dl, ds, length, ttype, tmod)):
            stats.record_fail("PROTO-SEMANTIC-TOKENS")
            return [Finding("PROTO-SEMANTIC-TOKENS", "error", repo, rel_file, cur_line, cur_col,
                            "Negative or non-int semantic token tuple", f"Tuple at {idx}: {(dl, ds, length, ttype, tmod)}", {})]
        cur_line += dl
        cur_col = ds if dl > 0 else cur_col + ds
        if cur_line >= len(lines) or cur_col + length > utf16_len(lines[cur_line]):
            stats.record_fail("PROTO-SEMANTIC-TOKENS")
            return [Finding("PROTO-SEMANTIC-TOKENS", "error", repo, rel_file, cur_line, cur_col,
                            "Semantic token out of bounds",
                            f"Token at line={cur_line} col={cur_col} len={length} exceeds file bounds.", {"idx": idx})]
        if max_ttype and ttype >= max_ttype:
            stats.record_fail("PROTO-SEMANTIC-TOKENS")
            return [Finding("PROTO-SEMANTIC-TOKENS", "error", repo, rel_file, cur_line, cur_col,
                            "Semantic token type index out of legend range",
                            f"tokenType={ttype} >= legend len={max_ttype}.", {"idx": idx})]
    stats.record_pass("PROTO-SEMANTIC-TOKENS")
    return []


def validate_document_symbols(
    result: Any,
    file_uri: str,
    cache: LineCache,
    repo: str,
    rel_file: str,
    stats: StatsTracker,
) -> list[Finding]:
    if result is None:
        return []
    if not isinstance(result, list):
        stats.record_fail("PROTO-DOC-SYMBOL")
        return [Finding("PROTO-DOC-SYMBOL", "error", repo, rel_file, 0, 0, "documentSymbol returned non-list", str(type(result)), {})]
    lines = cache.get_lines(file_uri)
    if lines is None:
        return []
    findings: list[Finding] = []

    def _walk(sym: Any) -> None:
        if not isinstance(sym, dict) or not str(sym.get("name") or "").strip():
            findings.append(Finding("PROTO-DOC-SYMBOL", "error", repo, rel_file, 0, 0, "Symbol missing non-empty name", str(sym), {}))
            return
        if "location" in sym:
            loc = sym["location"]
            findings.extend(validate_locations_response(loc, cache, repo, rel_file, 0, 0, "textDocument/documentSymbol", stats))
            return
        rng, sel = sym.get("range"), sym.get("selectionRange")
        allow_eof = cache.ends_with_newline(file_uri)
        e1 = check_range_in_bounds(rng, lines, allow_eof_sentinel=allow_eof)
        e2 = check_range_in_bounds(sel, lines, allow_eof_sentinel=allow_eof)
        if e1 or e2 or not _range_contains(rng, sel):
            findings.append(Finding(
                "PROTO-DOC-SYMBOL", "error", repo, rel_file,
                int((sel or rng or {}).get("start", {}).get("line", 0)), 0,
                f"Malformed DocumentSymbol '{sym.get('name')}'",
                e1 or e2 or "range does not contain selectionRange",
                {"name": sym.get("name"), "range": rng, "selectionRange": sel},
            ))
        for child in sym.get("children") or []:
            _walk(child)

    for item in result:
        _walk(item)
    if findings:
        stats.record_fail("PROTO-DOC-SYMBOL")
    else:
        stats.record_pass("PROTO-DOC-SYMBOL")
    return findings


def validate_folding_ranges(
    result: Any,
    file_uri: str,
    cache: LineCache,
    repo: str,
    rel_file: str,
    stats: StatsTracker,
) -> list[Finding]:
    if result is None:
        return []
    if not isinstance(result, list):
        stats.record_fail("PROTO-FOLDING-RANGE")
        return [Finding("PROTO-FOLDING-RANGE", "error", repo, rel_file, 0, 0, "foldingRange returned non-list", str(type(result)), {})]
    lines = cache.get_lines(file_uri)
    if lines is None:
        return []
    n_lines = len(lines)
    for fr in result:
        sl = fr.get("startLine") if isinstance(fr, dict) else None
        el = fr.get("endLine") if isinstance(fr, dict) else None
        if not isinstance(sl, int) or not isinstance(el, int) or sl < 0 or el < sl or el >= n_lines:
            stats.record_fail("PROTO-FOLDING-RANGE")
            return [Finding("PROTO-FOLDING-RANGE", "error", repo, rel_file, int(sl or 0), 0,
                            "Invalid foldingRange bounds", f"startLine={sl}, endLine={el}, line_count={n_lines}", {"foldingRange": fr})]
    stats.record_pass("PROTO-FOLDING-RANGE")
    return []


def validate_selection_ranges(
    result: Any,
    file_uri: str,
    cache: LineCache,
    repo: str,
    rel_file: str,
    line_0b: int,
    col_utf16: int,
    stats: StatsTracker,
) -> list[Finding]:
    if result is None:
        return []
    if not isinstance(result, list):
        stats.record_fail("PROTO-SELECTION-RANGE")
        return [Finding("PROTO-SELECTION-RANGE", "error", repo, rel_file, line_0b, col_utf16, "selectionRange non-list", str(type(result)), {})]
    lines = cache.get_lines(file_uri)
    if lines is None:
        return []
    allow_eof = cache.ends_with_newline(file_uri)
    for item in result:
        cur, depth = item, 0
        while isinstance(cur, dict) and depth < 256:
            rng = cur.get("range")
            err = check_range_in_bounds(rng, lines, allow_eof_sentinel=allow_eof)
            if err:
                stats.record_fail("PROTO-SELECTION-RANGE")
                return [Finding("PROTO-SELECTION-RANGE", "error", repo, rel_file, line_0b, col_utf16,
                                "selectionRange out of bounds", err, {"range": rng})]
            parent = cur.get("parent")
            if isinstance(parent, dict):
                prng = parent.get("range")
                perr = check_range_in_bounds(prng, lines, allow_eof_sentinel=allow_eof)
                if perr or not _range_contains(prng, rng):
                    stats.record_fail("PROTO-SELECTION-RANGE")
                    return [Finding("PROTO-SELECTION-RANGE", "error", repo, rel_file, line_0b, col_utf16,
                                    "selectionRange parent containment violated", perr or f"parent {prng} !>= child {rng}", {})]
            cur = parent
            depth += 1
        if depth >= 256:
            stats.record_fail("PROTO-SELECTION-RANGE")
            return [Finding("PROTO-SELECTION-RANGE", "error", repo, rel_file, line_0b, col_utf16, "selectionRange cycle detected", "depth >= 256", {})]
    stats.record_pass("PROTO-SELECTION-RANGE")
    return []


def validate_diagnostics_list(
    diags: list[dict[str, Any]],
    file_uri: str,
    cache: LineCache,
    repo: str,
    rel_file: str,
    stats: StatsTracker,
) -> list[Finding]:
    lines = cache.get_lines(file_uri)
    if lines is None:
        return []
    n_lines = len(lines)
    has_eof_line = cache.ends_with_newline(file_uri)
    for diag in diags:
        if not isinstance(diag, dict) or not isinstance(diag.get("message"), str) or not diag["message"].strip():
            stats.record_fail("PROTO-DIAG-RANGE")
            return [Finding("PROTO-DIAG-RANGE", "error", repo, rel_file, 0, 0, "Diagnostic missing message", str(diag), {})]
        rng = diag.get("range")
        is_eof_pos = (
            has_eof_line
            and isinstance(rng, dict)
            and rng.get("start") == {"line": n_lines, "character": 0}
            and rng.get("end") == {"line": n_lines, "character": 0}
        )
        err = None if is_eof_pos else check_range_in_bounds(rng, lines)
        if err:
            stats.record_fail("PROTO-DIAG-RANGE")
            l0 = int((rng or {}).get("start", {}).get("line", 0))
            return [Finding("PROTO-DIAG-RANGE", "error", repo, rel_file, l0, 0,
                            "Diagnostic range out of bounds", f"{err} | msg={diag.get('message')!r}", {"diag": diag})]
    stats.record_pass("PROTO-DIAG-RANGE")
    return []
