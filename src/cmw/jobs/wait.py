"""Block until one job ends, by reading its record; never starts, releases or reconciles.

Each poll is one read of the job record: ``lifecycle.read_job`` on the local
queue, or the node's ``lookup`` operation. Done is the execution outcome only,
never a statement of scientific validity.
"""
from __future__ import annotations

import json
import sys
import time

# Exit codes are part of the command's contract.
EXIT_CODES = {"DONE": 0, "FAIL": 1, "CANCELLED": 3, "UNKNOWN": 75, "UNVERIFIABLE": 75,
              "TIMEOUT": 124, "ATTEMPT_CHANGED": 2, "INTERRUPTED": 130}
_FINAL = {"Done": "DONE", "Fail": "FAIL", "Cancelled": "CANCELLED", "Unknown": "UNKNOWN"}
LOCAL_INTERVAL_SECONDS = 5.0  # The local status cadence (D11).
MIN_INTERVAL_SECONDS = 1.0
# Consecutive unreadable polls tolerated after the first read; the record is then unverifiable.
UNAVAILABLE_POLLS = 3


class Unavailable(Exception):
    """One poll could not read the record; a later poll may."""


def wait(read, *, timeout=None, interval=LOCAL_INTERVAL_SECONDS, expected_attempt_id=None,
         monotonic=None, sleep=None, notice=None):
    """Poll ``read()`` (returning a job row) until the job ends.

    Errors of the first read propagate, ``Unavailable`` included: there is no
    job to wait on yet. Later ``Unavailable`` reads are retried at the next
    interval, up to ``UNAVAILABLE_POLLS`` in a row. With a timeout, the last
    read is taken at the deadline.
    """
    monotonic, sleep = monotonic or time.monotonic, sleep or time.sleep
    started = monotonic()
    deadline = None if timeout is None else started + timeout
    job = read()
    attempt_id = job["attempt_id"]
    result = {"schema": 1, "job_id": job["display_id"], "attempt_id": attempt_id, "status": job["status"],
              "polls": 1, "unavailable_polls": 0}

    def finish(outcome, **extra):
        return {**result, **extra, "outcome": outcome, "exit_code": EXIT_CODES[outcome],
                "waited_seconds": round(monotonic() - started, 3)}

    if expected_attempt_id is not None and expected_attempt_id != attempt_id:
        return finish("ATTEMPT_CHANGED", expected_attempt_id=expected_attempt_id)
    held_noticed, unavailable = False, 0
    try:
        while True:
            if job is not None:
                if job["attempt_id"] != attempt_id:
                    return finish("ATTEMPT_CHANGED", observed_attempt_id=job["attempt_id"])
                result["status"] = job["status"]
                if job["status"] in _FINAL:
                    return finish(_FINAL[job["status"]])
                if job["status"] == "Hold" and not held_noticed and notice is not None:
                    notice(f"{job['display_id']} is on Hold; waiting continues until it is released and ends")
                    held_noticed = True
            now = monotonic()
            if deadline is not None and now >= deadline:
                return finish("TIMEOUT")
            sleep(interval if deadline is None else min(interval, deadline - now))
            result["polls"] += 1
            try:
                job, unavailable = read(), 0
            except Unavailable as exc:
                job = None
                result["unavailable_polls"] += 1
                unavailable += 1
                if unavailable >= UNAVAILABLE_POLLS:
                    return finish("UNVERIFIABLE", reason=str(exc))
    except KeyboardInterrupt:
        return finish("INTERRUPTED")


def text(result):
    from .cli import safe_text
    line = f"{result['job_id']}: {result['outcome']} (status {result['status']}) after {result['waited_seconds']:g} s"
    if result["outcome"] == "ATTEMPT_CHANGED":
        line += "; the job's attempt differs from the one being waited on"
    elif result["outcome"] == "UNVERIFIABLE":
        line += f"; the record could not be read: {result['reason']}"
    elif result["outcome"] == "UNKNOWN":
        line += "; inspect with `cmw jobs observe` before acting"
    return safe_text(line)


def _interval(args, floor, default):
    from .store import JobsError
    interval = default if args.interval is None else args.interval
    if not interval >= floor:
        raise JobsError(f"--interval must be at least {floor:g} s")
    if args.timeout is not None and not args.timeout > 0:
        raise JobsError("--timeout must be positive")
    return interval


def _run(read, args, interval, **labels):
    try:
        result = wait(read, timeout=args.timeout, interval=interval,
                      expected_attempt_id=args.expected_attempt_id,
                      notice=lambda message: print(message, file=sys.stderr))
    except Unavailable as exc:
        # Same shape as the Jobs CLI's other unverifiable observations.
        payload = {"status": "UNVERIFIABLE", "code": "QUEUE_UNAVAILABLE", "reason": str(exc), "exit_code": 75}
        from .cli import safe_text
        print(json.dumps(payload, ensure_ascii=True) if args.json else safe_text(f"UNVERIFIABLE: {exc}"))
        return 75
    result = {**result, **labels}
    print(json.dumps(result, indent=2, ensure_ascii=True, allow_nan=False) if args.json else text(result))
    return result["exit_code"]


def local(store, args):
    """Wait on a job in a local queue."""
    from .lifecycle import queue_read_unavailable, read_job
    from .store import JobsError

    def read():
        try:
            return read_job(store, args.job_id)[0]
        except (OSError, JobsError) as exc:
            if queue_read_unavailable(exc):
                raise Unavailable(str(exc)) from exc
            raise

    return _run(read, args, _interval(args, MIN_INTERVAL_SECONDS, LOCAL_INTERVAL_SECONDS))


def remote(backend, args):
    """Wait on a job in an enrolled node's queue through its ``lookup`` operation."""
    from cmw.nodes.protocol import NodeError

    def read():
        try:
            found = backend.call("lookup", {"id": args.job_id})["result"]
        except NodeError as exc:
            if exc.code == "QUEUE_UNAVAILABLE":
                raise Unavailable(str(exc)) from exc
            raise
        return {**found["job"], "attempt_id": found["target"]["attempt_id"]}

    interval = _interval(args, backend.poll_interval, backend.poll_interval)
    return _run(read, args, interval, node=backend.alias, queue=backend.queue)
