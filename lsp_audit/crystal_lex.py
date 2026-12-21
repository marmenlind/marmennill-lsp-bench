"""Stateful Crystal lexical classifier and stratified cursor sampler."""

from __future__ import annotations

import random
import re
from lsp_audit.protocol_client import char_col_to_utf16, utf16_len
from lsp_audit.types import CrystalFileScan, CursorSample, TokenSpan

CRYSTAL_KEYWORDS = frozenset(
    {
        "abstract", "alias", "annotation", "as", "as?", "asm", "begin", "break",
        "case", "class", "def", "do", "else", "elsif", "end", "ensure", "enum",
        "extend", "false", "for", "fun", "if", "in", "include", "instance_sizeof",
        "is_a?", "lib", "macro", "module", "next", "nil", "nil?", "of", "offsetof",
        "out", "pointerof", "private", "protected", "require", "rescue", "return",
        "select", "self", "sizeof", "struct", "super", "then", "true", "type",
        "typeof", "uninitialized", "union", "unless", "until", "verbatim", "when",
        "while", "with", "yield",
    }
)
MACRO_DECL_RE = re.compile(r"^\s*(?:private\s+|protected\s+)?(?:class_)?(?:getter|property|setter|record|delegate|annotation)\b")
HEREDOC_START_RE = re.compile(r"<<(-?)(['\"]?)([A-Za-z_][A-Za-z0-9_]*)\2")
REQUIRE_LINE_RE = re.compile(r"^\s*require\s+\"([^\"]*)\"")
PERCENT_DELIMS = {"(": ")", "[": "]", "{": "}", "<": ">", "|": "|"}
REGEX_PREV_KEYWORDS = frozenset({"if", "unless", "while", "until", "when", "and", "or", "not", "return", "yield", "case", "elsif"})
REGEX_PREV_CHARS = set("([={,;~!?:&|^+-*/<>")
IDENT_START_RE = re.compile(r"@@?[A-Za-z_][A-Za-z0-9_]*|[A-Za-z_][A-Za-z0-9_]*[?!]?")


def _can_start_regex(line: str, idx: int) -> bool:
    j = idx - 1
    while j >= 0 and line[j] in " \t":
        j -= 1
    if j < 0:
        return True
    if line[j] in REGEX_PREV_CHARS:
        return True
    k = j
    while k >= 0 and (line[k].isalnum() or line[k] == "_"):
        k -= 1
    word = line[k + 1 : j + 1]
    return word in REGEX_PREV_KEYWORDS


def _add_zone(zones: list[tuple[int, int, str, bool]], line: str, c0: int, c1: int, zone: str, is_req: bool = False) -> None:
    if c1 <= c0:
        return
    u0, u1 = char_col_to_utf16(line, c0), char_col_to_utf16(line, c1)
    if zones and zones[-1][2] == zone and zones[-1][3] == is_req and zones[-1][1] == u0:
        prev = zones[-1]
        zones[-1] = (prev[0], u1, zone, is_req)
    else:
        zones.append((u0, u1, zone, is_req))


