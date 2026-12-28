"""Streaming native VASP evidence; no acceptance thresholds or execution actions.

Dialect: VASP 6.4.3 and 6.6.1 ordinary SCF Iteration i(j), DAV/RMM OSZICAR tables,
POSITION/TOTAL-FORCE and FREE ENERGIE blocks. Unknown modes stay diagnostic.
"""
from __future__ import annotations

from decimal import Decimal, InvalidOperation
import math
from pathlib import Path
import re

import numpy as np

from cmw.core.provenance import stable_hash
from .inputs import parse_incar, parse_poscar
from .result_sources import SnapshotReader, SourceSnapshotError

PARSER_VERSION = "1"
# Versions whose printed tables these readers were checked against. The analysis tools stay narrower.
SUPPORTED_VERSIONS = ("6.4.3", "6.6.1")
NUMBER = r"[+-]?(?:(?:\d+\.?\d*|\.\d+)(?:[EeDd][+-]?\d+)?|NaN|Inf(?:inity)?|\*+)"
NUM = re.compile(NUMBER, re.I)
ITERATION = re.compile(r"\bIteration\s+(\d+)\(\s*(\d+)\)")
BANNER = re.compile(r"^\s*vasp\.(\d+\.\d+\.\d+)\b", re.I)
SETTINGS = set("EDIFF NELM NELMIN NELMDL EDIFFG IBRION ISIF NSW ISPIN IALGO ICHARG ISTART ENCUT ISMEAR SIGMA NELECT NCORE KPAR NPAR GGA METAGGA LHFCALC LSORBIT LNONCOLLINEAR ML_LMLFF ML_MODE IMAGES ICHAIN I_CONSTRAINED_M EFIELD EFIELD_PEAD LPEAD LEPSILON LCALCEPS LOPTICS LCHIMAG LORBMOM LATTICE_CONSTRAINTS EFIRST EFOR LRPA LMP2 LMP2LT LSHIFT LVEL LTIME_EVOLUTION IVDW LDAU LDIPOL IDIPOL ALGO".split())
SET_RE = re.compile(r"\b(" + "|".join(sorted(SETTINGS, key=len, reverse=True)) + r")\s*=\s*([^\s;]+)")
# OUTCAR parameter records have a native line-leading assignment; prose and
# bordered advice do not. Types are tag-specific, including unsupported modes.
INTEGER_SETTINGS = set("NELM NELMIN NELMDL IBRION ISIF NSW ISPIN IALGO ICHARG ISTART ISMEAR NCORE KPAR NPAR IMAGES ICHAIN I_CONSTRAINED_M IVDW IDIPOL".split())
REAL_SETTINGS = set("EDIFF EDIFFG ENCUT SIGMA NELECT EFIELD EFIELD_PEAD EFOR".split())
TEXT_SETTINGS = {"GGA", "METAGGA", "ML_MODE", "ALGO"}
DISTR_NCORE = re.compile(r"^\s*distr:\s+one band on NCORE\s*=\s*(\d+)\s+cores,\s*\d+\s+groups\s*$")
# Native fatal allowlist; generic ERROR, a nonzero exit or a missing footer is not one.
FATAL_MARKERS = re.compile(r"VERY BAD NEWS|internal error|ERROR FEXCP|ZHEGV failed|ERROR EDD|killed by signal", re.I)


def outcar_setting_records(text, *, echoed=False, parameters=False):
    """Yield typed native assignments; None marks a malformed recognized value.

    Callers supply complete lines, their own evidence and native section state.
    Effective assignments require the Startparameter section; the exact native
    distribution record is independently eligible. Advice is not a section.
    """
    if not echoed:
        distribution = DISTR_NCORE.fullmatch(text)
        if distribution:
            yield "NCORE", int(distribution[1])
            return
        if not parameters:
            return
    remaining = re.split(r"[!#]", text, maxsplit=1)[0] if echoed else text
    remaining = remaining.lstrip()
    while match := SET_RE.match(remaining):
        key, token = match[1], match[2]
        tail = remaining[match.end():].lstrip(" \t;")
        # These parallelization controls have assignment-only records. An
        # illustrative recommendation such as NCORE=2 up to ... is not one.
        if not echoed and key in {"NCORE", "NPAR", "KPAR"} and tail.strip() and not SET_RE.match(tail):
            return
        value = token.upper() if key in TEXT_SETTINGS else _scalar(token)
        if key in INTEGER_SETTINGS:
            valid = type(value) is int
        elif key in REAL_SETTINGS:
            valid = type(value) in (int, float)
        elif key == "LATTICE_CONSTRAINTS":
            # Presence remains unsupported even when the first component is 0.
            valid = type(value) in (int, bool)
        elif key in TEXT_SETTINGS:
            valid = isinstance(value, str) and bool(re.fullmatch(r"[A-Z0-9][A-Z0-9_-]*|--", value))
        else:
            valid = type(value) is bool
        yield key, value if valid else None
        remaining = tail


