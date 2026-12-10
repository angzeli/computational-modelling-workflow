"""Environment fallbacks for options that name the same location on every call.

The option always wins. Without it, a nonempty environment variable supplies
the value, converted to ``Path`` as argparse would convert the option. Options
that must differ per call (for example a new record directory) get no fallback.
"""
from __future__ import annotations

import os
from pathlib import Path


def option_or_environment(value, variable: str, option: str, *, required: bool = True) -> Path | None:
    """The option, else ``$variable``; when required and neither is given, an error naming both."""
    if value is not None:
        return value
    selected = os.environ.get(variable)
    if selected:
        return Path(selected)
    if required:
        raise ValueError(f"Supply {option} or set {variable}")
    return None