def scan_crystal_file(text: str) -> CrystalFileScan:
    """Classify Crystal source into UTF-16 zones and identifier TokenSpans."""
    lines = text.splitlines()
    spans: list[TokenSpan] = []
    line_zones: list[list[tuple[int, int, str, bool]]] = []

    heredoc_tag: str | None = None
    heredoc_indented = False
    percent_close: str | None = None
    percent_open: str | None = None
    percent_depth = 0
    percent_interp = False
    macro_close: str | None = None

    for line_0b, line in enumerate(lines):
        n = len(line)
        zones: list[tuple[int, int, str, bool]] = []
        line_zones.append(zones)
        is_macro_decl = bool(MACRO_DECL_RE.match(line))
        req_m = REQUIRE_LINE_RE.match(line)
        req_str_range = (req_m.start(1) - 1, req_m.end(1) + 1) if req_m else None

        if heredoc_tag is not None:
            _add_zone(zones, line, 0, n, "heredoc")
            cand = line.lstrip() if heredoc_indented else line
            if cand == heredoc_tag:
                heredoc_tag = None
            continue

        i = 0
        # Stack items: ("string" | "percent" | "interp", brace_depth, interp_allowed, close_ch, open_ch, paren_depth)
        mode = "code"
        interp_brace_stack: list[int] = []
        str_start = -1
        str_is_req = False
        pending_heredoc: tuple[str, bool] | None = None

        while i < n:
            if macro_close is not None:
                close_idx = line.find(macro_close, i)
                if close_idx == -1:
                    _add_zone(zones, line, i, n, "macro_block")
                    i = n
                else:
                    _add_zone(zones, line, i, close_idx + 2, "macro_block")
                    i = close_idx + 2
                    macro_close = None
                continue

            if percent_close is not None and not interp_brace_stack:
                zstart = i
                closed = False
                while i < n:
                    ch = line[i]
                    if ch == "\\":
                        i = min(n, i + 2)
                    elif percent_interp and ch == "#" and i + 1 < n and line[i + 1] == "{":
                        _add_zone(zones, line, zstart, i, "string_plain")
                        _add_zone(zones, line, i, i + 2, "code_punct")
                        i += 2
                        interp_brace_stack.append(1)
                        break
                    elif percent_open != percent_close and ch == percent_open:
                        percent_depth += 1
                        i += 1
                    elif ch == percent_close:
                        percent_depth -= 1
                        i += 1
                        if percent_depth <= 0:
                            _add_zone(zones, line, zstart, i, "string_plain")
                            percent_close = None
                            closed = True
                            break
                    else:
                        i += 1
                if not interp_brace_stack and not closed:
                    _add_zone(zones, line, zstart, i, "string_plain")
                continue

            ch = line[i]

            if mode == "string":
                if ch == "\\":
                    i = min(n, i + 2)
                elif ch == "#" and i + 1 < n and line[i + 1] == "{":
                    _add_zone(zones, line, str_start, i, "string_plain", str_is_req)
                    _add_zone(zones, line, i, i + 2, "code_punct")
                    i += 2
                    interp_brace_stack.append(1)
                    mode = "interp"
                elif ch == '"':
                    i += 1
                    _add_zone(zones, line, str_start, i, "string_plain", str_is_req)
                    mode = "code"
                else:
                    i += 1
                if mode == "string" and i == n:
                    _add_zone(zones, line, str_start, n, "string_plain", str_is_req)
                continue

            # In "code" or "interp"
            in_interp = bool(interp_brace_stack)
            if in_interp:
                if ch == "{":
                    interp_brace_stack[-1] += 1
                    _add_zone(zones, line, i, i + 1, "code_punct")
                    i += 1
                    continue
                if ch == "}":
                    interp_brace_stack[-1] -= 1
                    _add_zone(zones, line, i, i + 1, "code_punct")
                    i += 1
                    if interp_brace_stack[-1] == 0:
                        interp_brace_stack.pop()
                        if percent_close is not None:
                            mode = "code"
                        else:
                            mode = "string"
                            str_start = i
                    continue

            if ch in " \t":
                j = i + 1
                while j < n and line[j] in " \t":
                    j += 1
                _add_zone(zones, line, i, j, "string_interp" if in_interp else "whitespace")
                i = j
                continue

            if ch == "#" and not in_interp:
                _add_zone(zones, line, i, n, "comment")
                break
            if ch == "#" and in_interp:
                _add_zone(zones, line, i, n, "comment")
                break

            if ch == "{" and i + 1 < n and line[i + 1] in ("%", "{") and not in_interp:
                macro_close = "%}" if line[i + 1] == "%" else "}}"
                _add_zone(zones, line, i, i + 2, "macro_block")
                i += 2
                continue

            if ch == '"':
                str_start = i
                str_is_req = req_str_range is not None and i == req_str_range[0]
                mode = "string"
                i += 1
                if i == n:
                    _add_zone(zones, line, str_start, n, "string_plain", str_is_req)
                continue

            if ch == "'":
                j = i + 1
                if j < n and line[j] == "\\":
                    j += 2
                    if j <= n and j < n and line[j - 1] == "u" and j < n and line[j] == "{":
                        end_u = line.find("}", j)
                        j = end_u + 1 if end_u != -1 else n
                elif j < n:
                    j += 1
                if j < n and line[j] == "'":
                    j += 1
                _add_zone(zones, line, i, j, "string_plain")
                i = j
                continue

            if ch == "<" and i + 1 < n and line[i + 1] == "<":
                hm = HEREDOC_START_RE.match(line, i)
                if hm:
                    pending_heredoc = (hm.group(3), hm.group(1) == "-")
                    _add_zone(zones, line, i, hm.end(), "code_punct")
                    i = hm.end()
                    continue

            if ch == "%" and i + 2 < n and line[i + 1] in ("q", "Q", "w", "i") and line[i + 2] in PERCENT_DELIMS:
                kind_ch = line[i + 1]
                open_ch = line[i + 2]
                close_ch = PERCENT_DELIMS[open_ch]
                percent_open = open_ch
                percent_close = close_ch
                percent_depth = 1
                percent_interp = kind_ch == "Q"
                _add_zone(zones, line, i, i + 3, "string_plain")
                i += 3
                continue

            if ch == "/" and _can_start_regex(line, i):
                j = i + 1
                closed = False
                while j < n:
                    if line[j] == "\\":
                        j = min(n, j + 2)
                    elif line[j] == "/":
                        j += 1
                        while j < n and line[j] in "imx":
                            j += 1
                        closed = True
                        break
                    else:
                        j += 1
                if closed:
                    _add_zone(zones, line, i, j, "regex")
                    i = j
                    continue

            im = IDENT_START_RE.match(line, i)
            if im:
                c0, c1 = im.start(), im.end()
                tok = im.group(0)
                zone = "string_interp" if in_interp else "code_ident"
                _add_zone(zones, line, c0, c1, zone)
                if not in_interp:
                    after = line[c1 : c1 + 2]
                    before = line[c0 - 2 : c0] if c0 >= 2 else line[:c0]
                    is_kw = tok in CRYSTAL_KEYWORDS
                    is_nt_key = c1 < n and line[c1] == ":" and after != "::"
                    is_qual = after == "::" or before.endswith("::")
                    prefix = line[:c0].strip()
                    for mod_kw in ("abstract ", "private ", "protected "):
                        if prefix.startswith(mod_kw):
                            prefix = prefix[len(mod_kw) :].strip()
                    is_def = prefix in ("def", "class", "module", "struct", "enum", "macro") or prefix.endswith(" def")
                    kind = "ivar" if tok.startswith("@@") or tok.startswith("@") else ("const" if tok[0].isupper() else "ident")
                    spans.append(
                        TokenSpan(
                            line_0b=line_0b,
                            start_utf16=char_col_to_utf16(line, c0),
                            end_utf16=char_col_to_utf16(line, c1),
                            start_char=c0,
                            end_char=c1,
                            text=tok,
                            zone="code_ident",
                            kind=kind,
                            is_keyword=is_kw,
                            is_def_name=is_def,
                            is_named_tuple_key=is_nt_key,
                            is_qualified_segment=is_qual,
                            is_macro_decl_line=is_macro_decl,
                        )
                    )
                else:
                    spans.append(
                        TokenSpan(
                            line_0b=line_0b,
                            start_utf16=char_col_to_utf16(line, c0),
                            end_utf16=char_col_to_utf16(line, c1),
                            start_char=c0,
                            end_char=c1,
                            text=tok,
                            zone="string_interp",
                            kind="interp_ident",
                            is_keyword=tok in CRYSTAL_KEYWORDS,
                        )
                    )
                i = c1
                continue

            _add_zone(zones, line, i, i + 1, "string_interp" if in_interp else "code_punct")
            i += 1

        if pending_heredoc is not None:
            heredoc_tag, heredoc_indented = pending_heredoc

    return CrystalFileScan(lines=lines, spans=spans, line_zones=line_zones)