POSITION_TOLERANCE = 2e-5  # Angstrom; OUTCAR position components printed to 5 decimals.
CELL_TOLERANCE = 2e-6      # Angstrom; observed lattice components printed to 7 decimals.


def reference(line, role="OUTCAR"):
    return {"role": role, "line_start": line.line_number, "line_end": line.line_number,
            "byte_start": line.byte_start, "byte_end": line.byte_end}


def number(token):
    """Keep printed resolution: half a last-place unit, not extra scientific tolerance."""
    try:
        value = Decimal(token.replace("D", "E").replace("d", "e"))
        if not value.is_finite() or not math.isfinite(float(value)):
            raise InvalidOperation
        resolution = Decimal(1).scaleb(value.as_tuple().exponent)
        if not math.isfinite(float(resolution)) or float(resolution) == 0:
            raise InvalidOperation
        return {"value": float(value), "printed": token,
                "half_last_place": float(abs(resolution) / 2)}
    except (InvalidOperation, ValueError, OverflowError):
        return {"value": None, "printed": token, "half_last_place": None,
                "finding": "nonfinite_or_overflow"}


def below_printed(value, threshold):
    if value is None or value.get("value") is None or threshold is None:
        return "UNKNOWN"
    if threshold <= 0:
        return "NOT_APPLICABLE"
    magnitude, error = abs(value["value"]), value["half_last_place"]
    if magnitude + error < threshold:
        return "PASS"
    if max(0, magnitude - error) >= threshold:
        return "FAIL"
    return "UNKNOWN"


def _scalar(token):
    token = token.strip().upper()
    if token in {"T", ".TRUE.", "TRUE"}:
        return True
    if token in {"F", ".FALSE.", "FALSE"}:
        return False
    if re.fullmatch(r"[+-]?\d+", token):
        return int(token)
    parsed = number(token)
    return parsed["value"] if parsed["value"] is not None else token


def _segment(index, line, version=None):
    return {"index": index, "version": version, "range": reference(line),
            "settings": {}, "echoed_incar": {}, "evaluations": [], "cell": None, "cell_history": [],
            "initial_positions": None, "species": [], "counts": [], "nions": None,
            "termination": {"normal_footer": False, "footer_reference": None,
                            "timing": {}, "fatal": [], "requested_stop": []},
            "ionic_stop": None, "conflicts": [], "unsupported": [],
            "endpoint": None, "trailing_incomplete": False}


def _evaluation(index, ionic, line):
    return {"index": index, "native_ionic_label": ionic, "reference": reference(line),
            "iterations": [], "native_convergence": None, "native_convergence_reference": None,
            "complete": False, "force_block_complete": False, "energies": {},
            "accepted_optimizer_step": None, "trial_messages": [], "force_summary": None}


def _force_summary(vectors, flags=None):
    norms = [math.hypot(*v) for v in vectors]
    def group(indices):
        if not indices:
            return {"count": 0, "atom_indices": [], "maximum_norm": None, "maximum_atom_index": None}
        maximum = max(indices, key=lambda i: norms[i])
        return {"count": len(indices), "atom_indices": indices, "maximum_norm": norms[maximum],
                "maximum_atom_index": maximum}
    flags = flags if flags is not None else [[True] * 3 for _ in vectors]
    return {"units": "eV/Angstrom", "index_base": 0, "all": group(list(range(len(vectors)))),
            "free": group([i for i, f in enumerate(flags) if all(f)]),
            "fixed": group([i for i, f in enumerate(flags) if not any(f)]),
            "partial": [i for i, f in enumerate(flags) if any(f) and not all(f)]}


