"""Non-vacuity and 16-fault injection verification against mock_lsp.py."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

from lsp_audit.runner import audit_workspace
from lsp_audit.types import AuditConfig

FIXTURE_SRC = """\
# Top file comment for cursor audit
require "./helper"

# Sample Widget class
class Widget
  def compute(val : Int32) : Int32
    label = "hello # not comment #{val}"
    {% if flag?(:audit) %}
      val + 1
    {% end %}
    val + 2
  end

  def run
    # call compute multiple times for references
    a = compute(10)
    emoji = "🚀"
    b = compute(20)
    a + b
  end
end
"""

MOCK_SERVER = Path(__file__).resolve().parent / "mock_lsp.py"


class TestFaultInjection(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.ws = Path(self._tmp.name)
        src = self.ws / "src"
        src.mkdir(parents=True, exist_ok=True)
        (src / "widget.cr").write_text(FIXTURE_SRC, encoding="utf-8")
        (src / "helper.cr").write_text("class Helper\nend\n", encoding="utf-8")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _run_fault(self, fault: str, **cfg_overrides) -> tuple:
        cmd = [sys.executable, str(MOCK_SERVER), "--fault", fault]
        cfg = AuditConfig(
            seed=42,
            max_files=2,
            cursors_per_file=14,
            request_timeout_s=float(cfg_overrides.get("request_timeout_s", 2.0)),
            init_timeout_s=5.0,
            diag_settle_s=0.01,
            diag_wait_timeout_s=0.25,
            edit_steps=5,
            enable_minimizer=bool(cfg_overrides.get("enable_minimizer", False)),
        )
        return audit_workspace("fixture", self.ws, cmd, cfg)

    def test_clean_server_has_zero_findings_and_zero_vacuous_checks(self) -> None:
        res = self._run_fault("none")
        self.assertEqual(res.findings, [], f"False positives on clean mock LSP: {res.findings}")
        self.assertEqual(res.vacuous_checks, [], f"Vacuous checks never executed: {res.vacuous_checks}")

    def test_fault_injection_matrix(self) -> None:
        cases = [
            ("bad_uri", "PROTO-INVALID-URI"),
            ("oob_range", "PROTO-OOB-RANGE"),
            ("bad_semantic_tokens", "PROTO-SEMANTIC-TOKENS"),
            ("bad_doc_symbol", "PROTO-DOC-SYMBOL"),
            ("bad_folding_range", "PROTO-FOLDING-RANGE"),
            ("bad_diag_range", "PROTO-DIAG-RANGE"),
            ("comment_leak", "FUZZ-COMMENT-LEAK"),
            ("string_leak", "FUZZ-STRING-LEAK"),
            ("missing_ref_roundtrip", "META-DEF-REF-ROUNDTRIP"),
            ("ref_subset_violation", "META-REF-SUBSET"),
            ("highlight_bleed", "META-HIGHLIGHT-CONSISTENCY"),
            ("token_span_drift", "META-TOKEN-SPAN"),
            ("shift_stale", "META-LINE-SHIFT"),
            ("undo_stuck_diag", "EDIT-STUCK-DIAG"),
            ("stale_diag_version", "EDIT-STALE-DIAG-VERSION"),
            ("cancel_error", "EDIT-CANCEL-ERROR"),
        ]
        for fault, expected_id in cases:
            with self.subTest(fault=fault):
                res = self._run_fault(fault)
                ids = {f.check_id for f in res.findings}
                self.assertIn(expected_id, ids, f"Fault '{fault}' failed to trigger '{expected_id}'; got {ids}")

    def test_timeout_and_crash_minimization(self) -> None:
        res_to = self._run_fault("hang_on_hover", request_timeout_s=0.25)
        self.assertIn("FUZZ-TIMEOUT", {f.check_id for f in res_to.findings})

        res_crash = self._run_fault("crash_on_edit", enable_minimizer=True)
        crash_findings = [f for f in res_crash.findings if f.check_id == "EDIT-CRASH"]
        self.assertTrue(crash_findings, f"crash_on_edit did not trigger EDIT-CRASH; got {[f.check_id for f in res_crash.findings]}")
        repro = crash_findings[0].repro
        self.assertEqual(repro.get("minimized_steps"), [{"op": "broken_def"}])

    def test_edit_stuck_diag_clears_before_silent_revert(self) -> None:
        import threading
        from lsp_audit.crystal_lex import scan_crystal_file
        from lsp_audit.edit_fuzz import run_edit_fuzz
        from lsp_audit.protocol_client import path_to_uri
        from lsp_audit.protocol_validator import LineCache
        from lsp_audit.types import StatsTracker

        class _FakeEditClient:
            def __init__(self, clear_before_revert: bool) -> None:
                self.clear_before_revert = clear_before_revert
                self.server_capabilities = {"hoverProvider": True, "completionProvider": {"triggerCharacters": ["."]}}
                self._diag_cond = threading.Condition()
                self._diag_events: dict[str, list[dict]] = {}
                self._diag_seq: dict[str, int] = {}
                self._seq = 0
                self._step = 0
                self._uri = ""
                self._orig = ""

            def is_alive(self) -> bool:
                return True

            def diag_seq(self, uri: str) -> int:
                return self._seq

            def did_open(self, fp: Path, text: str | None = None):
                self._uri = path_to_uri(fp)
                self._orig = text or ""
                return self._uri, 1

            def did_change(self, fp: Path, text: str):
                uri = path_to_uri(fp)
                if text == self._orig:
                    # Revert silently (no publishDiagnostics)
                    return uri, 99
                self._step += 1
                self._seq += 1
                if self._step == 1:
                    diags = [{"range": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 1}}, "severity": 1, "message": "err"}]
                elif self.clear_before_revert and self._step == 2:
                    diags = []
                else:
                    return uri, self._step + 1
                self._diag_seq[uri] = self._seq
                self._diag_events.setdefault(uri, []).append({"seq": self._seq, "version": self._step + 1, "diagnostics": diags})
                return uri, self._step + 1

            def did_close(self, fp: Path) -> str:
                return path_to_uri(fp)

            def wait_diagnostics(self, uri: str, timeout: float, *, after_seq=None, settle_s=0.0):
                evs = [e for e in self._diag_events.get(uri, []) if after_seq is None or e["seq"] > after_seq]
                if not evs:
                    return [], False, []
                return list(evs[-1]["diagnostics"]), True, list(evs)

            def request(self, method: str, params: dict, timeout: float = 2.0):
                return None, 1.0, False, None, None

            def send_async_request(self, method: str, params: dict):
                return 1, None, 0.0

            def cancel(self, req_id: int) -> None:
                pass

            def await_request(self, req_id: int, q, t0: float, timeout: float, cancel_on_timeout: bool = True):
                return None, 1.0, False, None, None

        wfp = self.ws / "src" / "widget.cr"
        scans = {wfp: scan_crystal_file(wfp.read_text(encoding="utf-8"))}
        cfg = AuditConfig(seed=42, max_files=1, edit_steps=3, diag_wait_timeout_s=0.01, diag_settle_s=0.0, enable_minimizer=False)

        stats_ok = StatsTracker()
        findings_ok, _ = run_edit_fuzz(_FakeEditClient(clear_before_revert=True), [sys.executable], self.ws, [wfp], scans, "fixture", cfg, LineCache(), stats_ok)
        self.assertFalse(any(f.check_id == "EDIT-STUCK-DIAG" for f in findings_ok), findings_ok)

        # Atomic lock check: even if clear arrives after a non-atomic diag_seq would be stale,
        # reading state & rev_seq together under _diag_cond keeps clear_before_revert passing
        stale_client = _FakeEditClient(clear_before_revert=True)
        stale_client.diag_seq = lambda _u: 0  # would miss clear if called outside lock
        findings_atomic, _ = run_edit_fuzz(stale_client, [sys.executable], self.ws, [wfp], scans, "fixture", cfg, LineCache(), StatsTracker())
        self.assertFalse(any(f.check_id == "EDIT-STUCK-DIAG" for f in findings_atomic), findings_atomic)

        stats_bad = StatsTracker()
        findings_bad, _ = run_edit_fuzz(_FakeEditClient(clear_before_revert=False), [sys.executable], self.ws, [wfp], scans, "fixture", cfg, LineCache(), stats_bad)
        self.assertTrue(any(f.check_id == "EDIT-STUCK-DIAG" for f in findings_bad), findings_bad)


if __name__ == "__main__":
    unittest.main()
