# Copyright (C) Huawei Technologies Co., Ltd. 2026. All rights reserved.
# SPDX-License-Identifier: MIT
"""Recovery-adjacent validation of state observations and execution descriptors."""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from tools import assumption_revalidation as assumption
from tools import execution_envelope as envelope
from tools import sqlite_recovery_admission as recovery
from tools import worktree_binding_recovery as worktree
from tools.rollback_control_store import SCHEMA_VERSION, SQLiteBarrierSessionStore


class RecoveryBoundaryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)

    def test_scope_fd_opens_only_requested_path_and_handles_invalid_paths(self) -> None:
        directory = self.root / "nested"
        directory.mkdir()
        (directory / "item").write_text("item", encoding="utf-8")
        root_fd = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY)
        self.addCleanup(os.close, root_fd)
        fd = envelope._open_scope_fd(root_fd, "nested/item")
        try:
            self.assertEqual((directory / "item").stat().st_ino, os.fstat(fd).st_ino)
            self.assertTrue(os.get_inheritable(fd))
        finally:
            os.close(fd)
        for path in ("", "../item"):
            with self.subTest(path=path), self.assertRaisesRegex(RuntimeError, "unsafe"):
                envelope._open_scope_fd(root_fd, path)
        with self.assertRaisesRegex(RuntimeError, "non-directory"):
            envelope._open_scope_fd(root_fd, "nested/item/child")
        with self.assertRaises(FileNotFoundError):
            envelope._open_scope_fd(root_fd, "nested/missing")

    def test_helper_binds_network_and_scoped_descriptors_without_running_bwrap(self) -> None:
        (self.root / "scope").mkdir()
        (self.root / "scope/item").write_text("content", encoding="utf-8")
        payload = {
            "command": ["bwrap"],
            "specification": {
                "root": str(self.root),
                "network": True,
                "mounts": [
                    {"relative": "scope/item", "mode": "--ro-bind", "destination": "/item"},
                    {
                        "source": str(self.root.parent),
                        "relative": "ignored",
                        "mode": "--bind",
                        "destination": "/other",
                    },
                ],
            },
        }
        argv = ["helper", str(self.root), json.dumps(payload), "--", "echo", "ready"]
        with (
            patch.object(sys, "argv", argv),
            patch.object(shutil, "which", return_value="/usr/bin/bwrap"),
            patch.object(os, "execvpe", side_effect=RuntimeError("captured")) as execute,
            self.assertRaisesRegex(RuntimeError, "captured"),
        ):
            envelope._run_sandbox_helper()
        command = execute.call_args.args[1]
        self.assertIn("--ro-bind-fd", command)
        self.assertIn("--bind-fd", command)
        self.assertEqual(["--", "echo", "ready"], command[-3:])

    def test_helper_rejects_bad_invocation_and_missing_sandbox(self) -> None:
        with (
            patch.object(sys, "argv", ["helper"]),
            self.assertRaisesRegex(RuntimeError, "arguments are invalid"),
        ):
            envelope._run_sandbox_helper()
        payload = {"command": ["bwrap"], "specification": {"root": str(self.root), "mounts": []}}
        with (
            patch.object(
                sys, "argv", ["helper", str(self.root), json.dumps(payload), "--"]
            ),
            patch.object(shutil, "which", return_value=None),
            self.assertRaisesRegex(RuntimeError, "requires bubblewrap"),
        ):
            envelope._run_sandbox_helper()

    def test_observation_requires_safe_bounded_existing_file(self) -> None:
        (self.root / "ok").write_text("state", encoding="utf-8")
        self.assertTrue(assumption._file_digest(self.root, "ok").startswith("sha256:"))
        with self.assertRaisesRegex(RuntimeError, "unsafe"):
            assumption._file_digest(self.root, "../escape")
        with self.assertRaisesRegex(RuntimeError, "unavailable"):
            assumption._file_digest(self.root, "missing")
        (self.root / "large").write_bytes(b"x" * (1024 * 1024 + 1))
        with self.assertRaisesRegex(RuntimeError, "bounded regular"):
            assumption._file_digest(self.root, "large")
        with self.assertRaisesRegex(RuntimeError, "bounded regular"):
            assumption._file_digest(self.root, ".")

    def test_assumption_history_rejects_unlinked_or_unchanged_followups(self) -> None:
        old = assumption._record("declare", "base", "base", True, {"head": "a" * 40}, 1, "")
        unchanged = assumption._record(
            "revalidate", "base", "base", True, {"head": "a" * 40}, 2, old["digest"]
        )
        with self.assertRaisesRegex(ValueError, "changed binding"):
            assumption.records({"assumption_revalidation": [old, unchanged]})
        unlinked = assumption._record(
            "dispose", "base", "base", True, {"head": "a" * 40}, 2, "", "done"
        )
        with self.assertRaisesRegex(ValueError, "not linked"):
            assumption.records({"assumption_revalidation": [old, unlinked]})
        self.assertIsNotNone(
            assumption.metadata_error({"assumption_revalidation": [old, unlinked]})
        )

    def test_control_admission_rejects_unreleased_session_and_barrier(self) -> None:
        database = self.root / "control.sqlite"
        with sqlite3.connect(database) as connection:
            connection.executescript(
                "CREATE TABLE control_meta(key TEXT PRIMARY KEY,value TEXT);"
                "CREATE TABLE barrier(status TEXT);"
                "CREATE TABLE barrier_session_intent(outcome TEXT);"
                "CREATE TABLE authority_effect_intent(outcome TEXT);"
            )
            connection.executemany(
                "INSERT INTO control_meta VALUES(?,?)",
                [("project_id", "project"), ("schema_version", str(SCHEMA_VERSION))],
            )
            with (
                patch.object(
                    SQLiteBarrierSessionStore, "observe_connection", return_value=None
                ),
                self.assertRaisesRegex(recovery.RecoveryAdmissionError, "uniquely released"),
            ):
                recovery._validate_control(connection, "project")
            connection.execute("INSERT INTO barrier VALUES(?)", ("held",))
            with patch.object(SQLiteBarrierSessionStore, "observe_connection") as observe:
                observe.return_value.status = "released"
                with self.assertRaisesRegex(recovery.RecoveryAdmissionError, "unresolved barrier"):
                    recovery._validate_control(connection, "project")

    def test_artifact_links_and_unreadable_inputs_are_rejected(self) -> None:
        original = self.root / "original"
        original.write_text("content", encoding="utf-8")
        alias = self.root / "alias"
        alias.symlink_to(original)
        with self.assertRaisesRegex(recovery.RecoveryAdmissionError, "regular file"):
            recovery._identity(alias)
        os.link(original, self.root / "hardlink")
        with self.assertRaisesRegex(recovery.RecoveryAdmissionError, "singly linked"):
            recovery._identity(original)
        with self.assertRaisesRegex(recovery.RecoveryAdmissionError, "cannot be hashed"):
            recovery._digest(alias)

    def test_invalid_sqlite_control_is_reported_as_admission_failure(self) -> None:
        malformed = self.root / "malformed.sqlite"
        malformed.write_text("not a database", encoding="utf-8")
        with self.assertRaisesRegex(recovery.RecoveryAdmissionError, "schema is unavailable"):
            recovery._read_control(malformed, "project")

    def test_assumption_bindings_reject_unavailable_and_escaping_sources(self) -> None:
        projects = self.root / "projects"
        projects.mkdir()
        with self.assertRaisesRegex(RuntimeError, "safely bound"):
            assumption._worktree(projects, {"worktree_key": "../outside"})
        with self.assertRaisesRegex(RuntimeError, "unavailable"):
            assumption._worktree(projects, {"worktree_key": "missing"})
        (projects / "alias").symlink_to(self.root, target_is_directory=True)
        with self.assertRaisesRegex(RuntimeError, "unavailable"):
            assumption._worktree(projects, {"worktree_key": "alias"})
        with self.assertRaisesRegex(RuntimeError, "Git HEAD"):
            assumption._git_head(projects)
        with self.assertRaisesRegex(RuntimeError, "invalid"):
            assumption._dependency([], "not-an-ar")
        with self.assertRaisesRegex(RuntimeError, "unavailable"):
            assumption._dependency([], "AR-0001")
        with self.assertRaisesRegex(RuntimeError, "does not accept"):
            assumption._binding(self.root, projects, {}, [], "base", "extra")
        with self.assertRaisesRegex(RuntimeError, "kind is invalid"):
            assumption._binding(self.root, projects, {}, [], "unknown", "")

    def test_assumption_record_rejects_malformed_identity_and_bindings(self) -> None:
        values = ("unknown", "bad id", "unknown-kind", 1, 0, "bad-digest")
        for index, value in enumerate(values):
            arguments: list[object] = ["declare", "base", "base", True, {}, 1, ""]
            arguments[(0, 1, 2, 3, 5, 6)[index]] = value
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "identity"):
                assumption._record(*arguments)  # type: ignore[arg-type]
        invalid: tuple[tuple[str, dict[str, object]], ...] = (
            ("base", {}),
            ("dependency", {"task": "bad", "task_revision": 1}),
            ("observation", {"ref": "../bad", "digest": "bad"}),
            ("other", {}),
        )
        for kind, binding in invalid:
            with self.subTest(kind=kind), self.assertRaises(ValueError):
                assumption._validate_binding(kind, binding)

    def test_assumption_owner_and_followup_fences(self) -> None:
        meta = {"id": "AR-0001", "owner": "worker", "status": "in_progress", "task_revision": 3}
        args = argparse.Namespace(
            task="AR-0001",
            owner="worker",
            expected_revision=3,
            assumption_action="revalidate",
            kind=None,
            reference=None,
        )
        assumption._require_fenced_owner(args, meta)
        for field, value, message in (
            ("task", "AR-0002", "does not match"),
            ("owner", "other", "owned by"),
            ("expected_revision", 2, "stale revision"),
        ):
            bad = argparse.Namespace(**{**vars(args), field: value})
            with self.subTest(field=field), self.assertRaisesRegex(RuntimeError, message):
                assumption._require_fenced_owner(bad, meta)
        with self.assertRaisesRegex(RuntimeError, "active task"):
            assumption._require_fenced_owner(args, {**meta, "status": "open"})
        with self.assertRaisesRegex(RuntimeError, "declared before"):
            assumption._followup_identity(args, None)
        for old in (
            {"material": True, "kind": "base", "action": "dispose"},
            {"material": True, "kind": "base", "action": "declare"},
        ):
            changed = argparse.Namespace(**{**vars(args), "reference": "extra"})
            with self.assertRaises(RuntimeError):
                assumption._followup_identity(changed, old)

    def test_checkpoint_continuity_rejects_invalid_and_divergent_candidates(self) -> None:
        fake = SimpleNamespace(re=re)
        worktree.require_latest_checkpoint(fake, self.root, {})
        with self.assertRaisesRegex(RuntimeError, "invalid latest"):
            worktree.require_latest_checkpoint(fake, self.root, {"checkpoint_commit": "bad"})
        with patch.object(worktree, "git", return_value=SimpleNamespace(returncode=1)):
            with self.assertRaisesRegex(RuntimeError, "latest task checkpoint"):
                worktree.require_latest_checkpoint(fake, self.root, {"checkpoint_commit": "a" * 40})
            with self.assertRaisesRegex(RuntimeError, "unavailable"):
                worktree.require_checkpoint_ancestry(
                    fake, self.root, self.root, {"checkpoint_commit": "a" * 40}
                )
        with self.assertRaisesRegex(RuntimeError, "durable task checkpoint"):
            worktree.require_checkpoint_ancestry(fake, self.root, self.root, {})
        with (
            patch.object(
                worktree,
                "git",
                side_effect=[SimpleNamespace(returncode=0), SimpleNamespace(returncode=1)],
            ),
            self.assertRaisesRegex(RuntimeError, "must descend"),
        ):
            worktree.require_checkpoint_ancestry(
                fake, self.root, self.root, {"checkpoint_commit": "a" * 40}
            )


if __name__ == "__main__":
    unittest.main()