def parse_outcar(path, *, max_bytes=None, analysis=False, band_evaluation=None):
    # Optional observations do not alter the established acceptance dialect.
    # Analysis reads band tables only for the selected evaluation: the explicit
    # zero-based `band_evaluation`, else the latest one of a segment. Earlier
    # evaluations' tables are dropped as parsing moves on, bounding memory.
    if analysis:
        from .analysis_outcar import collect_analysis_line
    segments, current, evaluation = [], None, None
    block, rows, block_ref = None, [], None
    pending_geometry = None
    in_echo, in_parameters, in_final_energy = False, False, False
    force_end_pending = False
    with SnapshotReader(path, "OUTCAR", max_bytes=max_bytes) as reader:
        for line in reader:
            text = line.text
            if analysis and not text.endswith("\n"):
                if current is not None:
                    current.setdefault("analysis_findings", []).append({"code": "partial_trailing_line"})
                continue
            if force_end_pending and text.strip():
                if set(text.strip()) != {"-"}:
                    current["conflicts"].append({"code": "force_block_terminator", "reference": reference(line)})
                force_end_pending = False
            banner = BANNER.match(text)
            if banner or current is None:
                if current is not None:
                    if evaluation is not None and not evaluation["complete"]:
                        current["trailing_incomplete"] = True
                    segments.append(current)
                current = _segment(len(segments), line, banner[1] if banner else None)
                evaluation, block, rows, pending_geometry = None, None, [], None
                in_echo, in_parameters, in_final_energy = False, False, False
            current["range"].update(line_end=line.line_number, byte_end=line.byte_end)
            if re.fullmatch(r"\s*INCAR:\s*", text):
                in_echo = True
            if re.match(r"^\s*POTCAR:", text):
                in_echo = False
            if re.fullmatch(r"\s*Startparameter for this run:\s*", text):
                in_parameters = True
                in_echo = False
            # Effective settings are read only before the electronic loop. The raw
            # INCAR echo is retained separately; later filesystem INCAR is never substituted.
            if evaluation is None and text.endswith("\n"):
                for key, value in outcar_setting_records(text, echoed=in_echo, parameters=in_parameters):
                    target = current["echoed_incar"] if in_echo else current["settings"]
                    if value is None:
                        current["conflicts"].append({"code": "malformed_setting", "tag": key,
                                                     "reference": reference(line)})
                        continue
                    if key in target and target[key]["value"] != value:
                        current["conflicts"].append({"code": "conflicting_setting", "tag": key,
                                                     "previous": target[key], "reference": reference(line)})
                    target[key] = {"value": value, "reference": reference(line)}
            species = re.search(r"VRHFIN\s*=\s*([A-Z][a-z]?)\s*:", text)
            if species and evaluation is None:
                current["species"].append(species[1])
            count = re.search(r"\bNIONS\s*=\s*(\d+)", text)
            if count:
                current["nions"] = int(count[1])
            if "ions per type =" in text:
                current["counts"] = [int(v) for v in text.split("=", 1)[1].split()]
            iteration = ITERATION.search(text)
            if iteration:
                if current["ionic_stop"]:
                    current["conflicts"].append({"code": "evaluation_after_ionic_stop", "reference": reference(line)})
                if current["termination"]["footer_reference"]:
                    current["conflicts"].append({"code": "evaluation_after_footer", "reference": reference(line)})
                ionic, electronic = map(int, iteration.groups())
                if evaluation is None or electronic == 1 or ionic != evaluation["native_ionic_label"]:
                    if evaluation is not None and not evaluation["complete"]:
                        current["trailing_incomplete"] = True
                    if analysis and current["evaluations"] and current["evaluations"][-1]["index"] != band_evaluation:
                        current["evaluations"][-1].pop("band_points", None)
                        current["evaluations"][-1].pop("site_magnetization_tables", None)
                    evaluation = _evaluation(len(current["evaluations"]), ionic, line)
                    if electronic != 1:
                        current["conflicts"].append({"code": "missing_electronic_prefix", "reference": reference(line)})
                    current["evaluations"].append(evaluation)
                elif electronic != evaluation["iterations"][-1]["label"] + 1:
                    current["conflicts"].append({"code": "electronic_label_gap", "reference": reference(line)})
                evaluation["iterations"].append({"label": electronic, "reference": reference(line),
                                                 "algorithm": None, "electronic_free_energy": None})
                in_final_energy, pending_geometry, block = False, None, None
            if evaluation is not None:
                if "EDDAV:" in text:
                    evaluation["iterations"][-1]["algorithm"] = "DAV"
                if re.search(r"\b(?:RMM-DIIS|RMM:)", text):
                    evaluation["iterations"][-1]["algorithm"] = "RMM"
                if "aborting loop because EDIFF is reached" in text:
                    if evaluation["native_convergence"] is False:
                        current["conflicts"].append({"code": "opposing_native_convergence", "reference": reference(line)})
                    evaluation["native_convergence"] = True
                    evaluation["native_convergence_reference"] = reference(line)
                elif "EDIFF was not reached" in text:
                    if evaluation["native_convergence"] is True:
                        current["conflicts"].append({"code": "opposing_native_convergence", "reference": reference(line)})
                    evaluation["native_convergence"] = False
                    evaluation["native_convergence_reference"] = reference(line)
                if re.search(r"\b(?:trial:|trial-energy|ZBRENT:|curvature:)\b", text):
                    evaluation["trial_messages"].append(reference(line))
            if analysis:
                collect_analysis_line(current, evaluation, line, in_echo=in_echo,
                                      in_final_energy=in_final_energy)
            if "direct lattice vectors" in text:
                block, rows, block_ref = "cell", [], reference(line)
                continue
            if "position of ions in cartesian coordinates" in text and evaluation is None:
                block, rows, block_ref = "initial", [], reference(line)
                continue
            if "POSITION" in text and "TOTAL-FORCE" in text:
                if evaluation is not None and evaluation["force_block_complete"]:
                    current["conflicts"].append({"code": "multiple_force_blocks_per_evaluation", "reference": reference(line)})
                block, rows, block_ref = "force", [], reference(line)
                if evaluation is None:
                    current["conflicts"].append({"code": "unassociated_force_block", "reference": reference(line)})
                continue
            if block:
                tokens = text.split()
                width = 6 if block in {"force", "cell"} else 3
                valid_row = len(tokens) >= width and all(re.fullmatch(NUMBER, t, re.I) for t in tokens[:width])
                if valid_row:
                    parsed = [number(t) for t in tokens[:width]]
                    rows.append(parsed)
                    expected = 3 if block == "cell" else current["nions"]
                    if expected is not None and len(rows) == expected:
                        block_ref.update(line_end=line.line_number, byte_end=line.byte_end)
                        values = [[v["value"] for v in row] for row in rows]
                        if any(v is None for row in values for v in row):
                            current["conflicts"].append({"code": "nonfinite_geometry_or_force", "reference": block_ref})
                        elif block == "cell":
                            current["cell"] = {"matrix": [r[:3] for r in values], "reference": block_ref,
                                               "component_half_last_place": max(v["half_last_place"] for r in rows for v in r[:3])}
                            current["cell_history"].append(current["cell"])
                        elif block == "initial":
                            current["initial_positions"] = {"cartesian": values, "reference": block_ref, "cell": current["cell"],
                                                            "position_half_last_place": max(v["half_last_place"] for r in rows for v in r)}
                        elif evaluation is not None:
                            pending_geometry = {"cartesian": [r[:3] for r in values],
                                                "forces": [r[3:] for r in values],
                                                "position_half_last_place": max(v["half_last_place"] for r in rows for v in r[:3]),
                                                "force_half_last_place": max(v["half_last_place"] for r in rows for v in r[3:]),
                                                "reference": block_ref, "evaluation_index": evaluation["index"],
                                                "cell": current["cell"]}
                            force_end_pending = True
                            evaluation["force_block_complete"] = True
                            evaluation["force_summary"] = _force_summary(pending_geometry["forces"])
                        block, rows = None, []
                        continue
                    continue
                if not text.strip() or set(text.strip()) == {"-"}:
                    continue
                if rows:
                    if block == "initial" and current["nions"] is None:
                        current["initial_positions"] = {"cartesian": [[v["value"] for v in r] for r in rows], "reference": block_ref, "cell": current["cell"],
                                                        "position_half_last_place": max(v["half_last_place"] for r in rows for v in r)}
                    else:
                        current["conflicts"].append({"code": "incomplete_" + block + "_block", "reference": block_ref})
                block, rows = None, []
            if "FREE ENERGIE OF THE ION-ELECTRON SYSTEM" in text:
                in_final_energy = True
            toten = re.search(r"free\s+energy\s+TOTEN\s*=\s*(" + NUMBER + ")", text, re.I)
            if toten and evaluation is not None:
                record = {**number(toten[1]), "units": "eV", "reference": reference(line)}
                if in_final_energy:
                    evaluation["energies"]["free_energy"] = record
                else:
                    evaluation["iterations"][-1]["electronic_free_energy"] = record
            energies = re.search(r"energy\s+without entropy\s*=\s*(" + NUMBER + r").*energy\(sigma->0\)\s*=\s*(" + NUMBER + ")", text, re.I)
            if energies and evaluation is not None and in_final_energy:
                for name, token in zip(("without_entropy", "sigma_to_zero"), energies.groups()):
                    evaluation["energies"][name] = {**number(token), "units": "eV", "reference": reference(line)}
                if pending_geometry and evaluation["energies"].get("free_energy", {}).get("value") is not None:
                    evaluation["complete"] = all(v["value"] is not None for v in evaluation["energies"].values())
                    if evaluation["complete"]:
                        current["endpoint"] = pending_geometry
                        if analysis:
                            evaluation["geometry"] = pending_geometry
                in_final_energy = False
            if "reached required accuracy - stopping structural energy minimisation" in text:
                current["ionic_stop"] = reference(line)
            if "General timing and accounting informations for this job:" in text:
                current["termination"]["footer_reference"] = reference(line)
            timing = re.search(r"(Total CPU time used|User time|System time|Elapsed time)\s*\(sec\):\s*(" + NUMBER + ")", text)
            if timing and current["termination"]["footer_reference"]:
                current["termination"]["timing"][timing[1]] = {**number(timing[2]), "reference": reference(line)}
            if FATAL_MARKERS.search(text):
                current["termination"]["fatal"].append(reference(line))
            if re.search(r"LSTOP\s*=\s*T|LABORT\s*=\s*T|STOPCAR.*(?:stop|found)|soft stop", text, re.I):
                current["termination"]["requested_stop"].append(reference(line))
    if current is not None:
        if evaluation is not None and not evaluation["complete"]:
            current["trailing_incomplete"] = True
        if force_end_pending or block in {"force", "cell"}:
            current["trailing_incomplete"] = True
        segments.append(current)
    for segment in segments:
        termination = segment["termination"]
        termination["normal_footer"] = len(termination["timing"]) == 4 and all(x["value"] is not None for x in termination["timing"].values())
        segment["segment_id"] = stable_hash({"source_sha256": reader.record["sha256"], "range": segment["range"], "index": segment["index"]})
    return segments, reader.record


