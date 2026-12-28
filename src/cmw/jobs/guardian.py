"""The job-side guardian of a payload that PBS runs on a compute node (#81 S12).

The PBS job script starts it with one launch specification, which the node's
endpoint wrote before calling ``qsub``. It plays the local worker's part in the
`payload.sh` protocol (`anchor`), without any queue: it persists the ownership
evidence, gives GO, waits for the receipt and for the payload's group to drain,
and then gives RELEASE. It opens no queue store and takes no lock, because
neither works from a compute node (F09); files alone carry its evidence.

The evidence is created exclusively before GO, so of all processes that ever
run one specification only the first can start its payload. PBS may end the job
at any time. The guardian forwards PBS's TERM to the payload's group once and
leaves escalation to PBS.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import signal
import stat
import sys
import time

import psutil

from cmw.core.fsio import atomic_write_bytes, loads_strict

from . import anchor
from .ownership import OwnershipUnavailable, identity, is_unavailable

SCHEMA = 1
SPEC, EVIDENCE, RECEIPT = 'spec.json', 'guardian.json', 'payload-exit.json'
MAX_SPEC, MAX_EVIDENCE = 1024 * 1024, 64 * 1024
FIELDS = frozenset({'schema', 'attempt_id', 'submission', 'directory', 'argv', 'cwd', 'env', 'stdout', 'stderr'})
# A scheduler job ID is opaque; it is only kept from carrying whitespace or control bytes.
JOB_ID = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.@\[\]+-]{0,254}')
INTERVAL = .25
STARTED_AT = 'CMW_PBS_JOB_STARTED_AT'
REFUSED = 125  # Like `payload.sh`: the payload never started, or its outcome is unrecorded.


class GuardianRefusal(Exception):
    """This guardian must not start, or can no longer account for, the payload."""


def read_owned(path, limit):
    """A bounded read of the caller's own regular file, never through a symlink."""
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, 'rb') as handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o022:
            raise ValueError(f'{Path(path).name} is not a regular file that only its owner can write')
        payload = handle.read(limit + 1)
    if len(payload) > limit:
        raise ValueError(f'{Path(path).name} exceeds its bound')
    return payload


def _text(value):
    return isinstance(value, str) and '\0' not in value


def read_spec(path):
    path = Path(path)
    try:
        spec = loads_strict(read_owned(path, MAX_SPEC))
    except (OSError, ValueError, RecursionError) as exc:
        raise GuardianRefusal(f'The launch specification is unreadable: {exc}') from exc
    if (not isinstance(spec, dict) or set(spec) != FIELDS or type(spec['schema']) is not int
            or spec['schema'] != SCHEMA or type(spec['submission']) is not int or spec['submission'] < 1
            or not isinstance(spec['attempt_id'], str) or not re.fullmatch(r'[a-f0-9]{32}', spec['attempt_id'])
            or not isinstance(spec['argv'], list) or not spec['argv'] or not all(map(_text, spec['argv']))
            or not isinstance(spec['env'], dict) or not all(_text(item) for pair in spec['env'].items() for item in pair)
            or not all(_text(spec[key]) and spec[key].startswith('/') for key in ('directory', 'cwd', 'stdout', 'stderr'))):
        raise GuardianRefusal('The launch specification is malformed or of an unsupported version')
    if Path(spec['directory']) != path.parent:
        raise GuardianRefusal('The launch specification belongs to another directory')
    return spec


def _evidence(spec, job_id, leader):
    return {'schema': SCHEMA, 'attempt_id': spec['attempt_id'], 'submission': spec['submission'],
            'pbs_jobid': job_id, 'guardian': identity(), 'anchor': identity(leader.pid),
            'session': os.getsid(0), 'recorded_at': time.time()}


def job_started_at():
    """When this PBS job began, by this node's clock: the birth of its session's first process.

    The walltime counts from then. Python itself can take seconds to start from a
    network filesystem, so the guardian's own start would be too late a moment.
    """
    try:
        return psutil.Process(os.getsid(0)).create_time()
    except psutil.Error:
        return psutil.Process().create_time()


