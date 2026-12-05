"""Provenance Git queries are bounded and ignore user Git configuration."""
from __future__ import annotations

import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from cmw.core import provenance
from cmw.core.provenance import git_state

UNAVAILABLE = {"available": False, "commit": None, "tracked_worktree_dirty": None}


def _git(repository: Path, *arguments: str) -> str:
    return subprocess.run(
        ("git", "-c", "user.name=cmw", "-c", "user.email=cmw@example.invalid", *arguments),
        cwd=repository, check=True, capture_output=True, text=True,
    ).stdout.strip()


class ProvenanceGitTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory(prefix="cmw-provenance-git-")
        self.addCleanup(self.temporary.cleanup)
        self.repository = Path(self.temporary.name).resolve() / "repository"
        self.repository.mkdir()
        _git(self.repository, "init", "-q")
        (self.repository / "tracked.txt").write_text("one\n", encoding="utf-8")
        _git(self.repository, "add", "tracked.txt")
        _git(self.repository, "commit", "-q", "-m", "fixture")

    def test_reports_commit_and_tracked_dirty_state(self) -> None:
        state = git_state(self.repository)
        self.assertEqual(state["commit"], _git(self.repository, "rev-parse", "HEAD"))
        self.assertFalse(state["tracked_worktree_dirty"])
        (self.repository / "tracked.txt").write_text("two\n", encoding="utf-8")
        self.assertTrue(git_state(self.repository)["tracked_worktree_dirty"])

    def test_repository_fsmonitor_hook_is_not_executed(self) -> None:
        marker = self.repository.parent / "fsmonitor-ran"
        hook = self.repository.parent / "fsmonitor-hook"
        hook.write_text(f"#!/bin/sh\ntouch '{marker}'\n", encoding="utf-8")
        hook.chmod(0o755)
        _git(self.repository, "config", "core.fsmonitor", str(hook))
        self.assertTrue(git_state(self.repository)["available"])
        self.assertFalse(marker.exists())

    def test_timeout_reports_unavailable(self) -> None:
        with patch.object(
            provenance.subprocess, "run", side_effect=subprocess.TimeoutExpired("git", 3)
        ):
            self.assertEqual(git_state(self.repository), UNAVAILABLE)

    def test_queries_are_bounded_and_isolated_from_user_configuration(self) -> None:
        calls = []

        def record(command, **kwargs):
            calls.append((command, kwargs))
            return subprocess.CompletedProcess(command, 0, stdout=b"value\n", stderr=b"")

        with patch.dict(os.environ, {"GIT_DIR": "/elsewhere", "GIT_CONFIG_GLOBAL": "/user/config"}):
            with patch.object(provenance.subprocess, "run", side_effect=record):
                git_state(self.repository)
        self.assertEqual(len(calls), 3)
        for command, kwargs in calls:
            self.assertEqual(kwargs["timeout"], 3)
            self.assertIs(kwargs["stdin"], subprocess.DEVNULL)
            self.assertNotIn("GIT_DIR", kwargs["env"])
            self.assertEqual(kwargs["env"]["GIT_CONFIG_GLOBAL"], os.devnull)
            self.assertEqual(kwargs["env"]["GIT_CONFIG_NOSYSTEM"], "1")
            self.assertIn("--no-optional-locks", command)
            self.assertIn("core.fsmonitor=false", command)
            self.assertIn("core.hooksPath=" + os.devnull, command)


if __name__ == "__main__":
    unittest.main()