def parse_electronic_row(line, role="OSZICAR"):
    """Parse one complete native row with the batch parser's token semantics."""
    text = line.text
    electronic = re.match(r"\s*([A-Z][A-Z0-9 -]*?)\s*:\s*(\d+)\s+(.*)", text)
    if electronic and electronic[1].strip() not in {"DAV", "RMM", "CG", "DMP"} and len(NUM.findall(electronic[3])) < 5:
        electronic = None
    if not electronic:
        return None
    tokens = NUM.findall(electronic[3])
    # Adjacent signed Fortran fields are legal; omitted columns/trailing text are not.
    residue = NUM.sub("", electronic[3]).strip()
    row = {"label": int(electronic[2]), "algorithm": electronic[1].strip(), "reference": reference(line, role)}
    if len(tokens) not in (5, 6) or residue:
        row["malformed"] = True
    else:
        for key, token in zip(("energy", "dE", "d_eps", "ncg", "rms", "rms_c"), tokens):
            row[key] = number(token)
    return row


def parse_ionic_summary(line, role="OSZICAR"):
    """Parse the native evaluated-energy summary, separate from SCF energy."""
    match = re.match(r"\s*(\d+)\s+F=\s*(" + NUMBER + r")\s+E0=\s*(" + NUMBER + r")\s+d\s*E\s*=\s*(" + NUMBER + ")", line.text, re.I)
    if not match:
        return None
    return {"native_ionic_label": int(match[1]), "free_energy": number(match[2]),
            "sigma_to_zero": number(match[3]), "ionic_dE": number(match[4]),
            "reference": reference(line, role)}


