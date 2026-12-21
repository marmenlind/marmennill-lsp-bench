#!/usr/bin/env python3
"""Spec-compliant mock Crystal LSP server with 16 isolated fault-injection modes."""

from __future__ import annotations

import argparse
import json
import os
import queue
import re
import sys
import threading
import time
from pathlib import Path
from typing import Any

_REPO_ROOT = str(Path(__file__).resolve().parents[2])
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from lsp_audit.crystal_lex import scan_crystal_file, zone_at
from lsp_audit.protocol_client import char_col_to_utf16, utf16_col_to_char, utf16_len

IDENT_RE = re.compile(r"@@?[A-Za-z_][A-Za-z0-9_]*|[A-Za-z_][A-Za-z0-9_]*[?!]?")


def _read_msg() -> dict[str, Any] | None:
    headers: dict[str, str] = {}
    while True:
        line = sys.stdin.buffer.readline()
        if not line:
            return None
        s = line.decode("ascii", errors="replace").strip()
        if not s:
            break
        if ":" in s:
            k, v = s.split(":", 1)
            headers[k.strip().lower()] = v.strip()
    if "content-length" not in headers:
        return None
    body = sys.stdin.buffer.read(int(headers["content-length"]))
    return json.loads(body.decode("utf-8"))


def _send_msg(payload: dict[str, Any]) -> None:
    body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    header = f"Content-Length: {len(body)}\r\n\r\n".encode("ascii")
    sys.stdout.buffer.write(header + body)
    sys.stdout.buffer.flush()


