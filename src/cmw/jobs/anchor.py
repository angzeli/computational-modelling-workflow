"""The payload anchor protocol: launch, GO/RELEASE, receipt and group observations.

`payload.sh` anchors a payload's process group. It starts the payload only
after GO, publishes the payload's exit code as a receipt, and then remains the
live group leader until RELEASE, so the group cannot be reused while
descendants drain. These primitives carry that protocol and nothing else: the
caller decides when each step is safe and owns every queue and hold decision.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import subprocess
import sys

from .ownership import OwnershipContradiction, OwnershipUnavailable, group_exists, group_members

PAYLOAD = Path(__file__).with_name('payload.sh')


def launch(receipt, stdout, stderr, argv, *, import_path, cwd, env, own_session=True):
    """Start the anchor as a group leader; it waits for GO.

    By default it also leads a new session. A PBS job's guardian keeps it in the
    job's own session instead, because PBS finds and kills a job by its session.
    """
    placement = {'start_new_session': True} if own_session else {'process_group': 0}
    # The pipe carries only GO/RELEASE, never computational output.
    return subprocess.Popen(['/bin/bash', str(PAYLOAD), sys.executable, import_path, str(receipt),
                             stdout, stderr, *argv],
                            stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                            cwd=cwd, env=env, close_fds=True, **placement)


def go(leader):
    """Start the payload; the caller has persisted the anchor's ownership."""
    _send(leader, b'GO\n')


def release(leader):
    """Let the anchor exit; the caller has verified its receipt and drainage."""
    _send(leader, b'RELEASE\n')


def _send(leader, instruction):
    leader.stdin.write(instruction)
    leader.stdin.flush()


def read_receipt(path):
    """Return the receipt and its digest, or None while none exists.

    A missing receipt differs from an unreadable one, on every Python version.
    """
    try:
        with path.open('rb') as handle:
            payload = handle.read(4097)
    except FileNotFoundError:
        return None
    return parse_receipt(payload)


def parse_receipt(payload):
    """The receipt in these bytes with its digest; a malformed one is a contradiction."""
    try:
        value = json.loads(payload)
        if len(payload) > 4096 or not isinstance(value, dict) or type(value.get('exit_code')) is not int:
            raise ValueError('invalid receipt')
    except (ValueError, UnicodeError) as exc:
        raise OwnershipContradiction('Payload receipt is malformed') from exc
    return value, hashlib.sha256(payload).hexdigest()


def members(pgid, *, session=False):
    """The live members of the anchor's group, or of its session."""
    return group_members(pgid, session=True) if session else group_members(pgid)


def drained(pgid, *, session=False):
    """Only the anchor itself remains."""
    return set(members(pgid, session=session)) == {pgid}


def absent(pgid, *, session=False):
    """The kernel shows no anchor group and, for a session, no member."""
    return not group_exists(pgid) and not (session and group_members(pgid, session=True))


def reap(leader, check, message):
    """Observe the anchor's exit for at most a quarter second.

    A pending exit is unavailable evidence; the caller retries the observation.
    """
    try:
        return leader.wait(timeout=.25)
    except subprocess.TimeoutExpired as exc:
        raise OwnershipUnavailable(check, message) from exc
