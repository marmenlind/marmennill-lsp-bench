"""Unit tests for crystal_lex, protocol_validator, minimizer, and file sizes."""

from __future__ import annotations

import random
import tempfile
import unittest
from pathlib import Path

from lsp_audit.crystal_lex import sample_stratified_cursors, scan_crystal_file, zone_at
from lsp_audit.minimizer import ddmin_steps
from lsp_audit.protocol_client import char_col_to_utf16, path_to_uri, utf16_col_to_char, utf16_len
from lsp_audit.protocol_validator import (
    LineCache,
    validate_diagnostics_list,
    validate_document_symbols,
    validate_folding_ranges,
    validate_locations_response,
    validate_selection_ranges,
    validate_semantic_tokens,
)
from lsp_audit.types import ALL_CHECK_IDS, StatsTracker


class TestLexAndProtocol(unittest.TestCase):
    def test_file_size_architecture_guard(self) -> None:
        pkg_root = Path(__file__).resolve().parents[1]
        py_files = list(pkg_root.rglob("*.py"))
        self.assertGreaterEqual(len(py_files), 10)
        for p in py_files:
            line_count = len(p.read_text(encoding="utf-8").splitlines())
            self.assertLess(line_count, 450, f"{p.relative_to(pkg_root)} exceeds 450 lines ({line_count})")

    def test_utf16_surrogate_pair_offsets(self) -> None:
        line = 'x = "🚀a" # hi'
        # 🚀 takes 2 UTF-16 code units
        self.assertEqual(utf16_len("🚀"), 2)
        self.assertEqual(char_col_to_utf16(line, 6), 7)  # index 6 is 'a' after "🚀
        self.assertEqual(utf16_col_to_char(line, 7), 6)

    def test_crystal_lex_zones_and_require_exception(self) -> None:
        src = "\n".join([
            'require "./helper" # trailing comment',
            'msg = "plain # not comment and #{foo + 1}"',
            "re = /abc\\/def/i # after regex",
            "x = 10 / 2 # division not regex",
            "nt = {foo: foo}",
            "{% if flag?(:x) %}",
            "<<-TXT",
            "  # inside heredoc, not comment",
            "TXT",
            'emoji = "🚀" + bar',
        ])
        scan = scan_crystal_file(src)

        # require argument is string_plain with is_require_arg=True; comment after it is comment
        self.assertEqual(zone_at(scan, 0, 10), ("string_plain", True))
        self.assertEqual(zone_at(scan, 0, 22), ("comment", False))

        # string literal with # vs #{foo} interpolation
        self.assertEqual(zone_at(scan, 1, 8), ("string_plain", False))
        self.assertEqual(zone_at(scan, 1, 14), ("string_plain", False))
        interp_col = scan.lines[1].index("foo")
        self.assertEqual(zone_at(scan, 1, interp_col), ("string_interp", False))

        # regex vs division + trailing comments
        self.assertEqual(zone_at(scan, 2, 7), ("regex", False))
        self.assertEqual(zone_at(scan, 2, 19), ("comment", False))
        self.assertEqual(zone_at(scan, 3, 13), ("comment", False))

        # NamedTuple {foo: foo}: first foo is key, second is value
        nt_spans = scan.spans_on_line(4)
        foos = [s for s in nt_spans if s.text == "foo"]
        self.assertEqual(len(foos), 2)
        self.assertTrue(foos[0].is_named_tuple_key)
        self.assertFalse(foos[1].is_named_tuple_key)

        # Heredoc body stays heredoc, macro stays macro_block
        self.assertEqual(zone_at(scan, 5, 3), ("macro_block", False))
        self.assertEqual(zone_at(scan, 7, 4), ("heredoc", False))

        # Emoji UTF-16 span on line 9
        bar_sp = next(s for s in scan.spans_on_line(9) if s.text == "bar")
        self.assertEqual(bar_sp.start_utf16, char_col_to_utf16(scan.lines[9], scan.lines[9].index("bar")))

        # Backtest calibration: abstract class marks identifier as is_def_name
        abs_scan = scan_crystal_file("abstract class AbstractStore\nend\n")
        abs_tok = next(s for s in abs_scan.spans if s.text == "AbstractStore")
        self.assertTrue(abs_tok.is_def_name)

        samples = sample_stratified_cursors(scan, random.Random(1), 12)
        cats = {s.category for s in samples}
        self.assertTrue({"code_ident", "comment", "string_plain", "string_interp", "macro_block", "edge_boundary"}.issubset(cats))

    def test_protocol_validators(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            fp = Path(td) / "a.cr"
            fp.write_text("class A\nend\n", encoding="utf-8")
            uri = path_to_uri(fp)
            cache = LineCache()
            cache.put_text(uri, fp.read_text(encoding="utf-8"))
            stats = StatsTracker(ALL_CHECK_IDS)

            bad_uri = validate_locations_response(
                [{"uri": "file:///definitely_missing_xyz/nope.cr", "range": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 1}}}],
                cache, "r", "a.cr", 0, 0, "definition", stats,
            )
            self.assertEqual(bad_uri[0].check_id, "PROTO-INVALID-URI")

            oob = validate_locations_response(
                [{"uri": uri, "range": {"start": {"line": 5, "character": 0}, "end": {"line": 5, "character": 1}}}],
                cache, "r", "a.cr", 0, 0, "definition", stats,
            )
            self.assertEqual(oob[0].check_id, "PROTO-OOB-RANGE")

            sem_bad = validate_semantic_tokens({"data": [0, 0, 99, 0, 0]}, uri, cache, {}, "r", "a.cr", stats)
            self.assertEqual(sem_bad[0].check_id, "PROTO-SEMANTIC-TOKENS")

            ds_bad = validate_document_symbols(
                [{"name": "A", "kind": 5, "range": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 1}},
                  "selectionRange": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 3}}}],
                uri, cache, "r", "a.cr", stats,
            )
            self.assertEqual(ds_bad[0].check_id, "PROTO-DOC-SYMBOL")

            fr_bad = validate_folding_ranges([{"startLine": 0, "endLine": 9}], uri, cache, "r", "a.cr", stats)
            self.assertEqual(fr_bad[0].check_id, "PROTO-FOLDING-RANGE")

            sr_bad = validate_selection_ranges(
                [{"range": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 3}},
                  "parent": {"range": {"start": {"line": 0, "character": 1}, "end": {"line": 0, "character": 3}}}}],
                uri, cache, "r", "a.cr", 0, 0, stats,
            )
            self.assertEqual(sr_bad[0].check_id, "PROTO-SELECTION-RANGE")

            sr_eof = validate_selection_ranges(
                [{"range": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 5}},
                  "parent": {"range": {"start": {"line": 0, "character": 0}, "end": {"line": 2, "character": 0}}}}],
                uri, cache, "r", "a.cr", 0, 0, stats,
            )
            self.assertEqual(sr_eof, [])

            sr_eof_oob_col = validate_selection_ranges(
                [{"range": {"start": {"line": 0, "character": 0}, "end": {"line": 2, "character": 1}}}],
                uri, cache, "r", "a.cr", 0, 0, stats,
            )
            self.assertEqual(sr_eof_oob_col[0].check_id, "PROTO-SELECTION-RANGE")

            no_nl_uri = path_to_uri(Path(td) / "no_nl.cr")
            cache.put_text(no_nl_uri, "class A\nend")
            sr_no_nl_eof = validate_selection_ranges(
                [{"range": {"start": {"line": 0, "character": 0}, "end": {"line": 2, "character": 0}}}],
                no_nl_uri, cache, "r", "no_nl.cr", 0, 0, stats,
            )
            self.assertEqual(sr_no_nl_eof[0].check_id, "PROTO-SELECTION-RANGE")

            dg_bad = validate_diagnostics_list(
                [{"range": {"start": {"line": 10, "character": 0}, "end": {"line": 10, "character": 1}}, "message": "bad"}],
                uri, cache, "r", "a.cr", stats,
            )
            self.assertEqual(dg_bad[0].check_id, "PROTO-DIAG-RANGE")

            # Backtest calibration: EOF (line=len(lines), char=0) is valid when trailing newline exists
            dg_eof = validate_diagnostics_list(
                [{"range": {"start": {"line": 2, "character": 0}, "end": {"line": 2, "character": 0}}, "message": "eof"}],
                uri, cache, "r", "a.cr", stats,
            )
            self.assertEqual(dg_eof, [])

            # Genuine macro-offset OOB range on short line still fails
            dg_oob_col = validate_diagnostics_list(
                [{"range": {"start": {"line": 0, "character": 10}, "end": {"line": 0, "character": 20}}, "message": "macro_oob"}],
                uri, cache, "r", "a.cr", stats,
            )
            self.assertEqual(dg_oob_col[0].check_id, "PROTO-DIAG-RANGE")

    def test_ddmin_minimizer(self) -> None:
        steps = [{"op": f"step_{i}"} for i in range(10)]
        reduced = ddmin_steps(steps, lambda cand: any(s["op"] == "step_6" for s in cand))
        self.assertEqual(reduced, [{"op": "step_6"}])

    def test_string_type_definition_is_not_a_leak(self) -> None:
        from lsp_audit.cursor_fuzz import _check_negative_zone

        loc = [{"uri": "file:///usr/share/crystal/src/string.cr",
                "range": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 6}}}]
        stats = StatsTracker(ALL_CHECK_IDS)
        findings = []
        _check_negative_zone("string_plain", False, "textDocument/typeDefinition", loc, "r", "a.cr", 0, 0, stats, findings)
        self.assertEqual(findings, [])
        _check_negative_zone("string_plain", False, "textDocument/definition", loc, "r", "a.cr", 0, 0, stats, findings)
        self.assertEqual([f.check_id for f in findings], ["FUZZ-STRING-LEAK"])
        _check_negative_zone("comment", False, "textDocument/typeDefinition", loc, "r", "a.cr", 0, 0, stats, findings)
        self.assertEqual([f.check_id for f in findings], ["FUZZ-STRING-LEAK", "FUZZ-COMMENT-LEAK"])


if __name__ == "__main__":
    unittest.main()
