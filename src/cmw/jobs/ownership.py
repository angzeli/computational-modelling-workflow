"""Kernel locks and birth identity; never identify ownership by engine name."""
from contextlib import contextmanager
from dataclasses import dataclass
from enum import StrEnum
import errno
import fcntl
import os
from pathlib import Path
import socket
import sqlite3
import time

import psutil

from cmw.core import process_identity
from cmw.core.process_identity import IdentityObservation, IdentityStatus, boot_session_id, valid_record
from .store import JobsError, private_opener


OwnershipStatus = IdentityStatus
OwnershipObservation = IdentityObservation
valid_owner_record = valid_record


def identity(pid=None):
    return process_identity.capture(pid)


def _legacy_identity(pid):
    process = psutil.Process(pid)
    return {'pid': process.pid, 'birth': process.create_time(), 'host': socket.gethostname(),
            'boot': psutil.boot_time()}


def identity_for(record, pid=None):
    """Recapture in the originating format, including members of a v1 session."""
    pid = record['pid'] if pid is None else pid
    if record.get('version', 1) == 1 and 'boot' in record:
        return _legacy_identity(pid)
    return identity(pid)


def observe_owner(record):
    """Observe ownership. Absence needs positive evidence on the recorded host."""
    return process_identity.observe(record)


def owner_alive(owner):
    """Historical runners need a Boolean. Only a complete matching read grants authority."""
    deadline = time.monotonic() + 0.1
    result = observe_owner(owner)
    # psutil's old Process constructor tolerated one denied read before CMW's
    # explicit birth check. Repeat the full observation, never part of a record.
    # Don't sleep: that could make exception cleanup observe recovery after the
    # original operation already gave up, while its payload still drains.
    if result.status is OwnershipStatus.UNVERIFIABLE and time.monotonic() < deadline:
        result = observe_owner(owner)
    return result.status is OwnershipStatus.VERIFIED


@contextmanager
def exclusive(path):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with open(path, "a+", opener=private_opener) as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise JobsError(f"Already owned: {path.name}") from exc
        try:
            yield handle
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def lock_held(path, *, strict=False):
    try:
        with path.open("r") as handle:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
            fcntl.flock(handle, fcntl.LOCK_UN)
        return False
    except FileNotFoundError:
        return False
    except OSError:
        if strict:
            raise
        return True  # Inaccessible ownership must not authorize dispatch.


class OwnershipUnavailable(JobsError):
    """A read-only session observation can be retried without replaying control."""

    def __init__(self, deciding_check, message):
        super().__init__(message)
        self.deciding_check = deciding_check


class OwnershipContradiction(JobsError):
    """Readable evidence contradicts the recorded control identity or intent."""


class ObservationFinished(JobsError):
    """This observation ended; its caller owns the next phase or fresh intent."""


def is_unavailable(error):
    """Recognise read failures even when a queue/API boundary wraps their cause."""
    seen = set()
    while error is not None and id(error) not in seen:
        seen.add(id(error))
        if isinstance(error, (OwnershipContradiction, ObservationFinished)):
            return False
        if isinstance(error, OwnershipUnavailable):
            return True
        if isinstance(error, psutil.ZombieProcess):
            return True
        if isinstance(error, (ProcessLookupError, psutil.NoSuchProcess)):
            return False  # The observing call site must classify confirmed absence.
        if isinstance(error, (OSError, psutil.Error, sqlite3.Error)):
            return True
        error = error.__cause__
    return False


def _session_read(check, observe):
    try:
        return observe()
    except JobsError:
        raise
    except Exception as exc:
        raise OwnershipUnavailable(check, 'Managed process group is not fully observable') from exc


def group_members(pgid, *, pids=None, process_factory=psutil.Process, session=False):
    """Only inspect membership of the group we created. No engine-name discovery."""
    membership = os.getsid if session else os.getpgid

    def scan():
        members = []
        for pid in psutil.pids() if pids is None else pids:
            # POSIX PID 0 means the caller to getsid/getpgid, not the kernel row.
            if pid <= 0:
                continue
            try:
                if membership(pid) == pgid and process_factory(pid).status() != psutil.STATUS_ZOMBIE:
                    members.append(pid)
            except psutil.ZombieProcess as exc:
                raise OwnershipUnavailable('group_members', 'Member state is unreadable') from exc
            except (ProcessLookupError, psutil.NoSuchProcess):
                continue
            except (PermissionError, psutil.AccessDenied) as exc:
                # An unreadable member cannot be declared ended. The PID may
                # have changed groups or disappeared since the first read.
                try:
                    if membership(pid) == pgid:
                        raise OwnershipUnavailable('group_members', 'Managed process group is not fully observable') from exc
                except ProcessLookupError:
                    pass
        return members

    return _session_read('group_members', scan)