def parse_oszicar(path, role="OSZICAR", *, max_bytes=None, complete_lines_only=False):
    """Keep chronological evaluation groups, including unfinished trailing groups."""
    segments, evaluations, rows = [], [], []
    with SnapshotReader(path, role, max_bytes=max_bytes) as reader:
        for line in reader:
            text = line.text
            if complete_lines_only and not text.endswith("\n"):
                reader.record["partial_trailing_line"] = True
                continue
            row = parse_electronic_row(line, role)
            if row:
                if row["label"] == 1 and rows:
                    evaluations.append({"rows": rows, "summary": None})
                    rows = []
                rows.append(row)
            summary = parse_ionic_summary(line, role)
            if summary:
                native = summary["native_ionic_label"]
                if evaluations and evaluations[-1]["summary"] is not None and native <= evaluations[-1]["summary"]["native_ionic_label"]:
                    segments.append(evaluations)
                    evaluations = []
                evaluations.append({"rows": rows, "summary": summary})
                rows = []
    if rows:
        evaluations.append({"rows": rows, "summary": None})
    if evaluations:
        segments.append(evaluations)
    return segments, reader.record


def _same_printed(first, second):
    if not first or not second or first.get("value") is None or second.get("value") is None:
        return False
    return abs(first["value"] - second["value"]) <= first["half_last_place"] + second["half_last_place"] + 1e-12


def _associate(segment, summaries):
    evaluations = segment["evaluations"]
    if len(evaluations) != len(summaries):
        return False
    for evaluation, summary in zip(evaluations, summaries):
        native = evaluation["iterations"]
        rows = summary["rows"]
        if [r["label"] for r in native] != [r["label"] for r in rows] or not rows:
            return False
        if summary["summary"] is not None:
            if summary["summary"]["native_ionic_label"] != evaluation["native_ionic_label"]:
                return False
            if not _same_printed(evaluation["energies"].get("free_energy"), summary["summary"]["free_energy"]) or not _same_printed(evaluation["energies"].get("sigma_to_zero"), summary["summary"]["sigma_to_zero"]):
                return False
        for left, right in zip(native, rows):
            if right.get("malformed") or not _same_printed(left["electronic_free_energy"], right.get("energy")):
                return False
    for evaluation, summary in zip(evaluations, summaries):
        for iteration, row in zip(evaluation["iterations"], summary["rows"]):
            iteration["oszicar"] = row
        evaluation["oszicar_summary"] = summary["summary"]
    return True


def compare_geometry(first, second, *, position_tolerance=POSITION_TOLERANCE, cell_tolerance=CELL_TOLERANCE):
    """Ordered PBC comparison using ASE's general minimum image (skew cells too)."""
    result = {"status": "unavailable", "position_tolerance_angstrom": position_tolerance,
              "cell_tolerance_angstrom": cell_tolerance, "metric": "ASE general minimum image; fixed order",
              "max_displacement_angstrom": None, "max_cell_difference_angstrom": None}
    if first is None or second is None:
        return result
    if first["species"] != second["species"] or len(first["cartesian"]) != len(second["cartesian"]):
        return dict(result, status="mismatch", reason="ordered species/count mismatch")
    try:
        cell = np.asarray(first["cell"], float)
        difference = float(np.max(np.abs(cell - np.asarray(second["cell"], float))))
        if not math.isfinite(float(np.linalg.det(cell))) or np.linalg.det(cell) <= 0:
            return dict(result, status="unsupported", reason="nonpositive or singular cell")
        # ASE is the optional `structure` extra; a missing install is reported by the CLI.
        from ase.geometry import find_mic

        _, distances = find_mic(np.asarray(first["cartesian"]) - np.asarray(second["cartesian"]), cell, pbc=True)
        maximum = float(np.max(distances))
        return dict(result, status="match" if difference <= cell_tolerance and maximum <= position_tolerance else "mismatch",
                    max_displacement_angstrom=maximum, max_cell_difference_angstrom=difference)
    except (ValueError, np.linalg.LinAlgError):
        return dict(result, status="unsupported", reason="invalid cell or coordinates")