def zone_at(scan: CrystalFileScan, line_0b: int, utf16_col: int) -> tuple[str, bool]:
    """Return (zone_name, is_require_arg) at the given 0-based UTF-16 position."""
    if line_0b < 0 or line_0b >= len(scan.line_zones) or utf16_col < 0:
        return "oob", False
    line_u16 = utf16_len(scan.lines[line_0b])
    if utf16_col > line_u16:
        return "oob", False
    if utf16_col == line_u16:
        return "eol", False
    for u0, u1, zone, is_req in scan.line_zones[line_0b]:
        if u0 <= utf16_col < u1:
            return zone, is_req
    return "whitespace", False


def sample_stratified_cursors(
    scan: CrystalFileScan, rng: random.Random, limit: int
) -> list[CursorSample]:
    """Sample balanced cursors across code, comment, string, interp, macro, and boundaries."""
    buckets: dict[str, list[CursorSample]] = {
        "code_ident": [],
        "comment": [],
        "string_plain": [],
        "string_interp": [],
        "macro_block": [],
        "edge_boundary": [],
    }
    for sp in scan.spans:
        if sp.zone == "code_ident" and not sp.is_keyword:
            buckets["code_ident"].append(CursorSample(sp.line_0b, sp.start_utf16, "code_ident", sp))
        elif sp.zone == "string_interp" and not sp.is_keyword:
            buckets["string_interp"].append(CursorSample(sp.line_0b, sp.start_utf16, "string_interp", sp))

    for lno, zones in enumerate(scan.line_zones):
        line_str = scan.lines[lno]
        line_u16 = utf16_len(line_str)
        if not line_str.isascii() and line_u16 > 0:
            buckets["edge_boundary"].append(CursorSample(lno, min(1, line_u16), "edge_boundary", note="non_ascii"))
        for u0, u1, zone, is_req in zones:
            if zone == "comment" and (u1 - u0) >= 3:
                buckets["comment"].append(CursorSample(lno, u0 + 2, "comment", note="comment_interior"))
            elif zone == "string_plain" and not is_req and (u1 - u0) >= 4:
                buckets["string_plain"].append(CursorSample(lno, (u0 + u1) // 2, "string_plain", note="string_interior"))
            elif zone == "macro_block" and (u1 - u0) >= 4:
                buckets["macro_block"].append(CursorSample(lno, u0 + 2, "macro_block", note="macro_block"))

    if scan.lines:
        buckets["edge_boundary"].append(CursorSample(0, 0, "edge_boundary", note="bof"))
        last_line = len(scan.lines) - 1
        buckets["edge_boundary"].append(CursorSample(last_line, utf16_len(scan.lines[last_line]), "edge_boundary", note="eof"))
        non_empty = [i for i, l in enumerate(scan.lines) if len(l) > 0]
        if non_empty:
            pick = rng.choice(non_empty)
            buckets["edge_boundary"].append(CursorSample(pick, utf16_len(scan.lines[pick]), "edge_boundary", note="eol"))

    for vals in buckets.values():
        rng.shuffle(vals)

    out: list[CursorSample] = []
    order = ["code_ident", "comment", "string_plain", "string_interp", "macro_block", "edge_boundary"]
    while len(out) < limit and any(buckets.values()):
        for cat in order:
            if len(out) >= limit:
                break
            if buckets[cat]:
                out.append(buckets[cat].pop())
    return out
