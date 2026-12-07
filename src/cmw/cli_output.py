"""Shared JSON output for the machine-readable CMW command bridges."""

from __future__ import annotations

import json


def print_json(value: object) -> None:
    """Print one indented, key-sorted JSON document; unknown types use ``str``."""

    print(json.dumps(value, indent=2, sort_keys=True, default=str))


def fail(code: str, reason: str, *, exit_code: int, **legacy: object) -> int:
    """Print the canonical failure document and return ``exit_code``.

    ``legacy`` keeps keys that existing callers already read, such as ``error``;
    the canonical keys always win.
    """

    print_json(
        {
            **legacy,
            "status": "FAILED",
            "code": code,
            "reason": reason,
            "exit_code": int(exit_code),
        }
    )
    return int(exit_code)


__all__ = ["fail", "print_json"]