def _require_same_member(record, current, message):
    if current == record:
        return
    for field in ('host', 'boot', 'birth'):
        if field in record and record[field] != current.get(field):
            # A v1 mismatch or foreign host cannot establish a lost owner.
            raise OwnershipUnavailable(field, message)
    raise OwnershipContradiction(message)


def snapshot_owned_session(owner, known=()):
    try:
        return _snapshot_owned_session(owner, known)
    except JobsError:
        raise
    except Exception as exc:
        raise OwnershipUnavailable('session_observation', 'Session evidence cannot be read') from exc


def _snapshot_owned_session(owner, known):
    """Observe an anchored session without equating exit races with drainage.

    ``known`` contains original birth identities retained by the cancellation
    coordinator. A readable original whose topology is disappearing remains
    pending; zombies remain members. This function never sends a signal.
    """
    sid = owner['pid']
    originals = {}
    for member in known:
        if member['pid'] in originals and originals[member['pid']] != member:
            raise OwnershipContradiction('Conflicting original session identities')
        originals[member['pid']] = member
    if sid in originals and originals[sid] != owner:
        raise OwnershipContradiction('Protected session identity differs from original evidence')
    originals[sid] = owner
    result = {'members': [], 'absent': [], 'pending': []}

    def verify_anchor():
        try:
            message = 'Protected session authority is unavailable'
            _require_same_member(owner, identity_for(owner), message)
            if os.getsid(sid) != sid or os.getpgid(sid) != sid:
                raise OwnershipContradiction(message)
            if psutil.Process(sid).status() in {
                    psutil.STATUS_STOPPED, psutil.STATUS_TRACING_STOP, psutil.STATUS_ZOMBIE, psutil.STATUS_DEAD}:
                raise OwnershipUnavailable('process_status', message)
            _require_same_member(owner, identity_for(owner), message)
        except (OSError, psutil.Error) as exc:
            raise OwnershipUnavailable('anchor', 'Protected session authority is unavailable') from exc

    def pending(member, reason):
        result['pending'].append({'identity': member, 'reason': reason})

    def disappearance(pid, member):
        # A failed getsid/getpgid is not independently verified process exit.
        try:
            current = identity_for(member)
        except psutil.ZombieProcess:
            pending(member, 'Original process has unreadable zombie metadata')
        except (psutil.NoSuchProcess, process_identity.ConfirmedProcessAbsence):
            if pid in originals:
                result['absent'].append(originals[pid])
        except ProcessLookupError:
            pending(member, 'Original identity query returned ESRCH without independent absence')
        except (PermissionError, psutil.AccessDenied) as exc:
            raise OwnershipUnavailable('session_member', 'Original session member is not fully observable') from exc
        else:
            _require_same_member(member, current, 'Original session member identity changed')
            pending(member, 'Original birth identity remains readable while topology is unavailable')

    verify_anchor()
    for pid in sorted(set(psutil.pids()) | originals.keys()):
        if pid <= 0:
            continue
        original = originals.get(pid)
        if original is None:
            # Do not inspect or adopt an unrelated process merely because its
            # PID appeared in the system enumeration.
            try:
                if os.getsid(pid) != sid:
                    continue
            except ProcessLookupError:
                continue
            except PermissionError as exc:
                raise OwnershipUnavailable('session_id', 'Session membership is not fully observable') from exc
        member = original
        try:
            current = identity_for(original or owner, pid)
            if original is not None:
                _require_same_member(original, current, 'Original session member identity changed')
            member = current
            if os.getsid(pid) != sid:
                raise OwnershipContradiction('Original session member escaped its owned session')
            pgid = os.getpgid(pid)
            process = psutil.Process(pid)
            status, ppid = process.status(), process.ppid()
            _require_same_member(member, identity_for(member), 'Session member identity changed during observation')
            if os.getsid(pid) != sid or os.getpgid(pid) != pgid:
                raise OwnershipUnavailable('session_topology', 'Session member topology changed during observation')
        except psutil.ZombieProcess:
            if member is None:
                raise OwnershipUnavailable('session_member', 'Session zombie identity cannot be verified')
            pending(member, 'Original process has unreadable zombie metadata')
        except (ProcessLookupError, psutil.NoSuchProcess):
            if member is None:
                continue
            disappearance(pid, member)
        except (PermissionError, psutil.AccessDenied) as exc:
            raise OwnershipUnavailable('session_member', 'Original session member is not fully observable') from exc
        else:
            result['members'].append({'identity': member, 'pgid': pgid,
                                      'status': status, 'ppid': ppid})
    verify_anchor()
    return result


