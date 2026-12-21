"""CLI entrypoint for `python3 -m lsp_audit`."""

from __future__ import annotations

from lsp_audit.runner import main

if __name__ == "__main__":
    raise SystemExit(main())
