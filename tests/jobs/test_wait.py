"""`cmw jobs wait`: read-only polling with one exit code per outcome."""
from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from cmw.cli import main
from cmw.jobs import activity
from cmw.jobs import wait as waiting
from cmw.jobs.store import Store
from cmw.nodes.protocol import NodeError


class Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


def reader(*rows):
    """Return each row in turn; an exception instance is raised instead."""
    queue = list(rows)

    def read():
        row = queue.pop(0) if len(queue) > 1 else queue[0]
        if isinstance(row, BaseException):
            raise row
        return row
    return read


def row(status, attempt="a1"):
    return {"display_id": "J1.1", "attempt_id": attempt, "status": status}


class WaitLoopTests(unittest.TestCase):
    def run_wait(self, *rows, **options):
        clock, notices = Clock(), []
        result = waiting.wait(reader(*rows), monotonic=clock, sleep=clock.sleep, notice=notices.append,
                              **{"interval": 5.0, **options})
        return result, notices, clock.now

    def test_each_final_status_has_its_exit_code(self):
        for status, outcome, code in (("Done", "DONE", 0), ("Fail", "FAIL", 1),
                                      ("Cancelled", "CANCELLED", 3), ("Unknown", "UNKNOWN", 75)):
            result, _, _ = self.run_wait(row("Queue"), row("Run"), row(status))
            self.assertEqual((result["outcome"], result["exit_code"], result["polls"]), (outcome, code, 3))

    def test_held_job_is_waited_on_with_one_notice(self):
        result, notices, elapsed = self.run_wait(row("Hold"), row("Hold"), row("Queue"), row("Done"))
        self.assertEqual((result["exit_code"], len(notices), elapsed), (0, 1, 15.0))
        self.assertIn("Hold", notices[0])

    def test_timeout_takes_a_last_read_at_the_deadline(self):
        result, _, elapsed = self.run_wait(row("Run"), timeout=12.0)
        self.assertEqual((result["outcome"], result["exit_code"], elapsed, result["polls"]), ("TIMEOUT", 124, 12.0, 4))
        finished, _, _ = self.run_wait(row("Run"), row("Run"), row("Run"), row("Done"), timeout=12.0)
        self.assertEqual(finished["outcome"], "DONE")

    def test_attempt_changes_end_the_wait(self):
        expected, _, _ = self.run_wait(row("Run"), expected_attempt_id="other")
        changed, _, _ = self.run_wait(row("Run"), row("Run", attempt="a2"))
        self.assertEqual([r["outcome"] for r in (expected, changed)], ["ATTEMPT_CHANGED"] * 2)
        self.assertEqual({r["exit_code"] for r in (expected, changed)}, {2})

    def test_unreadable_polls_are_bounded(self):
        busy = waiting.Unavailable("database is locked")
        recovered, _, _ = self.run_wait(row("Run"), busy, busy, row("Done"))
        self.assertEqual((recovered["outcome"], recovered["unavailable_polls"]), ("DONE", 2))
        lost, _, _ = self.run_wait(row("Run"), busy, busy, busy)
        self.assertEqual((lost["outcome"], lost["exit_code"]), ("UNVERIFIABLE", 75))

    def test_interrupt_reports_130(self):
        result, _, _ = self.run_wait(row("Run"), KeyboardInterrupt())
        self.assertEqual((result["outcome"], result["exit_code"]), ("INTERRUPTED", 130))


class LocalWaitCliTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="cmw-wait-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.store = Store(self.root / "state")
        self.job = self.store.add(argv=["/unexecuted/opaque"], cwd=self.root, name="fixture",
                                  engine="Unsupported", hold=True)

    def invoke(self, *args, sleep=None):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err), patch.object(waiting.time, "sleep", sleep or (lambda _: None)):
            code = main(["jobs", "wait", *args, "--state", str(self.store.root)])
        return code, out.getvalue(), err.getvalue()

    def test_held_then_finished_job_reads_only(self):
        transaction = Store.transaction

        def finish_job(_seconds):
            with transaction(self.store) as con:
                current = self.store.get(con, self.job["id"])
                current.update(status="Done", order=None, finished_at=2.0, exit_code=0)
                self.store.save(con, current)

        with patch.object(activity, "project", side_effect=AssertionError("no projection")), \
             patch.object(Store, "snapshot", side_effect=AssertionError("no history projection")), \
             patch("psutil.process_iter", side_effect=AssertionError("no process discovery")), \
             patch.object(Store, "transaction", side_effect=AssertionError("no write")), \
             patch.object(os, "kill", side_effect=AssertionError("no signal")):
            code, text, err = self.invoke(self.job["display_id"], "--json", sleep=finish_job)
        payload = json.loads(text)
        self.assertEqual((code, payload["outcome"], payload["status"], payload["polls"]), (0, "DONE", "Done", 2))
        self.assertIn("on Hold", err)

    def test_missing_job_and_bad_options_exit_2(self):
        self.assertEqual(self.invoke("J9.1")[0], 2)
        code, _, err = self.invoke("J1.1", "--interval", "0.5")
        self.assertEqual(code, 2)
        self.assertIn("--interval must be at least 1", err)
        self.assertEqual(self.invoke("J1.1", "--timeout", "0")[0], 2)


class NodeWaitTests(unittest.TestCase):
    def backend(self, *statuses):
        rows = list(statuses)

        def call(operation, params):
            self.assertEqual((operation, params), ("lookup", {"id": "J1.1"}))
            status = rows.pop(0) if len(rows) > 1 else rows[0]
            if isinstance(status, BaseException):
                raise status
            return {"result": {"target": {"attempt_id": "a1"}, "job": {"display_id": "J1.1", "status": status}}}
        return SimpleNamespace(alias="n1", queue="default", poll_interval=30, call=call, close=lambda: None)

    def invoke(self, backend, *args):
        out = io.StringIO()
        with redirect_stdout(out), redirect_stderr(io.StringIO()), \
             patch("cmw.nodes.jobs_cli.connect", return_value=backend), \
             patch.object(waiting.time, "sleep", lambda _: None):
            code = main(["jobs", "--node", "n1", "wait", "J1.1", "--json", *args])
        return code, out.getvalue()

    def test_node_wait_uses_lookup_and_retries_an_unavailable_queue(self):
        busy = NodeError("QUEUE_UNAVAILABLE", "Owner queue temporarily unreadable; retry")
        code, text = self.invoke(self.backend("Run", busy, "Fail"))
        payload = json.loads(text)
        self.assertEqual((code, payload["outcome"], payload["node"], payload["unavailable_polls"]), (1, "FAIL", "n1", 1))

    def test_node_interval_cannot_undercut_the_poll_interval(self):
        code, text = self.invoke(self.backend("Run"), "--interval", "5")
        self.assertEqual(code, 2)
        self.assertIn("at least 30", text)


if __name__ == "__main__":
    unittest.main()
