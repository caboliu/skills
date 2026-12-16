"""Error types and unified stderr/stdout reporting."""

from __future__ import annotations

import sys


class TeamError(Exception):
    """Structured error with deterministic CLI exit code."""

    def __init__(self, message: str, code: int = 2) -> None:
        super().__init__(message)
        self.code = code


def say(message: str) -> None:
    """Emit status/diagnostic progress lines to stderr."""
    print(f"[team] {message}", file=sys.stderr, flush=True)
