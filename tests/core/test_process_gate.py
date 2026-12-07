"""Synthetic, calculation-free startup workload gate tests."""

from dataclasses import replace
import errno
import os
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import psutil

from cmw.core import process_identity
from cmw.core.process_gate import (
    ProcessGate, ProcessGateError, ProcessObservation,
    sample_processes, wait_for_release,
)


def record(pid, ppid=1, pgid=1, second=0, uid=501, executable="worker"):
    return ProcessObservation(uid, pid, ppid, pgid, 1_000_000 + second, "sleeping", executable)


def fake_process(pid, ppid=1, uid=501, executable="worker", status="sleeping"):
    process = MagicMock(pid=pid)
    process.uids.return_value = SimpleNamespace(real=uid, effective=uid)
    process.ppid.return_value = ppid
    process.status.return_value = status
    process.name.return_value = executable
    return process


class ProcessGateTests(unittest.TestCase):
    def gate(self, records, **kwargs):
        return ProcessGate(records, lambda p: p.executable == "target", uid=501, **kwargs)

    def test_snapshot_root_and_recursive_workers_not_shared_group(self):
        records = [record(10, executable="target"), record(11, 10),
                   record(12, 11), record(99)]
        gate = self.gate(records)
        self.assertEqual([p.pid for p in gate.initial], [10, 11, 12])

    def test_wait_ignores_future_independent_match(self):
        root, future = record(10, executable="target"), record(90, second=1, executable="target")
        gate = self.gate([root])
        samples = iter([[root, future], [future]])
        sleeps = []
        wait_for_release(gate, sampler=lambda: next(samples), sleep=sleeps.append)
        self.assertEqual(sleeps, [30])
        self.assertNotIn(future.identity, gate.members)

    def test_new_descendant_then_reparenting_remains_watched(self):
        root = record(10, executable="target")
        child = record(11, 10, second=1)
        gate = self.gate([root])
        self.assertEqual(len(gate.update([root, child])), 2)
        self.assertEqual([p.pid for p in gate.update([replace(child, ppid=1)])], [11])
        self.assertEqual(gate.update([]), ())

    def test_initial_orphan_match_and_user_boundary(self):
        gate = self.gate([record(10, executable="target"), record(11, uid=502, executable="target")])
        self.assertEqual([p.pid for p in gate.initial], [10])

    def test_dedicated_live_group_leader_but_not_reused_group(self):
        root = record(10, pgid=10, executable="target")
        helper = record(11, pgid=10, second=1)
        gate = self.gate([root, helper])
        self.assertEqual(len(gate.initial), 2)
        self.assertEqual(gate.update([record(10, pgid=10, second=2),
                                      record(12, pgid=10, second=2)]), ())

    def test_pid_reuse_does_not_seed_new_children(self):
        root = record(10, executable="target")
        gate = self.gate([root])
        self.assertEqual(gate.update([replace(root, started=record(10, second=1).started),
                                      record(11, 10, second=1)]), ())

    def test_child_older_than_parent_not_attached(self):
        gate = self.gate([record(10, second=2, executable="target"), record(11, 10)])
        self.assertEqual([p.pid for p in gate.initial], [10])

    def test_no_process_fails_closed_and_override(self):
        with self.assertRaises(ProcessGateError):
            self.gate([])
        gate = self.gate([], allow_empty=True)
        self.assertEqual(gate.update([record(10, executable="target")]), ())

    def test_zombie_is_exited(self):
        root = record(10, executable="target")
        gate = self.gate([root])
        self.assertEqual(gate.update([replace(root, state=psutil.STATUS_ZOMBIE)]), ())

    def test_sampling_error_never_releases(self):
        gate = self.gate([record(10, executable="target")])
        def denied():
            raise ProcessGateError("denied")
        with self.assertRaises(ProcessGateError):
            wait_for_release(gate, sampler=denied)

    def test_cancel_propagates_without_process_mutation(self):
        root = record(10, executable="target")
        gate = self.gate([root])
        def cancel(seconds):
            raise KeyboardInterrupt
        with self.assertRaises(KeyboardInterrupt):
            wait_for_release(gate, sampler=lambda: [root], sleep=cancel)
        self.assertEqual(gate.update([root]), (root,))

    def test_invalid_poll_and_compact_heartbeat(self):
        root = record(10, executable="target")
        gate = self.gate([root])
        for poll in (0, -1, float("nan"), float("inf")):
            with self.assertRaises(ValueError):
                wait_for_release(gate, poll_seconds=poll)
        samples = iter([[root], [root], []])
        events = []
        wait_for_release(gate, sampler=lambda: next(samples), sleep=lambda _: None,
                         clock=lambda: 0., observe=events.append)
        self.assertEqual(events, [(root,), ()])

    def sample(self, processes, evidence=lambda pid: (1_000_000, False), pgid=lambda pid: 10):
        with patch.object(psutil, "process_iter", return_value=processes), \
             patch.object(process_identity, "process_evidence", side_effect=evidence), \
             patch("cmw.core.process_gate.os.getpgid", side_effect=pgid), \
             patch("cmw.core.process_gate.os.getpid", return_value=10), \
             patch("cmw.core.process_gate.os.getuid", return_value=501):
            return sample_processes()

    def test_sampler_wraps_read_errors(self):
        errors = [psutil.AccessDenied(10), PermissionError(errno.EACCES, "denied"),
                  OSError(errno.EIO, "Inconsistent kernel process record")]
        for error in errors:
            with self.subTest(error=type(error).__name__):
                def evidence(pid):
                    raise error
                with self.assertRaisesRegex(ProcessGateError, "Process sampling failed") as caught:
                    self.sample([fake_process(10)], evidence=evidence)
                self.assertIs(caught.exception.__cause__, error)

    def test_sampler_binds_kernel_start_token_and_checks_observer(self):
        processes = [MagicMock(pid=0), fake_process(10, executable="/a path/worker")]
        self.assertEqual(self.sample(processes), (record(10, pgid=10, executable="/a path/worker"),))
        zombie = self.sample([fake_process(10)], evidence=lambda pid: (1_000_000, True))
        self.assertEqual(zombie[0].state, psutil.STATUS_ZOMBIE)
        self.assertFalse(zombie[0].running)

    def test_sampler_omits_processes_that_exit_or_change_identity(self):
        tokens = iter([1, 2])
        def evidence(pid):
            if pid == 11:
                raise process_identity.ConfirmedProcessAbsence(errno.ESRCH, "PID is absent")
            return (next(tokens), False) if pid == 12 else (1_000_000, False)
        gone = fake_process(13)
        gone.uids.side_effect = psutil.NoSuchProcess(13)
        processes = [fake_process(10), fake_process(11), fake_process(12), gone]
        self.assertEqual([p.pid for p in self.sample(processes, evidence=evidence)], [10])

    def test_sampler_rejects_missing_or_wrong_uid_observer(self):
        for processes in ([], [fake_process(11)], [fake_process(10, uid=502)]):
            with self.subTest(processes=[p.pid for p in processes]):
                with self.assertRaisesRegex(ProcessGateError, "does not contain this observer"):
                    self.sample(processes)

    @unittest.skipUnless(sys.platform == "darwin" or sys.platform.startswith("linux"), "native kernel")
    def test_live_census_contains_observer_with_its_kernel_identity(self):
        observer = [p for p in sample_processes() if p.pid == os.getpid()]
        self.assertEqual(len(observer), 1)
        self.assertEqual(observer[0].started, process_identity.capture()["start_token"])
        self.assertEqual(observer[0].uid, os.getuid())
        self.assertTrue(observer[0].running)

    def test_heartbeat_boundary_and_timer_reset(self):
        root = record(10, executable="target")
        gate = self.gate([root])
        now = 0
        events = []
        # Observe just before and exactly at successive 15-minute boundaries.
        times = iter([899, 900, 1799, 1800, 1801])
        def advance(seconds):
            nonlocal now
            now = next(times)
        wait_for_release(
            gate, sampler=lambda: [root] if now < 1801 else [],
            sleep=advance, clock=lambda: now,
            observe=lambda live: events.append((now, live)),
        )
        self.assertEqual(events, [(0, (root,)), (900, (root,)),
                                  (1800, (root,)), (1801, ())])


if __name__ == "__main__":
    unittest.main()