def _geometry(parsed):
    if not parsed or parsed.get("status") != "valid":
        return None
    return {"cell": parsed["cell"], "species": parsed["atom_species"],
            "cartesian": parsed["cartesian_coordinates"], "constraints": parsed["selective_dynamics"]}


def _read_small(path, role, sources, *, limit=4 * 1024 * 1024):
    with SnapshotReader(path, role, max_bytes=limit) as reader:
        text = "".join(line.text for line in reader)
    sources.append(reader.record)
    if reader.record["coverage"] != "complete":
        raise ValueError(f"Incomplete {role} source")
    return text


def _scope(segment):
    values = {k: v["value"] for k, v in segment["settings"].items()}
    echoed = {k: v["value"] for k, v in segment["echoed_incar"].items()}
    reasons = []
    if segment["version"] not in SUPPORTED_VERSIONS:
        reasons.append("unvalidated_version_dialect")
    for key in ("LHFCALC", "LSORBIT", "LNONCOLLINEAR"):
        if key not in values:
            reasons.append("missing_mode_evidence:" + key)
        elif values[key] is not False:
            reasons.append("unsupported_mode:" + key)
    if values.get("IALGO") not in (38, 48) or values.get("ISPIN") not in (1, 2) or values.get("ICHARG") not in (0, 1, 2):
        reasons.append("unsupported_electronic_mode")
    for key in ("ML_LMLFF", "ML_MODE", "IMAGES", "ICHAIN", "I_CONSTRAINED_M", "EFIELD", "EFIELD_PEAD", "LEPSILON", "LCALCEPS", "LOPTICS", "LCHIMAG", "EFOR", "LATTICE_CONSTRAINTS", "LRPA", "LMP2", "LMP2LT", "LTIME_EVOLUTION"):
        v = values.get(key, echoed.get(key))
        if (key in {"EFIELD_PEAD", "EFOR", "LATTICE_CONSTRAINTS"} and (key in values or key in echoed)) or v not in (None, False, 0, "NONE"):
            reasons.append("unsupported_control:" + key)
    if values.get("ALGO", echoed.get("ALGO")) not in (None, "N", "NORMAL", "F", "FAST", "V", "VERYFAST"):
        reasons.append("unsupported_requested_algorithm")
    if values.get("METAGGA", echoed.get("METAGGA")) not in (None, "NONE", "--"):
        reasons.append("unsupported_meta_gga")
    if values.get("NSW") == 0 and values.get("IBRION") == -1:
        mode = "static"
    elif type(values.get("NSW")) is int and values["NSW"] > 0 and values.get("IBRION") in (1, 2, 3) and values.get("ISIF") in (0, 2):
        mode = "fixed-cell-relaxation"
    else:
        mode = "unsupported"
        reasons.append("unsupported_ionic_mode")
    return {"calculation": mode, "supported": not reasons, "reasons": reasons}


