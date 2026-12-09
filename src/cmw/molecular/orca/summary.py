"""Read-only table of finalized ORCA stage records under one directory.

``summarize`` lists every ORCA stage ``job.json`` below a root (the flat Jobs
layout and workflow attempts alike) and reports what each record already says:
stage, identities, the recorded execution and scientific verdicts, the final
energy and imaginary-frequency count from stored evidence. It adds ORCA's
printed thermochemistry and the restricted HOMO/LUMO gap, read from the
recorded output only while that output still matches its recorded SHA-256.

It never re-judges validity, writes nothing beside the optional new CSV file,
and follows no symbolic links.
"""

from __future__ import annotations

import csv
import io
import json
import os
from pathlib import Path

from cmw.core.attempt_records import record_artifact_path
from cmw.core.provenance import file_hash

from .thermochemistry import FIELDS, read_thermochemistry


SCHEMA_VERSION = 1
RECORD_NAME = "job.json"
MAX_RECORDS = 4096
MAX_RECORD_BYTES = 4 * 1024 ** 2
# The gap needs the whole output text; larger outputs report a reason instead.
MAX_GAP_OUTPUT_BYTES = 64 * 1024 ** 2
THERMO_COLUMNS = tuple(FIELDS)
COLUMNS = (
    "record", "stage_type", "target_id", "attempt_id", "execution_status", "scientific_status",
    "reusable", "final_energy_hartree", "imaginary_frequency_count", "output_status",
    "thermochemistry_status", *THERMO_COLUMNS, "quasi_rrho", "cutoff_frequency_cm1",
    "symmetry_number", "homo_lumo_gap_ev", "gap_status",
)


def _record_paths(root: Path) -> list[Path]:
    found = []
    for directory, subdirectories, files in os.walk(root, followlinks=False):
        subdirectories.sort()
        if RECORD_NAME in files:
            path = Path(directory) / RECORD_NAME
            if not path.is_symlink():
                found.append(path)
                if len(found) > MAX_RECORDS:
                    raise ValueError(f"more than {MAX_RECORDS} {RECORD_NAME} records under {root}; "
                                     "summarize a narrower directory")
    return sorted(found)


def _load(path: Path) -> dict | None:
    """The record document, or None when it is unreadable, oversized or not JSON."""
    try:
        if path.stat().st_size > MAX_RECORD_BYTES:
            return None
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError):
        return None
    return document if isinstance(document, dict) else None


def _is_stage_record(document: dict) -> bool:
    scientific, evidence = document.get("scientific"), document.get("evidence")
    return (document.get("schema_version") == 1 and "execution_intent" in document
            and isinstance(scientific, dict) and "stage_type" in scientific
            and isinstance(evidence, dict) and isinstance(document.get("artifacts"), dict))


def _output(document: dict, record: Path) -> tuple[Path | None, str]:
    """The recorded output path and whether it still matches its recorded hash."""
    artifact = document["artifacts"].get("output")
    if not isinstance(artifact, dict) or not isinstance(artifact.get("path"), str):
        return None, "UNRECORDED"
    try:  # As reuse checking locates it, including attempts moved by layout migration.
        path = record_artifact_path(document, artifact, metadata_path=record)
    except (OSError, ValueError, KeyError, TypeError):
        return None, "UNRESOLVED"
    if path.is_symlink() or not path.is_file():
        return path, "MISSING"
    if path.stat().st_size != artifact.get("size_bytes") or file_hash(path) != artifact.get("sha256"):
        return path, "CHANGED"
    return path, "VERIFIED"


def _thermochemistry(row: dict, path: Path) -> None:
    blocks = read_thermochemistry(path)
    if not blocks:
        row["thermochemistry_status"] = "NONE"
        return
    if len(blocks) > 1:  # Which block a reader means is a scientific choice; none is made here.
        row["thermochemistry_status"] = "MULTIPLE"
        return
    block = blocks[0]
    row["thermochemistry_status"] = "COMPLETE" if block["complete"] else "INCOMPLETE"
    for name in THERMO_COLUMNS:
        value = block["values"].get(name)
        if value is not None and name not in block["conflicts"]:
            row[name] = value["printed"]
    row.update({key: block["settings"].get(key) for key in ("quasi_rrho", "cutoff_frequency_cm1", "symmetry_number")})