def signal_session(owner, signum, *, include_leader=True, absence_grace=0, check_authority=None,
                   read_domain=None, send_group=None, anchor_ready_for_release=None):
    """Signal birth-verified groups in an explicitly owned session.

    A trusted sole foreground payload may exclude the protected leader group
    when draining its child subgroups. The caller must establish that exclusive
    topology before launching children; this option grants no new ownership.
    Managed callers keep an unreadable send in their ownership hold, observing
    only group absence. Historical callers retain the optional bounded grace.
    Return False when a refused anchor send resolves through receipt/drainage
    evidence instead; the caller must then use its normal verified RELEASE path.
    """
    sid = owner['pid']

    def read(check, observation):
        if read_domain is None:
            return observation()
        return read_domain(lambda: _session_read(check, observation))

    def live(member):
        if read_domain is None:
            return owner_alive(member)
        outcome = observe_owner(member)
        if outcome.status == OwnershipStatus.UNVERIFIABLE:
            raise OwnershipUnavailable(outcome.deciding_check, 'Session member ownership cannot be verified')
        return outcome.status == OwnershipStatus.VERIFIED

    def require_anchor():
        if not live(owner):
            if read_domain is not None:
                raise OwnershipContradiction('Group leader disappeared: session anchor loss confirmed')
            raise JobsError('Dedicated session ownership lost or unverified; no signal sent')
        if os.getsid(sid) != sid or os.getpgid(sid) != sid:
            raise OwnershipContradiction('Dedicated session ownership lost or unverified; no signal sent')

    def verify_owner():
        if check_authority is not None:
            check_authority()
        read('anchor_topology', require_anchor)

    def await_absence(pgid, first_failure=None):
        if read_domain is not None:
            def absent():
                # Do not enter check_authority while its domain hold is active.
                # The read domain verifies the worker and anchor across retries.
                require_anchor()
                if pgid == sid and anchor_ready_for_release is not None and anchor_ready_for_release():
                    return
                try:
                    present = group_exists(pgid)
                except JobsError as exc:
                    raise OwnershipUnavailable('session_group_absence', str(exc)) from exc
                if present:
                    raise OwnershipUnavailable('session_group_absence',
                                               'Session subgroup absence cannot be established')
            read_domain(lambda: _session_read('session_group_absence', absent),
                        first_failure=first_failure)
            return
        # Observation only: a reaping group can briefly be positive or denied.
        deadline = time.monotonic()+absence_grace
        while True:
            verify_owner()
            try:
                if not group_exists(pgid):
                    return
            except JobsError as exc:
                if not isinstance(exc.__cause__, PermissionError) or time.monotonic() >= deadline:
                    raise
            else:
                if time.monotonic() >= deadline:
                    raise JobsError('Session subgroup has no verified surviving member; no signal sent')
            time.sleep(min(0.05, max(0, deadline-time.monotonic())))

    def witness_exited(member):
        # owner_alive(False) also includes access denial and cannot prove exit.
        try:
            if identity_for(member) != member:
                return False
            return (psutil.Process(member['pid']).status() == psutil.STATUS_ZOMBIE
                    and identity_for(member) == member)
        except psutil.ZombieProcess:
            return False  # An unreadable zombie is not a birth-verified zombie.
        except (ProcessLookupError, psutil.NoSuchProcess):
            return True
        except (PermissionError, psutil.AccessDenied):
            return False

    def collect_groups():
        groups = {sid: [owner]}
        if read_domain is not None:
            require_anchor()
        for pid in group_members(sid, session=True):
            try:
                member = identity_for(owner, pid)
                pgid = os.getpgid(pid)
                if os.getsid(pid) != sid:
                    raise OwnershipContradiction('Session subgroup identity cannot be verified')
                groups.setdefault(pgid, []).append(member)
            except psutil.ZombieProcess as exc:
                raise OwnershipUnavailable('session_member', 'Session member evidence is unavailable') from exc
            except (ProcessLookupError, psutil.NoSuchProcess):
                continue
        return groups

    def witness(member, pgid):
        try:
            if not live(member):
                return False
            if os.getsid(member['pid']) != sid or os.getpgid(member['pid']) != pgid:
                raise OwnershipContradiction('Session subgroup identity cannot be verified')
            return live(member)
        except (ProcessLookupError, psutil.NoSuchProcess):
            return False

    def final_witness(member, pgid):
        # A suspended observation may have waited. Rebuild both the anchor
        # authority and the witness topology before addressing a numeric PGID.
        if read_domain is not None:
            require_anchor()
        return witness(member, pgid)

    verify_owner()
    groups = read('session_groups', collect_groups)
    for pgid in sorted(groups.keys() - {sid}) + ([sid] if include_leader else []):
        verify_owner()
        for member in groups[pgid]:
            if not read('session_member', lambda: witness(member, pgid)):
                continue
            verify_owner()
            if not read('session_member', lambda: final_witness(member, pgid)):
                continue
            # A current birth-verified member witnesses a leaderless group.
            # Numeric PGID alone never authorizes a signal.
            try:
                if send_group is None:
                    os.killpg(pgid, signum)
                elif not send_group(pgid, signum, lambda: _session_read(
                        'signal_witness', lambda: final_witness(member, pgid))):
                    continue
            except ProcessLookupError:
                continue
            except OSError as exc:
                if read_domain is not None:
                    # Delivery was refused or its outcome cannot be established.
                    # Never replay a send. Keep the original pipe while reading
                    # for confirmed absence, including a still-present subgroup.
                    failure = OwnershipUnavailable('session_send',
                                                   f'Session signal delivery is unverifiable: {exc}')
                    await_absence(pgid, first_failure=failure)
                    if pgid == sid:
                        return False
                else:
                    if (not isinstance(exc, PermissionError) or exc.errno != errno.EPERM
                            or absence_grace <= 0 or not witness_exited(member)):
                        raise
                    await_absence(pgid)
            break
        else:
            await_absence(pgid)