def inspect_result(directory, *, segment=None, stdout=None, max_bytes=None):
    """Read one explicit run directory without writing or querying Jobs state.

    File correspondence is reconstructed from full native labels and printed
    energy intervals, not directory co-location. This is not execution binding.
    """
    root = Path(directory).expanduser().absolute()
    result = {"schema_version": 1, "kind": "vasp-result-evidence", "parser": {"name": "cmw-vasp-native", "version": PARSER_VERSION,
              "dialect": " and ".join(SUPPORTED_VERSIONS) + " ordinary DAV/RMM SCF, fixed cell"}, "run_directory": str(root),
              "sources": [], "conflicts": [], "limitations": ["No OS exit code is inferred from native output.",
              "Current input bytes alone do not prove executed input identity.",
              "Cross-file correspondence is numerical/structural evidence, not an atomic snapshot.",
              "Optimizer trial evaluations are not counted as accepted steps.",
              "Wavefunction, charge-density validity and physical-model accuracy are unassessed."],
              "execution": {"exit_code": None, "signal": None, "bound": False},
              "policy_assessment": None, "status": "inspected", "exit_code": 0}
    try:
        segments, source = parse_outcar(root / "OUTCAR", max_bytes=max_bytes)
        result["sources"].append(source)
        result["segments"] = [{"index": s["index"], "segment_id": s["segment_id"], "version": s["version"],
                               "range": s["range"], "evaluation_count": len(s["evaluations"]),
                               "normal_footer": s["termination"]["normal_footer"]} for s in segments]
        if not segments:
            raise ValueError("OUTCAR has no readable segment")
        if segment is None and len(segments) != 1:
            result.update(status="selection_required", exit_code=2, selected_segment=None)
            return _finish_result(result)
        selected = 0 if segment is None else segment
        if type(selected) is not int or not 0 <= selected < len(segments):
            raise ValueError("Selected OUTCAR segment does not exist (zero-based index)")
        current = segments[selected]
        result.update(selected_segment=current, mode=_scope(current))
        result["conflicts"].extend(current["conflicts"])
        table_path = Path(stdout) if stdout else root / "OSZICAR"
        if table_path.exists():
            tables, table_source = parse_oszicar(table_path, "stdout" if stdout else "OSZICAR", max_bytes=max_bytes)
            result["sources"].append(table_source)
            associated = len(tables) == len(segments) and _associate(current, tables[selected])
            empty_table = table_source["bytes_read"] == 0
            result["electronic_table_correspondence"] = "unavailable" if empty_table else "matched" if associated else "conflict"
            if any(row["algorithm"] not in {"DAV", "RMM"} for table in tables for item in table for row in item["rows"]):
                result["mode"]["supported"] = False
                result["mode"]["reasons"].append("unsupported_table_algorithm")
            if not associated and not empty_table:
                result["conflicts"].append({"code": "electronic_table_correspondence", "reason": "native labels, evaluation boundaries, full per-iteration energies or segment counts differ"})
        else:
            result["electronic_table_correspondence"] = "unavailable"
        parsed = {}
        for role in ("POSCAR", "CONTCAR", "INCAR"):
            if (root / role).exists():
                raw = _read_small(root / role, role, result["sources"])
                parsed[role] = parse_incar(raw) if role == "INCAR" else parse_poscar(raw)
                parsed[role].pop("raw_text", None)
        result["filesystem_inputs"] = parsed
        values = {k: v["value"] for k, v in current["settings"].items()}
        for evaluation in current["evaluations"]:
            iterations = evaluation["iterations"]
            row = iterations[-1].get("oszicar", {}) if iterations else {}
            if any(i["algorithm"] not in {"DAV", "RMM"} for i in iterations):
                result["mode"]["supported"] = False
                result["mode"]["reasons"].append("unrecognized_native_minimizer_phase")
            threshold = values.get("EDIFF")
            threshold = threshold if type(threshold) in (int, float) else None
            checks = {name: below_printed(row.get(name), threshold) for name in ("dE", "d_eps")}
            numeric = "FAIL" if "FAIL" in checks.values() else "PASS" if all(v == "PASS" for v in checks.values()) else "NOT_APPLICABLE" if threshold == 0 else "UNKNOWN"
            evaluation.update(electronic_iteration_count=len(iterations), effective_ediff=threshold,
                              effective_nelm=values.get("NELM"), numeric_checks=checks, numeric_convergence=numeric,
                              final_electronic_row=row or None,
                              budget_reached=(len(iterations) >= values["NELM"]) if isinstance(values.get("NELM"), int) else None)
            evaluation["nonfinite_findings"] = [{"field": key, "reference": it.get("oszicar", {}).get("reference")} for it in iterations for key, value in it.get("oszicar", {}).items() if isinstance(value, dict) and value.get("finding") == "nonfinite_or_overflow"]
            if evaluation["nonfinite_findings"]:
                result["conflicts"].append({"code": "nonfinite_electronic_values", "evaluation_index": evaluation["index"]})
            if ((numeric == "FAIL" and evaluation["native_convergence"] is True)
                    or (numeric == "PASS" and evaluation["native_convergence"] is False)):
                result["conflicts"].append({"code": "native_numeric_convergence_conflict", "evaluation_index": evaluation["index"]})
            if row.get("algorithm") not in (None, "DAV", "RMM"):
                result["mode"]["supported"] = False
                result["mode"]["reasons"].append("unsupported_table_algorithm")
        poscar, contcar = _geometry(parsed.get("POSCAR")), _geometry(parsed.get("CONTCAR"))
        species = [s for s, n in zip(current["species"], current["counts"]) for _ in range(n)]
        if len(current["species"]) != len(current["counts"]) or sum(current["counts"]) != current["nions"] or not species:
            result["conflicts"].append({"code": "native_species_count_mismatch"})
        if current["endpoint"] and len(current["endpoint"]["cartesian"]) != len(species):
            result["conflicts"].append({"code": "endpoint_atom_count_mismatch"})
        initial = None
        if current["cell"] and current["initial_positions"]:
            initial = {"cell": (current["initial_positions"].get("cell") or current["cell"])["matrix"], "cartesian": current["initial_positions"]["cartesian"], "species": species}
        endpoint = current["endpoint"]
        geometry = None
        if endpoint and endpoint["cell"]:
            geometry = {"cell": endpoint["cell"]["matrix"], "cartesian": endpoint["cartesian"], "species": species}
            geometry["fractional"] = (np.asarray(geometry["cartesian"]) @ np.linalg.inv(np.asarray(geometry["cell"]))).tolist()
            geometry["geometry_id"] = stable_hash(geometry)
            geometry["printed_resolution"] = {
                "position_component_half_last_place_angstrom": endpoint["position_half_last_place"],
                "cell_component_half_last_place_angstrom": endpoint["cell"]["component_half_last_place"],
            }
        comparisons = {"initial_poscar": compare_geometry(initial, poscar), "endpoint_poscar": compare_geometry(geometry, poscar),
                       "endpoint_contcar": compare_geometry(geometry, contcar), "fixed_cell": {"status": "unavailable"}}
        if geometry and initial:
            delta = max(float(np.max(np.abs(np.asarray(c["matrix"]) - np.asarray(initial["cell"])))) for c in current["cell_history"])
            comparisons["fixed_cell"] = {"status": "match" if delta <= CELL_TOLERANCE else "mismatch", "max_cell_difference_angstrom": delta}
        flags = poscar["constraints"] if poscar else None
        constraint_match = flags == contcar["constraints"] if poscar is not None and contcar is not None else None
        result["constraints"] = {"flags": flags, "source_role": "POSCAR", "input_binding": "unestablished",
                                 "contcar_flags_match": constraint_match, "partial": bool(flags and any(any(f) and not all(f) for f in flags))}
        if geometry:
            geometry["constraints"] = flags
        result["endpoint"] = {"geometry": geometry, "evaluation_index": endpoint["evaluation_index"] if endpoint else None,
                              "comparisons": comparisons, "is_last_complete_evaluation": bool(endpoint and current["evaluations"] and endpoint["evaluation_index"] == len(current["evaluations"]) - 1),
                              "is_final_segment": selected == len(segments) - 1,
                              "force_summary": _force_summary(endpoint["forces"], flags) if endpoint and (flags is None or len(flags) == len(endpoint["forces"])) else None,
                              "force_vectors": endpoint["forces"] if endpoint else None,
                              "force_half_last_place": endpoint["force_half_last_place"] if endpoint else None}
        if endpoint and poscar is None and result["endpoint"]["force_summary"]:
            result["endpoint"]["force_summary"]["free"] = None
            result["endpoint"]["force_summary"]["fixed"] = None
        result["ionic"] = {"native_stopping_reference": current["ionic_stop"], "ediffg": values.get("EDIFFG"),
                           "criterion_kind": "force" if isinstance(values.get("EDIFFG"), (int, float)) and values["EDIFFG"] < 0 else "energy" if isinstance(values.get("EDIFFG"), (int, float)) and values["EDIFFG"] > 0 else "step_budget" if values.get("EDIFFG") == 0 else "unknown",
                           "budget_reached": (current["evaluations"][-1]["native_ionic_label"] >= values["NSW"]) if current["evaluations"] and type(values.get("NSW")) is int and values["NSW"] > 0 else None,
                           "budget_basis": "native ionic label; not accepted optimizer step count",
                           "accepted_step_count": None}
        result["input_comparison"] = []
        incar = parsed.get("INCAR", {}).get("settings", {})
        for key, value in incar.items():
            if key in values and values[key] != value:
                result["input_comparison"].append({"tag": key, "filesystem": value, "effective": values[key], "status": "conflict"})
        if not result["mode"]["supported"]:
            result.update(status="unsupported", exit_code=2)
    except (OSError, ValueError, SourceSnapshotError) as error:
        if getattr(error, "record", None):
            result["sources"].append(error.record)
        result.update(status="invalid", exit_code=1, error=str(error))
    return _finish_result(result)


def _finish_result(result):
    nonfinite = []
    def finite_tree(value, path):
        if isinstance(value, float) and not math.isfinite(value):
            nonfinite.append(path)
            return None
        if isinstance(value, dict):
            return {k: finite_tree(v, path + "." + k) for k, v in value.items()}
        if isinstance(value, list):
            return [finite_tree(v, path + f"[{i}]") for i, v in enumerate(value)]
        return value
    result = finite_tree(result, "evidence")
    if nonfinite:
        result["conflicts"].append({"code": "nonfinite_derived_values", "locations": nonfinite})
    sources = result["sources"]
    result["snapshot_id"] = stable_hash({"schema_version": 1, "sources": [{"role": s["role"], "sha256": s["sha256"], "bytes_read": s["bytes_read"]} for s in sources]})
    result["coverage"] = {"all_sources_complete": all(s["coverage"] == "complete" for s in sources),
                          "all_sources_stable": all(s["stable"] for s in sources),
                          "full_electronic_history": bool(result.get("selected_segment") and result["selected_segment"]["evaluations"] and not result["selected_segment"]["conflicts"] and not result["selected_segment"]["trailing_incomplete"] and all(e["complete"] for e in result["selected_segment"]["evaluations"]))}
    return result
