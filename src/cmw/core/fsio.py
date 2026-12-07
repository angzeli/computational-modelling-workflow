"""Shared low-level I/O primitives: durable atomic writes, UTC timestamps, strict JSON.

Adopters persist the bytes and timestamp formats they wrote before these helpers
existed; the helpers only centralize how those bytes reach the disk.
"""

from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import tempfile
import time
from typing import Any


def sync_directory(path: Path | str) -> None:
    """Make a directory's entry changes (created, replaced or removed names) durable."""

    descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def atomic_write_bytes(
    path: Path | str, data: bytes, *, exclusive: bool = False, mode: int | None = None
) -> None:
    """Publish complete bytes at ``path``; readers never observe a partial file.

    The file and then its parent directory are fsynced before this returns. With
    ``exclusive`` the bytes are published by hard link, so an existing target is
    never replaced and FileExistsError is raised instead. ``mode`` is applied
    before publication; without it the file keeps its temporary's private 0o600.
    The parent directory must already exist.
    """

    path = Path(path)
    descriptor, name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(data)
            handle.flush()
            if mode is not None:
                os.fchmod(handle.fileno(), mode)
            os.fsync(handle.fileno())
        if exclusive:
            os.link(name, path)
        else:
            os.replace(name, path)
        sync_directory(path.parent)
    finally:
        Path(name).unlink(missing_ok=True)


def atomic_write_text(
    path: Path | str, text: str, *, encoding: str = "utf-8", exclusive: bool = False
) -> None:
    """Encode ``text`` without newline translation and publish it like atomic_write_bytes."""

    atomic_write_bytes(path, text.encode(encoding), exclusive=exclusive)


# Two persisted UTC formats exist; neither may be rewritten into the other.
def utc_now_iso() -> str:
    """Current UTC time as ``datetime.isoformat()``: ``+00:00``, microseconds only if nonzero."""

    return datetime.now(timezone.utc).isoformat()


def utc_z(epoch: float) -> str:
    """Epoch seconds as ``YYYY-MM-DDTHH:MM:SS.ffffffZ`` with truncated microseconds."""

    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(epoch)) + f".{int(epoch % 1 * 1e6):06d}Z"


def utc_now_z() -> str:
    """Current time in the ``utc_z`` format."""

    return utc_z(time.time())


class StrictJSONError(ValueError):
    """A duplicate object key (``kind="duplicate"``) or a NaN/Infinity constant
    (``kind="nonfinite"``); ``token`` is the key or constant. Callers map it to
    their own exception type and message."""

    def __init__(self, kind: str, token: str) -> None:
        label = "Duplicate JSON object key" if kind == "duplicate" else "Non-finite JSON constant"
        super().__init__(f"{label}: {token}")
        self.kind = kind
        self.token = token


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise StrictJSONError("duplicate", key)
        result[key] = value
    return result


def _reject_constant(token: str) -> None:
    raise StrictJSONError("nonfinite", token)


def loads_strict(
    text: str | bytes, *, reject_duplicates: bool = True, reject_nonfinite: bool = True
) -> Any:
    """``json.loads`` that raises StrictJSONError for the selected rejections.

    Malformed JSON still raises JSONDecodeError and excessive nesting RecursionError.
    """

    return json.loads(
        text,
        object_pairs_hook=_unique_object if reject_duplicates else None,
        parse_constant=_reject_constant if reject_nonfinite else None,
    )