class GroupPresence(StrEnum):
    PRESENT = 'PRESENT'
    ABSENT = 'ABSENT'
    UNAVAILABLE = 'UNAVAILABLE'


@dataclass(frozen=True)
class GroupObservation:
    status: GroupPresence
    error: Exception | None = None


def observe_group(pgid):
    """A null signal is an observation; an unreadable group is never absent."""
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return GroupObservation(GroupPresence.ABSENT)
    except Exception as exc:
        return GroupObservation(GroupPresence.UNAVAILABLE, exc)
    return GroupObservation(GroupPresence.PRESENT)


def group_exists(pgid):
    """Compatibility projection of the complete group-presence observation."""
    observed = observe_group(pgid)
    if observed.status == GroupPresence.UNAVAILABLE:
        raise OwnershipUnavailable('group_absence', 'Process group absence cannot be verified') from observed.error
    return observed.status == GroupPresence.PRESENT


def observed_group_members(store, job, pids, *, process_factory=psutil.Process, identity_provider=identity):
    """Use the existing guardian lock and dedicated process group contract.

The live locked guardian owns surviving group children after the leader exits.
A live replacement with the original leader PID is never accepted.
"""
    group = job.get('group')
    if pids is None or not group or not owner_alive(job.get('worker')):
        return [], 'Managed membership unavailable'
    if not lock_held(store.root/'attempts'/job['attempt_id']/'worker.lock', strict=True):
        return [], 'Managed guardian lock unavailable'
    def read_identity(pid):
        return identity_for(group, pid) if identity_provider is identity else identity_provider(pid)

    try:
        if read_identity(group['pid']) != group:
            return [], 'Managed group leader identity changed'
    except (psutil.NoSuchProcess, ProcessLookupError):
        pass
    members = []
    session = job.get('env', {}).get('CMW_JOBS_OWN_SESSION') == '1'
    for pid in group_members(group['pid'], pids=pids, process_factory=process_factory, session=session):
        try:
            owner = read_identity(pid)
            boot_key = 'boot_session' if group.get('version') == 2 else 'boot'
            if (owner['host'] != group['host'] or owner.get(boot_key) != group[boot_key] or
                    os.getsid(pid) != group['pid'] or (not session and os.getpgid(pid) != group['pid'])):
                continue
            members.append({'identity': owner, 'pgid': os.getpgid(pid)})
        except (psutil.NoSuchProcess, ProcessLookupError):
            continue
    return members, ''
