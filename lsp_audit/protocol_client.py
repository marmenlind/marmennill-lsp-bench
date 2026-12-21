"""Standalone stdio JSON-RPC 2.0 LSP client and UTF-16 coordinate helpers."""

from __future__ import annotations

import os
import queue
import shlex
import subprocess
import threading
import time
import urllib.parse
import urllib.request
from collections import defaultdict
from pathlib import Path
from typing import Any
import json


def utf16_len(text: str) -> int:
    """Return length of string in UTF-16 code units (LSP character offset units)."""
    if text.isascii():
        return len(text)
    return len(text.encode("utf-16-le")) // 2


def char_col_to_utf16(line: str, col: int) -> int:
    """Convert 0-based Python str index to 0-based UTF-16 code-unit offset."""
    clamped = max(0, min(col, len(line)))
    return utf16_len(line[:clamped])


def utf16_col_to_char(line: str, utf16_col: int) -> int:
    """Convert 0-based UTF-16 code-unit offset to 0-based Python str index."""
    if utf16_col <= 0:
        return 0
    if line.isascii():
        return min(utf16_col, len(line))
    u16 = 0
    for idx, ch in enumerate(line):
        if u16 >= utf16_col:
            return idx
        u16 += 2 if ord(ch) > 0xFFFF else 1
    return len(line)


def path_to_uri(path: Path) -> str:
    return path.resolve().as_uri()


def uri_to_path(uri: str) -> Path | None:
    if not isinstance(uri, str) or not uri.startswith("file://"):
        return None
    parsed = urllib.parse.urlparse(uri)
    raw = urllib.request.url2pathname(parsed.path)
    return Path(raw)


def _norm_ws_env(cache_base: Path) -> dict[str, str]:
    child_home = cache_base / "home"
    child_xdg = cache_base / "xdg"
    child_cry = cache_base / "crystal"
    for d in (cache_base, child_home, child_xdg, child_cry):
        d.mkdir(parents=True, exist_ok=True)
        os.chown(d, 65534, 65534)
        os.chmod(d, 0o755)
    env = dict(os.environ)
    env["HOME"] = str(child_home)
    env["XDG_CACHE_HOME"] = str(child_xdg)
    env["CRYSTAL_CACHE_DIR"] = str(child_cry)
    return env