class MockCrystalServer:
    def __init__(self, fault: str = "none") -> None:
        self.fault = fault
        self.docs: dict[str, str] = {}
        self.versions: dict[str, int] = {}
        self.frozen_docs: dict[str, str] = {}
        self.saw_broken: set[str] = set()
        self.cancelled: set[int] = set()
        self.fault_fired = False

    def _effective_text(self, uri: str) -> str:
        if self.fault == "shift_stale" and uri in self.frozen_docs:
            return self.frozen_docs[uri]
        return self.docs.get(uri, "")

    def _scan_symbols(self, uri: str) -> tuple[dict[str, tuple[int, int, int]], list[tuple[str, int, int, int]], list[str]]:
        text = self._effective_text(uri)
        scan = scan_crystal_file(text)
        defs: dict[str, tuple[int, int, int]] = {}
        occs: list[tuple[str, int, int, int]] = []
        for sp in scan.spans:
            if sp.zone == "code_ident" and not sp.is_keyword:
                occs.append((sp.text, sp.line_0b, sp.start_utf16, sp.end_utf16))
                if sp.is_def_name and sp.text not in defs:
                    defs[sp.text] = (sp.line_0b, sp.start_utf16, sp.end_utf16)
        return defs, occs, scan.lines

    def _token_at(self, uri: str, line_0b: int, col_u16: int) -> tuple[str | None, int, int, str]:
        text = self._effective_text(uri)
        scan = scan_crystal_file(text)
        zone, is_req = zone_at(scan, line_0b, col_u16)
        for sp in scan.spans_on_line(line_0b):
            if sp.start_utf16 <= col_u16 < sp.end_utf16 and sp.zone == "code_ident" and not sp.is_keyword:
                return sp.text, sp.start_utf16, sp.end_utf16, zone
        return None, col_u16, col_u16, zone if not is_req else "require_str"

    def _compute_diagnostics(self, uri: str, text: str) -> list[dict[str, Any]]:
        lines = text.splitlines()
        diags: list[dict[str, Any]] = []
        for i, line in enumerate(lines):
            if "__audit_broken(" in line or '"unterminated' in line or "__audit_x." in line or "__audit_y = 1" in line:
                diags.append({
                    "range": {"start": {"line": i, "character": 0}, "end": {"line": i, "character": max(1, utf16_len(line))}},
                    "severity": 1,
                    "message": "mock syntax error",
                })
        if diags:
            self.saw_broken.add(uri)
        elif self.fault == "undo_stuck_diag" and uri in self.saw_broken:
            diags.append({
                "range": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 1}},
                "severity": 1,
                "message": "stuck phantom syntax error after revert",
            })
        if self.fault == "bad_diag_range" and not diags:
            diags.append({
                "range": {"start": {"line": len(lines) + 5, "character": 0}, "end": {"line": len(lines) + 5, "character": 2}},
                "severity": 2,
                "message": "oob diagnostic",
            })
        return diags

    def _publish_diag(self, uri: str) -> None:
        text = self.docs.get(uri, "")
        ver = self.versions.get(uri, 1)
        diags = self._compute_diagnostics(uri, text)
        _send_msg({
            "jsonrpc": "2.0",
            "method": "textDocument/publishDiagnostics",
            "params": {"uri": uri, "version": ver, "diagnostics": diags},
        })
        if self.fault == "stale_diag_version" and ver >= 2:
            _send_msg({
                "jsonrpc": "2.0",
                "method": "textDocument/publishDiagnostics",
                "params": {"uri": uri, "version": ver - 1, "diagnostics": []},
            })

    def handle(self, msg: dict[str, Any]) -> bool:
        method = msg.get("method")
        msg_id = msg.get("id")
        params = msg.get("params") or {}

        if method == "$/cancelRequest":
            cid = params.get("id")
            if isinstance(cid, int):
                self.cancelled.add(cid)
            return True
        if method == "initialized" or method == "exit":
            return method != "exit"
        if method == "initialize":
            _send_msg({
                "jsonrpc": "2.0",
                "id": msg_id,
                "result": {
                    "capabilities": {
                        "textDocumentSync": 1,
                        "definitionProvider": True,
                        "typeDefinitionProvider": True,
                        "referencesProvider": True,
                        "hoverProvider": True,
                        "completionProvider": {"triggerCharacters": ["."]},
                        "documentHighlightProvider": True,
                        "documentSymbolProvider": True,
                        "semanticTokensProvider": {"full": True, "legend": {"tokenTypes": ["namespace", "type", "method", "variable"], "tokenModifiers": []}},
                        "foldingRangeProvider": True,
                        "selectionRangeProvider": True,
                        "signatureHelpProvider": {"triggerCharacters": ["("]},
                        "documentFormattingProvider": True,
                        "workspaceSymbolProvider": True,
                    }
                },
            })
            return True
        if method == "shutdown":
            _send_msg({"jsonrpc": "2.0", "id": msg_id, "result": None})
            return True

        if method == "textDocument/didOpen":
            td = params["textDocument"]
            uri, text = td["uri"], td["text"]
            self.docs[uri] = text
            self.versions[uri] = int(td.get("version", 1))
            if uri not in self.frozen_docs:
                self.frozen_docs[uri] = text
            self._publish_diag(uri)
            return True
        if method == "textDocument/didChange":
            td = params["textDocument"]
            uri = td["uri"]
            self.versions[uri] = int(td.get("version", self.versions.get(uri, 1) + 1))
            changes = params.get("contentChanges") or []
            if changes:
                self.docs[uri] = changes[-1]["text"]
            if self.fault == "crash_on_edit" and "def __audit_broken(" in self.docs.get(uri, ""):
                os._exit(1)
            self._publish_diag(uri)
            return True
        if method == "textDocument/didClose":
            uri = params["textDocument"]["uri"]
            self.docs.pop(uri, None)
            return True

        if msg_id in self.cancelled:
            self.cancelled.discard(msg_id)
            if self.fault == "cancel_error":
                _send_msg({"jsonrpc": "2.0", "id": msg_id, "error": {"code": -32603, "message": "internal cancel failure"}})
            else:
                _send_msg({"jsonrpc": "2.0", "id": msg_id, "error": {"code": -32800, "message": "Request cancelled"}})
            return True

        td = params.get("textDocument") or {}
        uri = td.get("uri", "")
        pos = params.get("position") or {}
        line, col = int(pos.get("line", 0)), int(pos.get("character", 0))

        if method == "textDocument/hover":
            if self.fault == "hang_on_hover" and not self.fault_fired:
                self.fault_fired = True
                time.sleep(1.5)
            elif "# burst_" in self.docs.get(uri, ""):
                time.sleep(0.03)
                if msg_id in self.cancelled:
                    self.cancelled.discard(msg_id)
                    if self.fault == "cancel_error":
                        _send_msg({"jsonrpc": "2.0", "id": msg_id, "error": {"code": -32603, "message": "internal cancel failure"}})
                    else:
                        _send_msg({"jsonrpc": "2.0", "id": msg_id, "error": {"code": -32800, "message": "Request cancelled"}})
                    return True
            tok, _, _, _ = self._token_at(uri, line, col)
            res = {"contents": {"kind": "markdown", "value": f"```crystal\n{tok} : DemoType\n```"}} if tok else None
            _send_msg({"jsonrpc": "2.0", "id": msg_id, "result": res})
        elif method in ("textDocument/definition", "textDocument/typeDefinition"):
            tok, s_u16, e_u16, zone = self._token_at(uri, line, col)
            if self.fault == "bad_uri" and not self.fault_fired:
                self.fault_fired = True
                _send_msg({"jsonrpc": "2.0", "id": msg_id, "result": [{"uri": "file:///nonexistent_audit/missing.cr", "range": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 1}}}]})
                return True
            if self.fault == "oob_range" and not self.fault_fired:
                self.fault_fired = True
                _send_msg({"jsonrpc": "2.0", "id": msg_id, "result": [{"uri": uri, "range": {"start": {"line": 9999, "character": 0}, "end": {"line": 9999, "character": 5}}}]})
                return True
            if self.fault == "comment_leak" and zone == "comment":
                _send_msg({"jsonrpc": "2.0", "id": msg_id, "result": [{"uri": uri, "range": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 4}}}]})
                return True
            if self.fault == "token_span_drift" and tok and col == e_u16 - 1:
                _send_msg({"jsonrpc": "2.0", "id": msg_id, "result": None})
                return True
            defs, _, _ = self._scan_symbols(uri)
            if tok and tok in defs:
                dl, ds, de = defs[tok]
                _send_msg({"jsonrpc": "2.0", "id": msg_id, "result": [{"uri": uri, "range": {"start": {"line": dl, "character": ds}, "end": {"line": dl, "character": de}}}]})
            else:
                _send_msg({"jsonrpc": "2.0", "id": msg_id, "result": []})
        elif method == "textDocument/references":
            tok, _, _, zone = self._token_at(uri, line, col)
            if self.fault == "string_leak" and zone == "string_plain":
                _send_msg({"jsonrpc": "2.0", "id": msg_id, "result": [{"uri": uri, "range": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 4}}}]})
                return True
            inc = bool((params.get("context") or {}).get("includeDeclaration", True))
            defs, occs, _ = self._scan_symbols(uri)
            hits = [
                {"uri": uri, "range": {"start": {"line": l0, "character": s}, "end": {"line": l0, "character": e}}}
                for t, l0, s, e in occs
                if t == tok and (inc or defs.get(t) != (l0, s, e))
            ]
            if self.fault == "missing_ref_roundtrip" and tok in defs and len(hits) > 1:
                hits = [hits[0]]
            if self.fault == "ref_subset_violation" and not inc:
                hits.append({"uri": uri, "range": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 1}}})
            _send_msg({"jsonrpc": "2.0", "id": msg_id, "result": hits})
        elif method == "textDocument/documentHighlight":
            tok, _, _, _ = self._token_at(uri, line, col)
            _, occs, lines = self._scan_symbols(uri)
            hits = [
                {"range": {"start": {"line": l0, "character": s}, "end": {"line": l0, "character": e}}, "kind": 1}
                for t, l0, s, e in occs if t == tok
            ]
            if self.fault == "highlight_bleed" and hits and len(lines) > 1:
                hits.append({"range": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 1}}, "kind": 1})
            _send_msg({"jsonrpc": "2.0", "id": msg_id, "result": hits})
        elif method == "textDocument/documentSymbol":
            defs, _, lines = self._scan_symbols(uri)
            syms = [
                {
                    "name": name, "kind": 12,
                    "range": {"start": {"line": l0, "character": 0}, "end": {"line": l0, "character": len(lines[l0])}},
                    "selectionRange": {"start": {"line": l0, "character": s}, "end": {"line": l0, "character": e}},
                }
                for name, (l0, s, e) in defs.items()
            ]
            if self.fault == "bad_doc_symbol":
                syms = [{"name": "Broken", "kind": 12, "range": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 1}}, "selectionRange": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 3}}}]
            _send_msg({"jsonrpc": "2.0", "id": msg_id, "result": syms})
        elif method == "textDocument/semanticTokens/full":
            data = [0, 0, 9999, 0, 0] if self.fault == "bad_semantic_tokens" else [0, 0, 1, 0, 0]
            _send_msg({"jsonrpc": "2.0", "id": msg_id, "result": {"data": data}})
        elif method == "textDocument/foldingRange":
            lines = self._effective_text(uri).splitlines()
            if self.fault == "bad_folding_range":
                res = [{"startLine": 0, "endLine": len(lines) + 50}]
            elif len(lines) >= 2:
                res = [{"startLine": 0, "endLine": min(len(lines) - 1, 2)}]
            else:
                res = []
            _send_msg({"jsonrpc": "2.0", "id": msg_id, "result": res})
        elif method == "textDocument/selectionRange":
            lines = self._effective_text(uri).splitlines()
            max_l = max(0, len(lines) - 1)
            safe_l = min(line, max_l)
            safe_c = min(col, utf16_len(lines[safe_l])) if lines else 0
            res = [{"range": {"start": {"line": safe_l, "character": safe_c}, "end": {"line": safe_l, "character": safe_c}},
                    "parent": {"range": {"start": {"line": 0, "character": 0}, "end": {"line": max_l, "character": utf16_len(lines[max_l]) if lines else 0}}}}]
            _send_msg({"jsonrpc": "2.0", "id": msg_id, "result": res})
        elif method == "textDocument/formatting":
            lines = self._effective_text(uri).splitlines()
            res = [{"range": {"start": {"line": 0, "character": 0}, "end": {"line": len(lines), "character": 0}}, "newText": "\n".join(lines) + "\n"}]
            _send_msg({"jsonrpc": "2.0", "id": msg_id, "result": res})
        elif method == "workspace/symbol":
            first_uri = next(iter(self.docs), None)
            if not first_uri:
                _send_msg({"jsonrpc": "2.0", "id": msg_id, "result": []})
            else:
                defs, _, _ = self._scan_symbols(first_uri)
                _send_msg({"jsonrpc": "2.0", "id": msg_id, "result": [{"name": k, "kind": 12, "location": {"uri": first_uri, "range": {"start": {"line": l0, "character": s}, "end": {"line": l0, "character": e}}}} for k, (l0, s, e) in list(defs.items())[:5]]})
        elif method in ("textDocument/completion", "textDocument/signatureHelp"):
            _send_msg({"jsonrpc": "2.0", "id": msg_id, "result": [] if method == "textDocument/completion" else None})
        else:
            _send_msg({"jsonrpc": "2.0", "id": msg_id, "error": {"code": -32601, "message": "Method not found"}})
        return True


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--fault", default="none")
    args = ap.parse_args()
    srv = MockCrystalServer(fault=args.fault)
    msg_q: queue.Queue[dict[str, Any] | None] = queue.Queue()

    def _reader() -> None:
        while True:
            msg = _read_msg()
            if msg is not None and msg.get("method") == "$/cancelRequest":
                cid = (msg.get("params") or {}).get("id")
                if isinstance(cid, int):
                    srv.cancelled.add(cid)
            msg_q.put(msg)
            if msg is None:
                break

    t = threading.Thread(target=_reader, daemon=True)
    t.start()
    while True:
        msg = msg_q.get()
        if msg is None or not srv.handle(msg):
            break
    os._exit(0)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