def _retry(observe):
    """Repeat an observation while its evidence is only unavailable; PBS bounds the job's life."""
    while True:
        try:
            return observe()
        except Exception as exc:
            if not is_unavailable(exc):
                raise
            time.sleep(INTERVAL)


def supervise(leader, receipt, terminated):
    """From GO to RELEASE; returns the payload's exit code once its group has drained."""
    forwarded = False
    while True:
        def observe():
            return anchor.read_receipt(receipt), set(anchor.members(leader.pid)) - {leader.pid}
        evidence, others = _retry(observe)
        if terminated() and not forwarded and others:
            # Before the payload exists only the anchor would get the signal, and it ignores one.
            os.killpg(leader.pid, signal.SIGTERM)
            forwarded = True
        if evidence is not None and not others:
            break
        if leader.poll() is not None:
            raise GuardianRefusal(f'The payload anchor exited {leader.returncode} without a completed receipt')
        time.sleep(INTERVAL)
    anchor.release(leader)
    if _retry(lambda: anchor.reap(leader, 'anchor.exit', 'Awaiting the anchor exit')) != 0:
        raise GuardianRefusal('The payload anchor did not acknowledge RELEASE')

    def absent():
        if not anchor.absent(leader.pid):
            raise OwnershipUnavailable('drainage', 'The payload group is still draining')
    _retry(absent)
    return evidence[0]['exit_code']


def run(spec_path):
    """Run one launch specification once; returns the payload's exit code."""
    terminations = []
    signal.signal(signal.SIGHUP, signal.SIG_IGN)
    signal.signal(signal.SIGTERM, lambda *_: terminations.append(True))
    spec = read_spec(spec_path)
    directory = Path(spec['directory'])
    job_id = os.environ.get('PBS_JOBID', '')
    if JOB_ID.fullmatch(job_id) is None:
        raise GuardianRefusal('PBS_JOBID is missing or malformed; this is not a PBS job')
    if os.path.lexists(directory / EVIDENCE) or os.path.lexists(directory / RECEIPT):
        raise GuardianRefusal('Another run of this submission already started; the payload is not started again')
    from .runtime import runtime_environment
    environment = runtime_environment({**spec['env'], 'CMW_JOBS_ATTEMPT_ID': spec['attempt_id'],
                                       STARTED_AT: f'{job_started_at():.3f}'})
    receipt = directory / RECEIPT
    leader = anchor.launch(receipt, spec['stdout'], spec['stderr'], spec['argv'],
                           import_path=runtime_environment()['PYTHONPATH'], cwd=spec['cwd'],
                           env=environment, own_session=False)
    try:
        payload = json.dumps(_evidence(spec, job_id, leader), sort_keys=True).encode() + b'\n'
        try:
            atomic_write_bytes(directory / EVIDENCE, payload, exclusive=True)
        except FileExistsError as exc:
            raise GuardianRefusal('Another run of this submission won the start; the payload is not started again') from exc
        if terminations:
            raise GuardianRefusal('PBS ended the job before its payload started')
        anchor.go(leader)
        return supervise(leader, receipt, lambda: bool(terminations))
    finally:
        # Before GO this makes the anchor exit without starting anything. After GO
        # the anchor keeps its group until PBS ends the job's session.
        leader.stdin.close()


def main(arguments=None):
    arguments = sys.argv[1:] if arguments is None else arguments
    if len(arguments) != 1:
        print('usage: python -m cmw.jobs.guardian SPEC', file=sys.stderr)
        return 64
    try:
        return run(arguments[0])
    except Exception as exc:  # noqa: BLE001 - every failure must reach the PBS error file, with one status.
        print(f'cmw-guardian: {type(exc).__name__}: {exc}', file=sys.stderr, flush=True)
        return REFUSED


if __name__ == '__main__':
    sys.exit(main())
