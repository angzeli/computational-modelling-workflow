"""Shared ``lock inspect|acquire|release`` subcommands for the shell bridges."""

from __future__ import annotations

import argparse
import os
from pathlib import Path

from cmw.cli_output import print_json

from .locks import acquire_lock, inspect_lock, release_lock

LOCK_UNAVAILABLE_EXIT = 5


def _lock(args: argparse.Namespace) -> int:
    path = Path(args.lock)
    if args.lock_action == "inspect":
        result = inspect_lock(path)
        print_json({"state": result.state.value, "reason": result.reason, "owner": result.owner.__dict__ if result.owner else None})
        return 0
    if args.lock_action == "acquire":
        try:
            owner = acquire_lock(
                path, job_id=args.job_id, owner_pid=args.owner_pid, replace_stale=args.replace_stale
            )
        except RuntimeError as exc:
            print_json({"acquired": False, "reason": str(exc)})
            return LOCK_UNAVAILABLE_EXIT
        print_json({"acquired": True, "owner": owner.__dict__})
        return 0
    released = release_lock(path, token=args.token)
    print_json({"released": released})
    return 0 if released else LOCK_UNAVAILABLE_EXIT


def add_lock_commands(
    sub: argparse._SubParsersAction, *, require_job_id: bool = False
) -> None:
    """Register ``lock`` with inspection, stale replacement and exit 5 on contention."""

    lock = sub.add_parser("lock")
    lock_sub = lock.add_subparsers(dest="lock_action", required=True)
    inspect = lock_sub.add_parser("inspect")
    inspect.add_argument("--lock", required=True)
    inspect.set_defaults(handler=_lock)
    acquire = lock_sub.add_parser("acquire")
    acquire.add_argument("--lock", required=True)
    if require_job_id:
        acquire.add_argument("--job-id", required=True)
    else:
        acquire.add_argument("--job-id", default="")
    acquire.add_argument("--owner-pid", type=int, default=os.getpid())
    acquire.add_argument("--replace-stale", action="store_true")
    acquire.set_defaults(handler=_lock)
    release = lock_sub.add_parser("release")
    release.add_argument("--lock", required=True)
    release.add_argument("--token", required=True)
    release.set_defaults(handler=_lock)


__all__ = ["LOCK_UNAVAILABLE_EXIT", "add_lock_commands"]
