"""Synthetic tests for advisory process-tree health monitoring."""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import psutil

from cmw.core.process_health import (
    FileMetric,
    HealthPolicy,
    HealthReport,
    HealthState,
    ProcessRecord,
    ProcessTreeSnapshot,
    assess_health,
    format_diagnostic,
    format_status_line,
    monitor_once,
    process_cpu_delta,
    process_tree_records,
    sample_files,
    sample_process_tree,
    snapshot_from_records,
)


def _record(
    pid: int,
    ppid: int,
    *,
    cpu_seconds: float,
    cpu_percent: float = 0.0,
    rss_bytes: int = 128 * 1024**2,
) -> ProcessRecord:
    return ProcessRecord(pid, ppid, cpu_percent, rss_bytes, cpu_seconds, "worker")


def _snapshot(timestamp: float, cpu_seconds: float) -> ProcessTreeSnapshot:
    return snapshot_from_records(
        10, [_record(10, 1, cpu_seconds=cpu_seconds)], timestamp=timestamp
    )


def _file(size: int, mtime_ns: int = 1) -> tuple[FileMetric, ...]:
    return (FileMetric("run.log", True, size, mtime_ns),)


class ProcessHealthTests(unittest.TestCase):
    def test_root_only_and_descendants_are_discovered(self) -> None:
        records = (
            _record(10, 1, cpu_seconds=1.0),
            _record(11, 10, cpu_seconds=2.0),
            _record(12, 11, cpu_seconds=3.0),
            _record(99, 1, cpu_seconds=100.0),
        )
        self.assertEqual([item.pid for item in process_tree_records(10, records)], [10, 11, 12])
        self.assertEqual([item.pid for item in process_tree_records(99, records)], [99])

    def test_descendant_turnover_preserves_non_negative_cpu_evidence(self) -> None:
        previous = snapshot_from_records(
            10,
            (_record(10, 1, cpu_seconds=5.0), _record(11, 10, cpu_seconds=100.0)),
            timestamp=100.0,
        )
        current = snapshot_from_records(
            10,
            (_record(10, 1, cpu_seconds=6.0), _record(12, 10, cpu_seconds=20.0)),
            timestamp=130.0,
        )
        self.assertEqual(process_cpu_delta(current, previous), 21.0)
        self.assertEqual(assess_health(current, previous).state, HealthState.ACTIVE)

    def test_aggregate_cpu_and_rss_include_all_descendants(self) -> None:
        snapshot = snapshot_from_records(
            10,
            (
                _record(10, 1, cpu_seconds=1.0, cpu_percent=3.0, rss_bytes=10),
                _record(11, 10, cpu_seconds=2.0, cpu_percent=90.0, rss_bytes=20),
            ),
            timestamp=1.0,
        )
        self.assertEqual(snapshot.cpu_percent, 93.0)
        self.assertEqual(snapshot.rss_bytes, 30)
        self.assertEqual(snapshot.cumulative_cpu_seconds, 3.0)

    def test_cpu_activity_is_active(self) -> None:
        result = assess_health(_snapshot(130.0, 20.0), _snapshot(100.0, 10.0))
        self.assertEqual(result.state, HealthState.ACTIVE)
        self.assertEqual(result.inactive_intervals, 0)

    def test_file_activity_is_active_when_cpu_is_quiet(self) -> None:
        result = assess_health(
            _snapshot(130.0, 10.1), _snapshot(100.0, 10.0), _file(150, 2), _file(100, 1)
        )
        self.assertEqual(result.state, HealthState.ACTIVE)
        self.assertTrue(result.file_activity)
        self.assertEqual(result.file_growth_bytes, 50)

    def test_missing_activity_file_is_explicit(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            metric = sample_files([Path(temporary) / "missing.out"])[0]
        self.assertFalse(metric.exists)
        self.assertEqual(metric.size_bytes, 0)

    def test_unavailable_sampling_is_unknown(self) -> None:
        with patch.object(psutil, "Process", side_effect=psutil.AccessDenied(10)):
            snapshot = sample_process_tree(10, timestamp=100.0)
        self.assertFalse(snapshot.sampling_available)
        self.assertTrue(snapshot.error)
        self.assertEqual(assess_health(snapshot, None).state, HealthState.UNKNOWN)

    def test_absent_root_is_sampled_but_not_alive(self) -> None:
        with patch.object(psutil, "Process", side_effect=psutil.NoSuchProcess(10)):
            snapshot = sample_process_tree(10, timestamp=100.0)
        self.assertEqual((snapshot.alive, snapshot.sampling_available, snapshot.processes),
                         (False, True, ()))

    def test_psutil_tree_fills_the_same_record_fields(self) -> None:
        def process(pid: int, ppid: int, *, user: float, system: float, rss: int,
                    started: float, cmdline: list[str], status: str = psutil.STATUS_SLEEPING) -> MagicMock:
            value = MagicMock(pid=pid)
            value.oneshot.return_value = nullcontext()
            value.status.return_value = status
            value.ppid.return_value = ppid
            value.cpu_times.return_value = SimpleNamespace(user=user, system=system)
            value.memory_info.return_value = SimpleNamespace(rss=rss)
            value.create_time.return_value = started
            value.cmdline.return_value = cmdline
            value.name.return_value = "named"
            return value

        root = process(10, 1, user=3.0, system=1.0, rss=2048, started=990.0, cmdline=["run", "-x"])
        child = process(11, 10, user=1.5, system=0.5, rss=1024, started=995.0, cmdline=[])
        denied = process(12, 11, user=0.0, system=0.0, rss=0, started=999.0, cmdline=["sub"])
        denied.cpu_times.side_effect = psutil.AccessDenied(12)
        zombie = process(13, 10, user=9.0, system=9.0, rss=0, started=999.0, cmdline=["z"],
                         status=psutil.STATUS_ZOMBIE)
        exited = process(14, 10, user=0.0, system=0.0, rss=0, started=999.0, cmdline=["x"])
        exited.ppid.side_effect = psutil.NoSuchProcess(14)
        root.children.return_value = [child, denied, zombie, exited]
        with patch.object(psutil, "Process", return_value=root), \
             patch("cmw.core.process_health.time.time", return_value=1000.0):
            snapshot = sample_process_tree(10, timestamp=100.0)
        self.assertEqual(snapshot, ProcessTreeSnapshot(10, 100.0, True, True, (
            ProcessRecord(10, 1, 40.0, 2048, 4.0, "run -x"),
            ProcessRecord(11, 10, 40.0, 1024, 2.0, "named"),
            ProcessRecord(12, 11, None, 0, None, "sub"),
        )))
        root.children.assert_called_once_with(recursive=True)

    @unittest.skipUnless(sys.platform == "darwin" or sys.platform.startswith("linux"), "live psutil")
    def test_live_sample_follows_this_process_and_its_child(self) -> None:
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        try:
            snapshot = sample_process_tree(os.getpid(), timestamp=time.time())
        finally:
            child.kill()
            child.wait()
        self.assertTrue(snapshot.alive and snapshot.sampling_available)
        records = {record.pid: record for record in snapshot.processes}
        self.assertEqual(snapshot.processes[0].pid, os.getpid())
        self.assertEqual(records[child.pid].ppid, os.getpid())
        self.assertGreater(records[os.getpid()].rss_bytes or 0, 0)
        self.assertIsNotNone(snapshot.cumulative_cpu_seconds)

    def test_missing_root_is_unknown_not_completion(self) -> None:
        current = snapshot_from_records(10, (), timestamp=130.0)
        result = assess_health(current, _snapshot(100.0, 10.0))
        self.assertEqual(result.state, HealthState.UNKNOWN)
        self.assertIn("workflow-specific validator", result.reason)

    def test_quiet_intervals_are_advisory_only(self) -> None:
        waiting = assess_health(_snapshot(130.0, 10.1), _snapshot(100.0, 10.0))
        stalled = assess_health(
            _snapshot(130.0, 10.1),
            _snapshot(100.0, 10.0),
            previous_inactive_intervals=2,
            policy=HealthPolicy(stalled_after_intervals=3),
        )
        self.assertEqual(waiting.state, HealthState.WAITING)
        self.assertEqual(stalled.state, HealthState.POSSIBLY_STALLED)
        self.assertIn("diagnostic only", stalled.reason)

    def test_health_vocabulary_cannot_claim_scientific_completion(self) -> None:
        values = {state.value for state in HealthState}
        self.assertTrue(values.isdisjoint({"SUCCESS", "COMPLETED", "CONVERGED", "VALID"}))

    def test_monitor_state_persists_with_injected_sampler_and_clock(self) -> None:
        samples = iter((100.0, 130.0))
        cpu = iter((10.0, 20.0))

        def sampler(root_pid: int, *, timestamp: float) -> ProcessTreeSnapshot:
            return snapshot_from_records(
                root_pid, [_record(root_pid, 1, cpu_seconds=next(cpu))], timestamp=timestamp
            )

        with tempfile.TemporaryDirectory() as temporary:
            state = Path(temporary) / "health.json"
            first = monitor_once(10, state, sampler=sampler, clock=lambda: next(samples))
            second = monitor_once(10, state, sampler=sampler, clock=lambda: next(samples))
            self.assertTrue(state.is_file())
        self.assertEqual(first.assessment.state, HealthState.UNKNOWN)
        self.assertEqual(second.assessment.state, HealthState.ACTIVE)

    def test_corrupt_persisted_state_fails_to_fresh_sample(self) -> None:
        def sampler(root_pid: int, *, timestamp: float) -> ProcessTreeSnapshot:
            return _snapshot(timestamp, 10.0)

        with tempfile.TemporaryDirectory() as temporary:
            state = Path(temporary) / "health.json"
            state.write_text("not json", encoding="utf-8")
            report = monitor_once(10, state, sampler=sampler, clock=lambda: 100.0)
        self.assertEqual(report.assessment.state, HealthState.UNKNOWN)

    def test_formatting_includes_evidence_and_scope(self) -> None:
        current = snapshot_from_records(
            10,
            [_record(10, 1, cpu_seconds=20.0, cpu_percent=91.0, rss_bytes=1024**3)],
            timestamp=130.0,
        )
        assessment = assess_health(current, _snapshot(100.0, 10.0))
        report = HealthReport(current, (), assessment)
        self.assertIn("CPU 91.0%", format_status_line(report))
        diagnostic = format_diagnostic(report)
        self.assertIn("Health: ACTIVE", diagnostic)
        self.assertIn("operational evidence only", diagnostic)

    def test_monitor_never_calls_process_termination(self) -> None:
        source = Path(__import__("cmw.core.process_health", fromlist=["x"]).__file__).read_text(
            encoding="utf-8"
        )
        self.assertNotIn("os.kill(", source)
        self.assertNotIn(".terminate(", source)


if __name__ == "__main__":
    unittest.main()