def _gap(row: dict, path: Path) -> None:
    if path.stat().st_size > MAX_GAP_OUTPUT_BYTES:
        row["gap_status"] = "OUTPUT_TOO_LARGE"
        return
    # Imported here so that the stage bridge does not load the properties parser.
    from .properties import parse_ground_state_frontier_orbitals

    try:
        frontier = parse_ground_state_frontier_orbitals(path.read_text(encoding="utf-8", errors="replace"),
                                                        spin_mode="restricted")
    except (ValueError, KeyError, IndexError) as exc:
        row["gap_status"] = "UNAVAILABLE: " + str(exc)
        return
    row["homo_lumo_gap_ev"] = frontier.lumo.energy_ev - frontier.homo.energy_ev
    row["gap_status"] = "RESTRICTED_FRONTIER"


def _row(document: dict, record: Path, root: Path) -> dict:
    evidence, scientific = document["evidence"], document["scientific"]
    execution = document.get("execution") if isinstance(document.get("execution"), dict) else {}
    target = document.get("target") if isinstance(document.get("target"), dict) else {}
    attempt = document.get("attempt") if isinstance(document.get("attempt"), dict) else {}
    imaginary = evidence.get("imaginary_frequencies_cm1")
    row = dict.fromkeys(COLUMNS)
    row.update(record=str(record.relative_to(root)), stage_type=scientific.get("stage_type"),
               target_id=target.get("target_id"), attempt_id=attempt.get("attempt_id"),
               execution_status=execution.get("status"), scientific_status=scientific.get("status"),
               reusable=document.get("reusable"), final_energy_hartree=evidence.get("final_energy_hartree"),
               imaginary_frequency_count=len(imaginary) if isinstance(imaginary, list) else None,
               thermochemistry_status="NOT_READ", gap_status="NOT_READ")
    path, row["output_status"] = _output(document, record)
    if row["output_status"] == "VERIFIED":
        _thermochemistry(row, path)
        _gap(row, path)
    return row


def summarize(root: str | Path) -> dict[str, object]:
    """Rows for every ORCA stage record below ``root``; other ``job.json`` files are counted."""
    root = Path(root).expanduser()
    if not root.is_absolute() or not root.is_dir() or root.is_symlink():
        raise ValueError("summarize needs an existing absolute directory that is not a symbolic link")
    rows, skipped = [], 0
    for record in _record_paths(root):
        document = _load(record)
        if document is None or not _is_stage_record(document):
            skipped += 1
            continue
        rows.append(_row(document, record, root))
    return {"schema_version": SCHEMA_VERSION, "root": str(root), "columns": list(COLUMNS),
            "rows": rows, "skipped_records": skipped}


def _csv_text(value: object) -> str:
    """Spreadsheet-safe cell text; a leading formula character is neutralised."""
    text = "" if value is None else str(value)
    risky = text.lstrip()[:1] in ("=", "+", "-", "@") or text[:1] in ("\t", "\r", "\n")
    return "'" + text if risky and not _is_number(text) else text


def _is_number(text: str) -> bool:
    try:
        float(text)
    except ValueError:
        return False
    return True


def write_csv(summary: dict[str, object], destination: str | Path) -> Path:
    """Write the table once to a new file; an existing file is never replaced."""
    destination = Path(destination).expanduser()
    if not destination.is_absolute():
        raise ValueError("the CSV destination must be an absolute path")
    buffer = io.StringIO()
    writer = csv.DictWriter(buffer, fieldnames=summary["columns"], lineterminator="\n")
    writer.writeheader()
    for row in summary["rows"]:
        writer.writerow({key: _csv_text(row[key]) for key in summary["columns"]})
    with destination.open("x", encoding="utf-8", newline="") as handle:
        handle.write(buffer.getvalue())
    return destination


__all__ = ["COLUMNS", "summarize", "write_csv"]
