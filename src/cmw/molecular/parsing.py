"""Number grammar and exactly-one-value extraction shared by molecular parsers.

ORCA and Multiwfn print Fortran reals, which may use ``D`` as the exponent
marker. VASP readers have different NaN and ``***`` semantics and keep their
own grammar.
"""

from __future__ import annotations

import math
import re
from typing import Literal


NUMBER = r"[-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:[EeDd][-+]?\d+)?"


def parse_number(text: str) -> float:
    """Return ``float(text)`` after mapping a Fortran ``D`` exponent to ``E``."""

    return float(text.replace("D", "E").replace("d", "e"))


def printed_number(text: str) -> dict[str, object]:
    """Keep a printed token next to its value, so reports can show it unchanged.

    Raises ``ValueError`` unless the token is a complete, finite number.
    """

    if not re.fullmatch(NUMBER, text):
        raise ValueError(f"not a printed number: {text!r}")
    value = parse_number(text)
    if not math.isfinite(value):
        raise ValueError(f"not a finite number: {text!r}")
    return {"printed": text, "value": value}


class NumberFieldError(ValueError):
    """A required numeric field is missing, repeated, malformed or not finite.

    ``reason`` is ``missing``, ``ambiguous``, ``invalid row``, ``not numeric``
    or ``not finite`` and ``count`` is the number of matches, so callers can
    raise their own error type and message.
    """

    def __init__(self, name: str, reason: str, *, count: int) -> None:
        detail = "parser returned an invalid row" if reason == "invalid row" else f"is {reason}"
        super().__init__(f"{name} {detail}")
        self.name = name
        self.reason = reason
        self.count = count


def single_number(
    pattern: str | re.Pattern[str],
    text: str,
    *,
    name: str,
    repeats: Literal["forbid", "identical"] = "forbid",
    flags: int = re.M,
) -> float:
    """Return the one finite number that ``pattern`` captures in ``text``.

    ``repeats="identical"`` accepts several matches that parse to one value.
    ``flags`` compiles a string pattern; a compiled pattern is used as given.
    """

    if repeats not in ("forbid", "identical"):
        raise ValueError(f"unsupported repeat policy {repeats!r}")
    compiled = pattern if isinstance(pattern, re.Pattern) else re.compile(pattern, flags)
    matches = compiled.findall(text)
    if not matches:
        raise NumberFieldError(name, "missing", count=0)
    if repeats == "forbid" and len(matches) != 1:
        raise NumberFieldError(name, "ambiguous", count=len(matches))
    values: list[float] = []
    for match in matches:
        if isinstance(match, tuple):
            if len(match) != 1:
                raise NumberFieldError(name, "invalid row", count=len(matches))
            match = match[0]
        try:
            value = parse_number(str(match))
        except ValueError as exc:
            raise NumberFieldError(name, "not numeric", count=len(matches)) from exc
        if not math.isfinite(value):
            raise NumberFieldError(name, "not finite", count=len(matches))
        values.append(value)
    if len(set(values)) != 1:
        raise NumberFieldError(name, "ambiguous", count=len(matches))
    return values[0]


__all__ = ["NUMBER", "NumberFieldError", "parse_number", "printed_number", "single_number"]
