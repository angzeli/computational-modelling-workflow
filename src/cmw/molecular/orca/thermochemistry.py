"""Read-only ORCA thermochemistry blocks, reported exactly as ORCA printed them.

ORCA prints one ``THERMOCHEMISTRY AT <T>K`` block per frequency calculation.
Each value keeps its printed token next to its float, with ORCA's own unit. The
reader applies no default temperature, pressure, symmetry number or low-mode
treatment: ORCA's printed choices (for example ``Quasi RRHO`` and the cut-off
frequency) are reported as evidence, never assumed. Nothing here judges whether
the frequency calculation itself is valid; that stays with stage validation.
"""

from __future__ import annotations

from pathlib import Path
import re
from typing import Iterable

from cmw.molecular.parsing import NUMBER, printed_number


HEADER = re.compile(r"^THERMOCHEMISTRY AT\s+(" + NUMBER + r")\s*K\s*$")
# Field -> (line pattern, unit). A field ORCA prints twice in one block (total
# thermal energy and total enthalpy) must print the same token both times.
FIELDS = {
    "temperature": (r"^Temperature\s+\.\.\.\s+(" + NUMBER + r")\s+K\s*$", "K"),
    "pressure": (r"^Pressure\s+\.\.\.\s+(" + NUMBER + r")\s+atm\s*$", "atm"),
    "electronic_energy": (r"^Electronic energy\s+\.\.\.\s+(" + NUMBER + r")\s+Eh\b", "Eh"),
    "zero_point_energy": (r"^Zero point energy\s+\.\.\.\s+(" + NUMBER + r")\s+Eh\b", "Eh"),
    "total_thermal_energy": (r"^Total thermal energy\s+(?:\.\.\.\s+)?(" + NUMBER + r")\s+Eh\b", "Eh"),
    "total_thermal_correction": (r"^Total thermal correction\s+(" + NUMBER + r")\s+Eh\b", "Eh"),
    "thermal_enthalpy_correction": (r"^Thermal Enthalpy correction\s+\.\.\.\s+(" + NUMBER + r")\s+Eh\b", "Eh"),
    "total_enthalpy": (r"^Total [Ee]nthalpy\s+\.\.\.\s+(" + NUMBER + r")\s+Eh\b", "Eh"),
    "final_entropy_term": (r"^Final entropy term\s+\.\.\.\s+(" + NUMBER + r")\s+Eh\b", "Eh"),
    "total_entropy_correction": (r"^Total entropy correction\s+\.\.\.\s+(" + NUMBER + r")\s+Eh\b", "Eh"),
    "final_gibbs_free_energy": (r"^Final Gibbs free energy\s+\.\.\.\s+(" + NUMBER + r")\s+Eh\b", "Eh"),
    "gibbs_minus_electronic_energy": (r"^G-E\(el\)\s+\.\.\.\s+(" + NUMBER + r")\s+Eh\b", "Eh"),
}
_PATTERNS = {name: re.compile(pattern) for name, (pattern, _) in FIELDS.items()}
# Printed qualifiers of the thermochemistry model, kept as text.
SETTINGS = {
    "quasi_rrho": re.compile(r"^Quasi RRHO\s+\.\.\.\s+(\S+)\s*$"),
    "cutoff_frequency_cm1": re.compile(r"^Cut-Off Frequency\s+\.\.\.\s+(" + NUMBER + r")\s+cm\^-1\s*$"),
    "symmetry_number": re.compile(r"^Point Group:\s+\S+,\s+Symmetry Number:\s+(\d+)\s*$"),
}
REQUIRED = ("temperature", "pressure", "electronic_energy", "zero_point_energy",
            "total_enthalpy", "final_gibbs_free_energy")
# The block ends at its last field; a hard line bound keeps an unterminated
# block from absorbing unrelated later output.
LAST_FIELD = "gibbs_minus_electronic_energy"
MAX_BLOCK_LINES = 2000


def _new_block(match: re.Match[str], line_number: int) -> dict[str, object]:
    return {"line": line_number, "header_temperature": match.group(1), "values": {}, "settings": {},
            "conflicts": [], "missing": [], "complete": False}


def _finish(block: dict[str, object]) -> dict[str, object]:
    values = block["values"]
    block["missing"] = [name for name in REQUIRED if name not in values]
    temperature = values.get("temperature")
    if temperature is not None and float(block["header_temperature"]) != temperature["value"]:
        block["conflicts"].append("temperature")
    block["complete"] = not block["missing"] and not block["conflicts"]
    return block


def parse_thermochemistry(lines: Iterable[str]) -> list[dict[str, object]]:
    """Every thermochemistry block in ORCA output lines, in order.

    Each block carries ``values`` (printed token, float and unit per field),
    ``settings`` (printed qualifiers), ``missing`` required fields, fields
    printed twice with different tokens in ``conflicts``, and ``complete``.
    """

    blocks: list[dict[str, object]] = []
    block = None
    for line_number, raw in enumerate(lines, 1):
        line = raw.rstrip("\r\n")
        header = HEADER.match(line.strip())
        if header:
            if block is not None:
                blocks.append(_finish(block))
            block = _new_block(header, line_number)
            continue
        if block is None:
            continue
        if line_number - block["line"] > MAX_BLOCK_LINES:
            blocks.append(_finish(block))
            block = None
            continue
        for name, pattern in SETTINGS.items():
            match = pattern.match(line)
            if match:
                block["settings"][name] = match.group(1)
        for name, pattern in _PATTERNS.items():
            match = pattern.match(line)
            if not match:
                continue
            value = {**printed_number(match.group(1)), "unit": FIELDS[name][1]}
            previous = block["values"].get(name)
            if previous is not None and previous["printed"] != value["printed"]:
                if name not in block["conflicts"]:
                    block["conflicts"].append(name)
            block["values"].setdefault(name, value)
            if name == LAST_FIELD:
                blocks.append(_finish(block))
                block = None
            break
    if block is not None:
        blocks.append(_finish(block))
    return blocks


def read_thermochemistry(path: str | Path) -> list[dict[str, object]]:
    """Stream one ORCA output file; the file is never loaded whole."""

    with Path(path).open(encoding="utf-8", errors="replace") as handle:
        return parse_thermochemistry(handle)


__all__ = ["FIELDS", "REQUIRED", "parse_thermochemistry", "read_thermochemistry"]
