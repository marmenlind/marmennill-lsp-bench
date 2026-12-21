"""Shared dataclasses, check taxonomy, and non-vacuity statistics tracker."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any


ALL_CHECK_IDS: tuple[str, ...] = (
    # Protocol & structure validators
    "PROTO-INVALID-URI",
    "PROTO-OOB-RANGE",
    "PROTO-SEMANTIC-TOKENS",
    "PROTO-DOC-SYMBOL",
    "PROTO-FOLDING-RANGE",
    "PROTO-SELECTION-RANGE",
    "PROTO-DIAG-RANGE",
    "PROTO-PROTOCOL-ERROR",
    # Cursor fuzzer & negative-zone leak checks
    "FUZZ-CRASH",
    "FUZZ-TIMEOUT",
    "FUZZ-COMMENT-LEAK",
    "FUZZ-STRING-LEAK",
    # Metamorphic self-consistency invariants
    "META-DEF-REF-ROUNDTRIP",
    "META-REF-SUBSET",
    "META-HIGHLIGHT-CONSISTENCY",
    "META-TOKEN-SPAN",
    "META-LINE-SHIFT",
    "META-UNDO-RESTORE",
    # Edit-stream & cancellation resilience
    "EDIT-CRASH",
    "EDIT-TIMEOUT",
    "EDIT-CANCEL-ERROR",
    "EDIT-STUCK-DIAG",
    "EDIT-STALE-DIAG-VERSION",
)


@dataclass
class AuditConfig:
    seed: int = 42
    max_files: int = 8
    cursors_per_file: int = 12
    request_timeout_s: float = 5.0
    init_timeout_s: float = 60.0
    diag_settle_s: float = 0.25
    diag_wait_timeout_s: float = 3.0
    edit_steps: int = 8
    enable_minimizer: bool = True
    drop_privs: bool = False
    lsp_cache_dir: str = "/tmp/audit-lsp-cache"


@dataclass
class TokenSpan:
    line_0b: int
    start_utf16: int
    end_utf16: int
    start_char: int
    end_char: int
    text: str
    zone: str
    kind: str = ""
    is_keyword: bool = False
    is_def_name: bool = False
    is_named_tuple_key: bool = False
    is_qualified_segment: bool = False
    is_macro_decl_line: bool = False
    is_require_arg: bool = False


@dataclass
class CursorSample:
    line_0b: int
    col_utf16: int
    category: str
    token: TokenSpan | None = None
    note: str = ""


@dataclass
class CrystalFileScan:
    lines: list[str]
    spans: list[TokenSpan]
    line_zones: list[list[tuple[int, int, str, bool]]]  # (start_u16, end_u16, zone, is_require_arg)

    def spans_on_line(self, line_0b: int, *, zone: str | None = None) -> list[TokenSpan]:
        out = [s for s in self.spans if s.line_0b == line_0b]
        if zone is not None:
            out = [s for s in out if s.zone == zone]
        return out


@dataclass
class Finding:
    check_id: str
    severity: str
    repo: str
    file: str
    line_0b: int
    col_utf16: int
    summary: str
    detail: str
    repro: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class CheckStats:
    executed: int = 0
    passed: int = 0
    failed: int = 0
    skipped_precondition: int = 0

    def to_dict(self) -> dict[str, int]:
        return asdict(self)


class StatsTracker:
    """Tracks per-check execution counts so vacuous checks cannot hide."""

    def __init__(self, check_ids: tuple[str, ...] = ALL_CHECK_IDS) -> None:
        self._stats: dict[str, CheckStats] = {cid: CheckStats() for cid in check_ids}

    def record_pass(self, check_id: str, count: int = 1) -> None:
        st = self._stats.setdefault(check_id, CheckStats())
        st.executed += count
        st.passed += count

    def record_fail(self, check_id: str, count: int = 1) -> None:
        st = self._stats.setdefault(check_id, CheckStats())
        st.executed += count
        st.failed += count

    def record_skip(self, check_id: str, count: int = 1) -> None:
        st = self._stats.setdefault(check_id, CheckStats())
        st.skipped_precondition += count

    def merge(self, other: "StatsTracker") -> None:
        for cid, st in other._stats.items():
            cur = self._stats.setdefault(cid, CheckStats())
            cur.executed += st.executed
            cur.passed += st.passed
            cur.failed += st.failed
            cur.skipped_precondition += st.skipped_precondition

    def as_dict(self) -> dict[str, CheckStats]:
        return dict(self._stats)

    def vacuous_checks(self) -> list[str]:
        return [cid for cid in ALL_CHECK_IDS if self._stats.get(cid, CheckStats()).executed == 0]


@dataclass
class RepoAuditResult:
    repo: str
    workspace: str
    server_cmd: str
    seed: int
    duration_s: float
    capabilities: dict[str, Any]
    stats: dict[str, CheckStats]
    findings: list[Finding]
    vacuous_checks: list[str]
    server_stderr_tail: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "repo": self.repo,
            "workspace": self.workspace,
            "server_cmd": self.server_cmd,
            "seed": self.seed,
            "duration_s": round(self.duration_s, 3),
            "capabilities": self.capabilities,
            "stats": {k: v.to_dict() for k, v in self.stats.items()},
            "findings": [f.to_dict() for f in self.findings],
            "vacuous_checks": list(self.vacuous_checks),
            "server_stderr_tail": list(self.server_stderr_tail),
        }
