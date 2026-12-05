from __future__ import annotations

import json
import os
import socket
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from cmw.core import locks, process_identity
from cmw.core.locks import LockState, acquire_lock, inspect_lock, release_lock


def _rewrite_identity(path: Path, **changes: object) -> None:
    data = json.loads(path.read_text(encoding="utf-8"))
    data["identity"].update(changes)
    path.write_text(json.dumps(data), encoding="utf-8")


def _stale_lock(path: Path, job_id: str = "stale") -> locks.LockOwner:
    """A schema 2 lock whose recorded PID now belongs to another process."""

    owner = acquire_lock(path, job_id=job_id)
    _rewrite_identity(path, start_token=owner.identity["start_token"] + 1)
    return owner


def _schema_one(path: Path, pid: int) -> None:
    path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "token": "old",
                "hostname": socket.gethostname(),
                "pid": pid,
                "job_id": "old",
                "created_at": "2026-01-01T00:00:00+00:00",
            }
        ),
        encoding="utf-8",
    )


class LockTests(unittest.TestCase):
    def _interleave_guarded_mutations(self, first, second):
        import fcntl

        inspected = threading.Event()
        contending = threading.Event()
        original_inspect, original_flock = locks.inspect_lock, fcntl.flock
        results = {}

        def inspect(path, **kwargs):
            result = original_inspect(path, **kwargs)
            if threading.current_thread().name == "first":
                inspected.set()
                if not contending.wait(3):
                    raise AssertionError("Second actor never attempted the mutation guard")
            return result

        def flock(fd, operation):
            if threading.current_thread().name == "second" and operation == fcntl.LOCK_EX:
                contending.set()
            return original_flock(fd, operation)

        def run(name, operation):
            try:
                if name == "second" and not inspected.wait(3):
                    raise AssertionError("First actor never inspected ownership")
                results[name] = operation()
            except Exception as exc:
                results[name] = exc

        with patch.object(locks, "inspect_lock", side_effect=inspect), patch.object(fcntl, "flock", side_effect=flock):
            threads = [threading.Thread(target=run, args=(name, operation), name=name)
                       for name, operation in (("first", first), ("second", second))]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(5)
                self.assertFalse(thread.is_alive(), "Bounded lock contender did not finish")
        return results

    def test_competing_stale_replacers_preserve_exactly_one_successor(self) -> None:
        for iteration in range(20):
            with self.subTest(iteration=iteration), tempfile.TemporaryDirectory() as temporary:
                path = Path(temporary) / "job.lock"
                stale = _stale_lock(path)
                results = self._interleave_guarded_mutations(
                    lambda: acquire_lock(path, job_id="winner", replace_stale=True),
                    lambda: acquire_lock(path, job_id="loser", replace_stale=True),
                )
                winner = results["first"]
                self.assertIsInstance(winner, locks.LockOwner)
                self.assertIsInstance(results["second"], RuntimeError)
                self.assertIn("ACTIVE_LOCAL", str(results["second"]))
                self.assertEqual(inspect_lock(path).owner, winner)
                self.assertNotEqual(winner.token, stale.token)
                self.assertFalse(release_lock(path, token=stale.token))
                self.assertEqual(inspect_lock(path).owner, winner)
                self.assertTrue(release_lock(path, token=winner.token))

    def test_delayed_release_cannot_unlink_replacement(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "job.lock"
            stale = _stale_lock(path)
            results = self._interleave_guarded_mutations(
                lambda: release_lock(path, token=stale.token),
                lambda: acquire_lock(path, job_id="successor", replace_stale=True),
            )
            self.assertIs(results["first"], True)
            self.assertIsInstance(results["second"], locks.LockOwner)
            self.assertEqual(inspect_lock(path).owner, results["second"])

    def test_normal_simultaneous_acquisition_grants_one_owner(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "job.lock"
            ready = threading.Barrier(2)

            def contend(number):
                ready.wait(timeout=3)
                try:
                    return acquire_lock(path, job_id=str(number))
                except RuntimeError:
                    return None

            with ThreadPoolExecutor(max_workers=2) as pool:
                results = list(pool.map(contend, (1, 2)))
            winners = [result for result in results if result is not None]
            self.assertEqual(len(winners), 1)
            self.assertEqual(inspect_lock(path).owner, winners[0])

    def test_release_missing_parent_does_not_create_it(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "missing" / "job.lock"
            self.assertFalse(release_lock(path, token="missing"))
            self.assertFalse(path.parent.exists())

    def test_active_owner_prevents_second_mutation(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "job.lock"
            owner = acquire_lock(path, job_id="test", owner_pid=os.getpid())
            self.assertEqual(inspect_lock(path).state, LockState.ACTIVE_LOCAL)
            with self.assertRaisesRegex(RuntimeError, "ACTIVE_LOCAL"):
                acquire_lock(path, job_id="other")
            self.assertFalse(release_lock(path, token="wrong"))
            self.assertTrue(release_lock(path, token=owner.token))

    def test_stale_local_lock_is_diagnosed_and_requires_explicit_replacement(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "job.lock"
            _schema_one(path, 999_999_999)
            self.assertEqual(inspect_lock(path).state, LockState.STALE_LOCAL)
            with self.assertRaisesRegex(RuntimeError, "STALE_LOCAL"):
                acquire_lock(path, job_id="new")
            owner = acquire_lock(path, job_id="new", replace_stale=True)
            self.assertTrue(release_lock(path, token=owner.token))

    def test_schema_one_lock_keeps_the_pid_and_host_check(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "job.lock"
            _schema_one(path, os.getpid())
            with patch.object(process_identity, "observe", side_effect=AssertionError("no identity")):
                inspection = inspect_lock(path)
            self.assertEqual((inspection.state, inspection.owner.identity), (LockState.ACTIVE_LOCAL, None))
            with self.assertRaisesRegex(RuntimeError, "ACTIVE_LOCAL"):
                acquire_lock(path, job_id="new", replace_stale=True)
            with patch.object(locks.os, "kill", side_effect=PermissionError):
                self.assertEqual(inspect_lock(path).state, LockState.UNCERTAIN)

    def test_new_locks_record_the_kernel_identity_of_their_owner(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "job.lock"
            owner = acquire_lock(path, job_id="test", owner_pid=os.getpid())
            stored = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(stored["schema_version"], 2)
            self.assertEqual(stored["identity"], process_identity.capture(os.getpid()))
            self.assertEqual(stored["identity"], owner.identity)
            self.assertEqual(inspect_lock(path).state, LockState.ACTIVE_LOCAL)

    def test_pid_reuse_or_reboot_proves_a_schema_two_owner_gone(self) -> None:
        for name, changes in (("start_token", lambda owner: {"start_token": owner.identity["start_token"] + 1}),
                              ("boot_session", lambda owner: {"boot_session": "041ec104-f68b-4e22-82ba-c630db0a7b17"})):
            with self.subTest(check=name), tempfile.TemporaryDirectory() as temporary:
                path = Path(temporary) / "job.lock"
                owner = acquire_lock(path, job_id="stale")
                _rewrite_identity(path, **changes(owner))
                # The PID itself is live: a bare PID probe would call this owner active.
                inspection = inspect_lock(path)
                self.assertEqual(inspection.state, LockState.STALE_LOCAL)
                successor = acquire_lock(path, job_id="new", replace_stale=True)
                self.assertNotEqual(successor.token, owner.token)

    def test_unverifiable_schema_two_owner_fails_closed(self) -> None:
        unverifiable = process_identity.IdentityObservation(
            process_identity.IdentityStatus.UNVERIFIABLE, "start_token", 2, None,
            {"start_token": {"reason": "PermissionError"}})
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "job.lock"
            acquire_lock(path, job_id="held")
            with patch.object(process_identity, "observe", return_value=unverifiable):
                inspection = inspect_lock(path)
                self.assertEqual(inspection.state, LockState.UNCERTAIN)
                self.assertIn("PermissionError", inspection.reason)
                with self.assertRaisesRegex(RuntimeError, "UNCERTAIN"):
                    acquire_lock(path, job_id="new", replace_stale=True)
            data = json.loads(path.read_text(encoding="utf-8"))
            identity = data["identity"]
            for value in ({**data, "identity": {**identity, "pid": os.getpid() + 1}},
                          {**data, "identity": {**identity, "version": 1}},
                          {**data, "identity": {**identity, "host": "remote-host"}},
                          {**data, "identity": None}, {**data, "schema_version": 3}):
                with self.subTest(value=value):
                    path.write_text(json.dumps(value), encoding="utf-8")
                    self.assertEqual(inspect_lock(path).state, LockState.UNCERTAIN)

    def test_unidentifiable_owner_is_refused(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "job.lock"
            with self.assertRaisesRegex(RuntimeError, "cannot be identified"):
                acquire_lock(path, job_id="gone", owner_pid=999_999_999)
            self.assertFalse(path.exists())

    def test_remote_and_unreadable_ownership_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "job.lock"
            path.write_text("not-json", encoding="utf-8")
            self.assertEqual(inspect_lock(path).state, LockState.UNCERTAIN)
            with self.assertRaisesRegex(RuntimeError, "UNCERTAIN"):
                acquire_lock(path, job_id="new", replace_stale=True)
            with self.assertRaisesRegex(RuntimeError, "UNCERTAIN"):
                acquire_lock(path, job_id="new")
            path.write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "token": "remote",
                        "hostname": "remote-host",
                        "pid": 1,
                        "job_id": "remote",
                        "created_at": "2026-01-01T00:00:00+00:00",
                    }
                ),
                encoding="utf-8",
            )
            self.assertEqual(inspect_lock(path).state, LockState.UNCERTAIN)
            with self.assertRaisesRegex(RuntimeError, "UNCERTAIN"):
                acquire_lock(path, job_id="new", replace_stale=True)


if __name__ == "__main__":
    unittest.main()
