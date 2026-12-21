"""Delta-debugging (ddmin) edit-sequence minimizer for crash/stuck-diag repros."""

from __future__ import annotations

from typing import Callable


def ddmin_steps(steps: list[dict], fails: Callable[[list[dict]], bool]) -> list[dict]:
    """Shrink failing step list to a minimal 1-minimal failing subsequence."""
    if len(steps) <= 1:
        return list(steps)
    current = list(steps)
    n = 2
    while len(current) >= 2:
        chunk_size = max(1, len(current) // n)
        reduced = False
        for start in range(0, len(current), chunk_size):
            complement = current[:start] + current[start + chunk_size :]
            if not complement:
                continue
            if fails(complement):
                current = complement
                n = max(2, n - 1)
                reduced = True
                break
        if not reduced:
            if n >= len(current):
                break
            n = min(len(current), n * 2)
    return current