class ProtocolClient:
    """Thread-safe stdio JSON-RPC 2.0 LSP client with async cancel and diag history."""

    def __init__(
        self,
        server_cmd: str | list[str],
        workspace: Path,
        *,
        drop_privs: bool = False,
        lsp_cache_dir: str = "/tmp/audit-lsp-cache",
    ) -> None:
        self.server_cmd = server_cmd
        self.workspace = workspace.resolve()
        self._next_id = 1
        self._lock = threading.Lock()
        self._pending: dict[int, queue.Queue[dict[str, Any]]] = {}
        self._diag_events: dict[str, list[dict[str, Any]]] = defaultdict(list)
        self._diag_seq: dict[str, int] = defaultdict(int)
        self._diag_cond = threading.Condition()
        self._opened_versions: dict[str, int] = {}
        self._closed = False
        self._eof = False
        self.server_capabilities: dict[str, Any] = {}
        self.stderr_tail: list[str] = []

        if isinstance(server_cmd, str):
            argv = shlex.split(server_cmd, posix=(os.name != "nt"))
        else:
            argv = list(server_cmd)

        popen_kwargs: dict[str, Any] = {
            "cwd": str(self.workspace),
            "stdin": subprocess.PIPE,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.PIPE,
        }
        if drop_privs and os.name == "posix" and hasattr(os, "geteuid") and os.geteuid() == 0:
            popen_kwargs["env"] = _norm_ws_env(Path(lsp_cache_dir))
            popen_kwargs["user"] = 65534
            popen_kwargs["group"] = 65534

        self.proc = subprocess.Popen(argv, **popen_kwargs)
        self._reader_thread = threading.Thread(target=self._read_loop, daemon=True)
        self._stderr_thread = threading.Thread(target=self._stderr_loop, daemon=True)
        self._reader_thread.start()
        self._stderr_thread.start()

    def is_alive(self) -> bool:
        return not self._eof and self.proc.poll() is None

    def exit_code(self) -> int | None:
        return self.proc.poll()

    def _stderr_loop(self) -> None:
        assert self.proc.stderr is not None
        while not self._closed:
            line = self.proc.stderr.readline()
            if not line:
                break
            text = line.decode("utf-8", errors="replace").rstrip()
            if text:
                self.stderr_tail.append(text)
                if len(self.stderr_tail) > 60:
                    self.stderr_tail.pop(0)

    def _send_raw(self, payload: dict[str, Any]) -> None:
        assert self.proc.stdin is not None
        body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        header = f"Content-Length: {len(body)}\r\n\r\n".encode("ascii")
        with self._lock:
            self.proc.stdin.write(header + body)
            self.proc.stdin.flush()

    def _read_loop(self) -> None:
        assert self.proc.stdout is not None
        stream = self.proc.stdout
        while not self._closed:
            headers: dict[str, str] = {}
            while True:
                line_bytes = stream.readline()
                if not line_bytes:
                    self._eof = True
                    if not self._closed:
                        try:
                            self.proc.wait(timeout=0.5)
                        except subprocess.TimeoutExpired:
                            pass
                    with self._diag_cond:
                        self._diag_cond.notify_all()
                    self._fail_pending("LSP stdout closed")
                    return
                line = line_bytes.decode("ascii", errors="replace").strip()
                if not line:
                    break
                if ":" in line:
                    k, v = line.split(":", 1)
                    headers[k.strip().lower()] = v.strip()
            length_str = headers.get("content-length")
            if not length_str:
                continue
            length = int(length_str)
            body = stream.read(length)
            if len(body) < length:
                self._eof = True
                if not self._closed:
                    try:
                        self.proc.wait(timeout=0.5)
                    except subprocess.TimeoutExpired:
                        pass
                with self._diag_cond:
                    self._diag_cond.notify_all()
                self._fail_pending("Truncated LSP payload")
                return
            try:
                msg = json.loads(body.decode("utf-8", errors="replace"))
            except json.JSONDecodeError:
                continue
            self._dispatch_incoming(msg)

    def _fail_pending(self, reason: str) -> None:
        with self._lock:
            for q in self._pending.values():
                q.put({"error": {"code": -32000, "message": reason}})
            self._pending.clear()

    def _dispatch_incoming(self, msg: dict[str, Any]) -> None:
        if "id" in msg and "method" not in msg:
            req_id = msg["id"]
            with self._lock:
                q = self._pending.pop(req_id, None)
            if q is not None:
                q.put(msg)
            return

        method = msg.get("method")
        if "id" in msg and method:
            resp_result: Any = None
            if method == "workspace/configuration":
                items = msg.get("params", {}).get("items", [])
                resp_result = [{} for _ in items]
            try:
                self._send_raw({"jsonrpc": "2.0", "id": msg["id"], "result": resp_result})
            except OSError:
                pass
            return

        if method == "textDocument/publishDiagnostics":
            params = msg.get("params") or {}
            uri = str(params.get("uri") or "")
            diags = params.get("diagnostics")
            if not isinstance(diags, list):
                diags = []
            ver = params.get("version")
            with self._diag_cond:
                self._diag_seq[uri] += 1
                self._diag_events[uri].append(
                    {
                        "seq": self._diag_seq[uri],
                        "ts": time.perf_counter(),
                        "version": ver if isinstance(ver, int) and not isinstance(ver, bool) else None,
                        "diagnostics": diags,
                    }
                )
                if len(self._diag_events[uri]) > 64:
                    self._diag_events[uri].pop(0)
                self._diag_cond.notify_all()

    def notify(self, method: str, params: Any) -> bool:
        if not self.is_alive():
            return False
        try:
            self._send_raw({"jsonrpc": "2.0", "method": method, "params": params})
            return True
        except OSError:
            return False

    def send_async_request(self, method: str, params: Any) -> tuple[int, queue.Queue[dict[str, Any]], float]:
        with self._lock:
            req_id = self._next_id
            self._next_id += 1
            q: queue.Queue[dict[str, Any]] = queue.Queue(maxsize=1)
            self._pending[req_id] = q
        t0 = time.perf_counter()
        try:
            self._send_raw({"jsonrpc": "2.0", "id": req_id, "method": method, "params": params})
        except OSError as exc:
            with self._lock:
                self._pending.pop(req_id, None)
            q.put({"error": {"code": -32000, "message": str(exc)}})
        return req_id, q, t0

    def await_request(
        self,
        req_id: int,
        q: queue.Queue[dict[str, Any]],
        t0: float,
        timeout: float,
        *,
        cancel_on_timeout: bool = True,
    ) -> tuple[Any, float, bool, int | None, str | None]:
        """Return (result, latency_ms, timed_out, error_code, error_message)."""
        try:
            resp = q.get(timeout=timeout)
            latency_ms = (time.perf_counter() - t0) * 1000.0
            if "error" in resp and resp["error"] is not None:
                err = resp["error"]
                if isinstance(err, dict):
                    return None, latency_ms, False, err.get("code"), str(err.get("message", err))
                return None, latency_ms, False, -32000, str(err)
            return resp.get("result"), latency_ms, False, None, None
        except queue.Empty:
            latency_ms = (time.perf_counter() - t0) * 1000.0
            with self._lock:
                self._pending.pop(req_id, None)
            if cancel_on_timeout:
                self.cancel(req_id)
            return None, latency_ms, True, None, "timeout"

    def request(
        self, method: str, params: Any, timeout: float
    ) -> tuple[Any, float, bool, int | None, str | None]:
        req_id, q, t0 = self.send_async_request(method, params)
        return self.await_request(req_id, q, t0, timeout)

    def cancel(self, req_id: int) -> bool:
        return self.notify("$/cancelRequest", {"id": req_id})

    def initialize(self, timeout: float) -> tuple[float, str | None]:
        params = {
            "processId": os.getpid(),
            "rootPath": str(self.workspace),
            "rootUri": path_to_uri(self.workspace),
            "capabilities": {
                "textDocument": {
                    "synchronization": {"dynamicRegistration": False, "didSave": True},
                    "definition": {"dynamicRegistration": False, "linkSupport": True},
                    "typeDefinition": {"dynamicRegistration": False, "linkSupport": True},
                    "references": {"dynamicRegistration": False},
                    "hover": {"dynamicRegistration": False, "contentFormat": ["markdown", "plaintext"]},
                    "completion": {
                        "dynamicRegistration": False,
                        "completionItem": {"snippetSupport": False},
                    },
                    "documentHighlight": {"dynamicRegistration": False},
                    "documentSymbol": {
                        "dynamicRegistration": False,
                        "hierarchicalDocumentSymbolSupport": True,
                    },
                    "semanticTokens": {
                        "dynamicRegistration": False,
                        "requests": {"full": True},
                        "tokenTypes": [],
                        "tokenModifiers": [],
                        "formats": ["relative"],
                    },
                    "foldingRange": {"dynamicRegistration": False},
                    "selectionRange": {"dynamicRegistration": False},
                    "signatureHelp": {"dynamicRegistration": False},
                    "publishDiagnostics": {"relatedInformation": True, "versionSupport": True},
                },
                "workspace": {"workspaceFolders": True, "symbol": {"dynamicRegistration": False}},
            },
            "workspaceFolders": [{"uri": path_to_uri(self.workspace), "name": self.workspace.name}],
        }
        res, elapsed_ms, timed_out, _, err = self.request("initialize", params, timeout=timeout)
        if timed_out:
            return elapsed_ms, "initialize timed out"
        if err:
            return elapsed_ms, f"initialize error: {err}"
        if isinstance(res, dict) and isinstance(res.get("capabilities"), dict):
            self.server_capabilities = dict(res["capabilities"])
        self.notify("initialized", {})
        return elapsed_ms, None

    def diag_seq(self, uri: str) -> int:
        with self._diag_cond:
            return self._diag_seq.get(uri, 0)

    def diag_events(self, uri: str, *, after_seq: int = 0) -> list[dict[str, Any]]:
        with self._diag_cond:
            return [dict(ev) for ev in self._diag_events.get(uri, []) if ev["seq"] > after_seq]

    def did_open(self, file_path: Path, text: str | None = None) -> tuple[str, int]:
        uri = path_to_uri(file_path)
        body = text if text is not None else file_path.read_text(encoding="utf-8", errors="replace")
        ver = self._opened_versions.get(uri, 0) + 1
        self._opened_versions[uri] = ver
        self.notify(
            "textDocument/didOpen",
            {"textDocument": {"uri": uri, "languageId": "crystal", "version": ver, "text": body}},
        )
        return uri, ver

    def did_change(self, file_path: Path, new_text: str) -> tuple[str, int]:
        uri = path_to_uri(file_path)
        if uri not in self._opened_versions:
            return self.did_open(file_path, text=new_text)
        ver = self._opened_versions[uri] + 1
        self._opened_versions[uri] = ver
        self.notify(
            "textDocument/didChange",
            {"textDocument": {"uri": uri, "version": ver}, "contentChanges": [{"text": new_text}]},
        )
        return uri, ver

    def did_save(self, file_path: Path, text: str | None = None) -> str:
        uri = path_to_uri(file_path)
        params: dict[str, Any] = {"textDocument": {"uri": uri}}
        if text is not None:
            params["text"] = text
        self.notify("textDocument/didSave", params)
        return uri

    def did_close(self, file_path: Path) -> str:
        uri = path_to_uri(file_path)
        self._opened_versions.pop(uri, None)
        self.notify("textDocument/didClose", {"textDocument": {"uri": uri}})
        return uri

    def wait_diagnostics(
        self,
        uri: str,
        timeout: float,
        *,
        after_seq: int | None = None,
        settle_s: float = 0.25,
    ) -> tuple[list[dict[str, Any]], bool, list[dict[str, Any]]]:
        """Wait for publishDiagnostics after after_seq; return (latest_diags, received, events)."""
        deadline = time.perf_counter() + timeout

        def _after() -> list[dict[str, Any]]:
            evs = self._diag_events.get(uri, [])
            if after_seq is None:
                return list(evs)
            return [ev for ev in evs if ev["seq"] > after_seq]

        with self._diag_cond:
            matched = _after()
            while not matched:
                if self._eof or not self.is_alive():
                    return [], False, []
                rem = deadline - time.perf_counter()
                if rem <= 0:
                    return [], False, []
                self._diag_cond.wait(timeout=min(rem, 0.2))
                matched = _after()
            while settle_s > 0:
                last_seq = matched[-1]["seq"]
                rem = deadline - time.perf_counter()
                wait_t = min(settle_s, rem)
                if wait_t <= 0:
                    break
                self._diag_cond.wait(timeout=wait_t)
                matched = _after()
                if matched and matched[-1]["seq"] == last_seq:
                    break
            return list(matched[-1]["diagnostics"]), True, [dict(e) for e in matched]

    def shutdown(self) -> None:
        self._closed = True
        if self.is_alive():
            try:
                self.request("shutdown", None, timeout=2.0)
                self.notify("exit", None)
            except Exception:
                pass
            try:
                self.proc.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=2.0)
        for stream in (self.proc.stdin, self.proc.stdout, self.proc.stderr):
            if stream is not None:
                try:
                    stream.close()
                except OSError:
                    pass
