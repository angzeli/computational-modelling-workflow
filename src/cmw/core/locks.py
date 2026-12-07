"""Conservative local locks for stage mutation.

These host/PID locks do not provide scheduler or shared-cluster coordination.
Remote-host or unreadable ownership is uncertain and therefore fails closed.
Schema 2 owners also record the kernel process identity, so PID reuse or a
reboot proves the owner gone; schema 1 owners keep the bare PID probe.
"""

from __future__ import annotations

import json
import os
import socket
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any
from uuid import uuid4

from . import process_identity

class LockState(str, Enum):
    ABSENT = "ABSENT"
    ACTIVE_LOCAL = "ACTIVE_LOCAL"
    STALE_LOCAL = "STALE_LOCAL"
    UNCERTAIN = "UNCERTAIN"


@dataclass(frozen=True)
class LockOwner:
    schema_version: int
    token: str
    hostname: str
    pid: int
    job_id: str
    created_at: str
    identity: dict[str, Any] | None = field(default=None, hash=False)


@dataclass(frozen=True)
class LockInspection:
    state: LockState
    reason: str
    owner: LockOwner | None = None


def _pid_state(pid: int) -> LockState:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return LockState.STALE_LOCAL
    except (PermissionError, OSError):
        return LockState.UNCERTAIN
    return LockState.ACTIVE_LOCAL


def _identity_state(owner: LockOwner) -> tuple[LockState, str]:
    identity = owner.identity
    if (
        not isinstance(identity, dict)
        or identity.get("version") != 2
        or identity.get("pid") != owner.pid
        or identity.get("host") != owner.hostname
    ):
        return LockState.UNCERTAIN, "recorded identity is incomplete or inconsistent"
    observation = process_identity.observe(identity)
    status = process_identity.IdentityStatus
    state = {status.VERIFIED: LockState.ACTIVE_LOCAL, status.GONE: LockState.STALE_LOCAL}
    # A VERIFIED result is decided by the whole record, not one named check.
    check = observation.checks.get(observation.deciding_check, {"reason": "recorded identity matches"})
    return state.get(observation.status, LockState.UNCERTAIN), str(check["reason"])


def inspect_lock(path: Path, *, hostname: str | None = None) -> LockInspection:
    """Diagnose lock ownership without mutating it."""

    if not path.exists():
        return LockInspection(LockState.ABSENT, "lock does not exist")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        owner = LockOwner(
            schema_version=int(data["schema_version"]),
            token=str(data["token"]),
            hostname=str(data["hostname"]),
            pid=int(data["pid"]),
            job_id=str(data.get("job_id", "")),
            created_at=str(data["created_at"]),
            identity=data.get("identity"),
        )
    except (OSError, UnicodeError, ValueError, KeyError, TypeError):
        return LockInspection(LockState.UNCERTAIN, "lock ownership is unreadable")
    local_hostname = hostname or socket.gethostname()
    if owner.hostname != local_hostname:
        return LockInspection(
            LockState.UNCERTAIN,
            f"lock belongs to another or unknown host: {owner.hostname}",
            owner,
        )
    if owner.schema_version == 1:
        state, detail = _pid_state(owner.pid), ""
    elif owner.schema_version == 2:
        state, detail = _identity_state(owner)
        detail = f": {detail}"
    else:
        return LockInspection(
            LockState.UNCERTAIN, f"unsupported lock schema {owner.schema_version}", owner
        )
    reasons = {
        LockState.ACTIVE_LOCAL: f"local owner PID {owner.pid} is active",
        LockState.STALE_LOCAL: f"local owner PID {owner.pid} is absent",
        LockState.UNCERTAIN: f"local owner PID {owner.pid} cannot be verified",
    }
    return LockInspection(state, reasons[state] + detail, owner)


@contextmanager
def _mutation_guard(path: Path):
    # The ownership pathname is replaceable; this inode must remain stable.
    # Serialize release as well, so a delayed token check cannot unlink a successor.
    try:
        import fcntl
    except ImportError as exc:
        raise RuntimeError("Local stage lock mutation requires POSIX file locks") from exc
    guard = path.with_name(f".{path.name}.guard")
    descriptor = os.open(guard, os.O_RDWR | os.O_CREAT, 0o600)
    with os.fdopen(descriptor, "r+") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def acquire_lock(
    path: Path,
    *,
    job_id: str,
    owner_pid: int | None = None,
    replace_stale: bool = False,
) -> LockOwner:
    """Acquire exclusively; stale replacement must be requested explicitly."""

    path.parent.mkdir(parents=True, exist_ok=True)
    with _mutation_guard(path):
        return _acquire_locked(path, job_id=job_id, owner_pid=owner_pid, replace_stale=replace_stale)


def _acquire_locked(path: Path, *, job_id: str, owner_pid: int | None, replace_stale: bool) -> LockOwner:
    pid = os.getpid() if owner_pid is None else owner_pid
    try:
        identity = process_identity.capture(pid)
    except (OSError, ValueError) as exc:
        # Refuse rather than record an owner whose PID reuse would be undetectable.
        raise RuntimeError(f"lock owner PID {pid} cannot be identified: {exc}") from exc
    inspection = inspect_lock(path)
    if inspection.state is LockState.STALE_LOCAL and replace_stale:
        try:
            path.unlink()
        except FileNotFoundError:
            pass
    elif inspection.state is not LockState.ABSENT:
        raise RuntimeError(f"{inspection.state.value}: {inspection.reason}")

    owner = LockOwner(
        schema_version=2,
        token=uuid4().hex,
        hostname=identity["host"],
        pid=pid,
        job_id=job_id,
        created_at=datetime.now(timezone.utc).isoformat(),
        identity=identity,
    )
    descriptor: int | None = None
    try:
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            descriptor = None
            json.dump(asdict(owner), handle, indent=2, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
    except FileExistsError as exc:
        raise RuntimeError(f"lock was acquired concurrently: {path}") from exc
    finally:
        if descriptor is not None:
            os.close(descriptor)
    return owner


def campaign_mutation_lock_path(campaign_root: Path | str) -> Path:
    """Lock shared by every operation that renames or deletes campaign attempts."""

    # Cleanup introduced this filename; layout migration reuses it so the two
    # mutations exclude each other in campaigns that already hold the lock.
    return Path(campaign_root) / ".cmw" / "cleanup.lock"


def release_lock(path: Path, *, token: str) -> bool:
    """Release only when the caller proves ownership with the lock token."""

    if not path.parent.exists():
        return False
    with _mutation_guard(path):
        inspection = inspect_lock(path)
        if inspection.owner is None or inspection.owner.token != token:
            return False
        try:
            path.unlink()
        except FileNotFoundError:
            return False
        return True
