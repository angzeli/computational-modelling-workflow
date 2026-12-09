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


STRUCTURE_EXTRA_HINT = (
    "This command needs the optional structure extra (ASE and Gemmi); "
    "install it with: pip install 'computational-modelling-workflow[structure]'"
)
_STRUCTURE_PACKAGES = frozenset({"ase", "gemmi"})


def missing_structure_dependency(exc: BaseException) -> str | None:
    """The install hint when ``exc`` is a missing ASE/Gemmi import, else None."""

    name = getattr(exc, "name", None) if isinstance(exc, ModuleNotFoundError) else None
    if isinstance(name, str) and name.split(".", 1)[0] in _STRUCTURE_PACKAGES:
        return STRUCTURE_EXTRA_HINT
    return None


__all__ = ["STRUCTURE_EXTRA_HINT", "fail", "missing_structure_dependency", "print_json"]
