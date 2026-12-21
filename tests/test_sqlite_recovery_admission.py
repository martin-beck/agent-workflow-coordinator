# Copyright (C) Huawei Technologies Co., Ltd. 2026. All rights reserved.
# SPDX-License-Identifier: MIT
"""Recovery admission rejects incomplete or ambiguous backup pairs."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import patch

from tools import sqlite_recovery_admission as recovery
from tools import sqlite_recovery_cli
from tools.mutation_fence import provision_control_binding
from tools.rollback_control_store import SQLiteBarrierSessionStore, SQLiteRollbackControlStore
from tools.sqlite_backup import backup_database
from tools.sqlite_recovery_admission import (
    RecoveryAdmissionError,
    _publish_directory,
    admit_recovery_pair,
    backup_control,
    restore_pair,
)
from tools.upgrade_identity import BarrierSessionIdentity, canonical_barrier_session_digest


class RecoveryAdmissionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.authority = self.root / "authority.sqlite"
        self.authority.write_bytes(b"authority")
        self.control = self.root / "control.sqlite"
        with sqlite3.connect(self.control) as connection:
            connection.executescript("""
                CREATE TABLE control_meta(key TEXT PRIMARY KEY, value TEXT);
                INSERT INTO control_meta VALUES ("schema_version", "3"), ("project_id", "project");
                CREATE TABLE barrier_session(project_id TEXT, status TEXT);
                INSERT INTO barrier_session VALUES ("project", "released");
                CREATE TABLE barrier(status TEXT);
                CREATE TABLE barrier_session_intent(outcome TEXT);
                CREATE TABLE authority_effect_intent(outcome TEXT);
            """)
        self.binding = {"project_id": "project"}

    def admit(self, digest: str | None = None) -> None:
        digest = digest or hashlib.sha256(self.control.read_bytes()).hexdigest()
        with (
            patch("tools.sqlite_recovery_admission.verify_backup"),
            patch(
                "tools.sqlite_recovery_admission.SQLiteBarrierSessionStore.observe_connection"
            ) as decode,
        ):
            decode.return_value.status = "released"
            admit_recovery_pair(self.authority, {}, self.control, digest, self.binding)

    def test_released_pair_is_admitted_without_mutation(self) -> None:
        before = (self.authority.read_bytes(), self.control.read_bytes())
        self.admit()
        self.assertEqual(before, (self.authority.read_bytes(), self.control.read_bytes()))

    def test_wrong_digest_and_foreign_binding_are_rejected(self) -> None:
        with self.assertRaisesRegex(RecoveryAdmissionError, "digest does not match"):
            self.admit("0" * 64)
        self.binding["project_id"] = "foreign"
        with self.assertRaisesRegex(RecoveryAdmissionError, "binding does not match"):
            self.admit()

    def test_malformed_digest_missing_artifacts_and_schema_are_rejected(self) -> None:
        for value in ("short", "G" * 64, "a" * 63):
            with (
                self.subTest(value=value),
                self.assertRaisesRegex(RecoveryAdmissionError, "lowercase SHA-256"),
            ):
                self.admit(value)
        missing = self.root / "missing"
        with self.assertRaisesRegex(RecoveryAdmissionError, "unavailable"):
            admit_recovery_pair(missing, {}, self.control, "0" * 64, self.binding)
        with sqlite3.connect(self.control) as connection:
            connection.execute(
                "UPDATE control_meta SET value = ? WHERE key = ?", ("0", "schema_version")
            )
        with self.assertRaisesRegex(RecoveryAdmissionError, "schema version"):
            self.admit()

    def test_restore_rejects_missing_invalid_and_foreign_manifests(self) -> None:
        bundle = self.root / "bad-bundle"
        bundle.mkdir()
        destination = self.root / "not-created"
        with self.assertRaisesRegex(RecoveryAdmissionError, "manifest is unavailable"):
            restore_pair(bundle, destination, self.binding)
        manifest = bundle / "manifest.json"
        manifest.write_text("{")
        with self.assertRaisesRegex(RecoveryAdmissionError, "manifest is invalid"):
            restore_pair(bundle, destination, self.binding)
        for value in (
            {},
            {
                "schema_version": 1,
                "project_id": "foreign",
                "authority": {},
                "control_sha256": "0" * 64,
            },
        ):
            manifest.write_text(json.dumps(value))
            with self.assertRaisesRegex(RecoveryAdmissionError, "does not match"):
                restore_pair(bundle, destination, self.binding)
        self.assertFalse(destination.exists())

    def test_unresolved_barriers_and_intents_are_rejected(self) -> None:
        for insert, delete in (
            ("INSERT INTO barrier VALUES (\u0027held\u0027)", "DELETE FROM barrier"),
            (
                "INSERT INTO barrier_session_intent VALUES (\u0027prepared\u0027)",
                "DELETE FROM barrier_session_intent",
            ),
            (
                "INSERT INTO authority_effect_intent VALUES (\u0027ambiguous\u0027)",
                "DELETE FROM authority_effect_intent",
            ),
        ):
            with self.subTest(insert=insert):
                with sqlite3.connect(self.control) as connection:
                    connection.execute(insert)
                with self.assertRaisesRegex(RecoveryAdmissionError, "unresolved"):
                    self.admit()
                with sqlite3.connect(self.control) as connection:
                    connection.execute(delete)

    def test_sidecar_and_alias_are_rejected(self) -> None:
        Path(str(self.control) + "-wal").touch()
        with self.assertRaisesRegex(RecoveryAdmissionError, "sidecars"):
            self.admit()
        Path(str(self.control) + "-wal").unlink()
        Path(str(self.control) + "-wal").symlink_to(self.root / "missing")
        with self.assertRaisesRegex(RecoveryAdmissionError, "sidecars"):
            self.admit()
        Path(str(self.control) + "-wal").unlink()
        with self.assertRaisesRegex(RecoveryAdmissionError, "distinct"):
            admit_recovery_pair(self.control, {}, self.control, "0" * 64, self.binding)

    def test_control_online_backup_is_distinct_and_never_overwrites(self) -> None:
        destination = self.root / "control-copy.sqlite"
        with patch(
            "tools.sqlite_recovery_admission.SQLiteBarrierSessionStore.observe_connection"
        ) as observe:
            observe.return_value.status = "released"
            digest = backup_control(self.control, destination, "project")
        self.assertEqual(hashlib.sha256(destination.read_bytes()).hexdigest(), digest)
        with self.assertRaisesRegex(RecoveryAdmissionError, "already exists"):
            backup_control(self.control, destination, "project")

    def test_failed_control_backup_does_not_leave_output(self) -> None:
        destination = self.root / "control-copy.sqlite"
        with self.assertRaisesRegex(RecoveryAdmissionError, "binding does not match"):
            backup_control(self.control, destination, "foreign")
        self.assertFalse(destination.exists())

    def test_isolated_restore_preserves_bytes_and_provisions_new_fences(self) -> None:
        bundle = self.root / "bundle"
        bundle.mkdir()
        (bundle / "authority.sqlite3").write_bytes(self.authority.read_bytes())
        (bundle / "control.sqlite3").write_bytes(self.control.read_bytes())
        (bundle / "manifest.json").write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "project_id": "project",
                    "authority": {},
                    "control_sha256": hashlib.sha256(self.control.read_bytes()).hexdigest(),
                }
            )
        )
        destination = self.root / "recovered"
        with (
            patch("tools.sqlite_recovery_admission.verify_backup"),
            patch(
                "tools.sqlite_recovery_admission.SQLiteBarrierSessionStore.observe_connection"
            ) as observe,
        ):
            observe.return_value.status = "released"
            restore_pair(bundle, destination, self.binding)
            with self.assertRaisesRegex(RecoveryAdmissionError, "already exists"):
                restore_pair(bundle, destination, self.binding)
        self.assertEqual(
            self.authority.read_bytes(), (destination / "coordinator.sqlite3").read_bytes()
        )
        self.assertEqual(
            self.control.read_bytes(), (destination / "coordinator.control.sqlite3").read_bytes()
        )
        self.assertTrue((destination / "coordinator.authority-marker.json").is_file())
        self.assertTrue((destination / "coordinator.control-binding.json").is_file())
        self.assertFalse((destination / ".recovery-incomplete").exists())

    def test_interrupted_restore_retains_incomplete_marker(self) -> None:
        bundle = self.root / "interrupted-bundle"
        bundle.mkdir()
        (bundle / "authority.sqlite3").write_bytes(self.authority.read_bytes())
        (bundle / "control.sqlite3").write_bytes(self.control.read_bytes())
        (bundle / "manifest.json").write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "project_id": "project",
                    "authority": {},
                    "control_sha256": hashlib.sha256(self.control.read_bytes()).hexdigest(),
                }
            )
        )
        destination = self.root / "interrupted"
        with (
            patch("tools.sqlite_recovery_admission.verify_backup"),
            patch(
                "tools.sqlite_recovery_admission.SQLiteBarrierSessionStore.observe_connection"
            ) as observe,
            patch("tools.sqlite_recovery_admission.provision", side_effect=OSError("failed")),
        ):
            observe.return_value.status = "released"
            with self.assertRaisesRegex(OSError, "failed"):
                restore_pair(bundle, destination, self.binding)
        self.assertFalse(destination.exists())
        staging = list(self.root.glob(".recovery-*"))
        self.assertEqual(1, len(staging))
        self.assertTrue((staging[0] / ".recovery-incomplete").is_file())

    def test_completion_is_synced_before_publication(self) -> None:
        bundle = self.root / "publication-bundle"
        bundle.mkdir()
        (bundle / "authority.sqlite3").write_bytes(self.authority.read_bytes())
        (bundle / "control.sqlite3").write_bytes(self.control.read_bytes())
        (bundle / "manifest.json").write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "project_id": "project",
                    "authority": {},
                    "control_sha256": hashlib.sha256(self.control.read_bytes()).hexdigest(),
                }
            )
        )
        destination = self.root / "publication-target"
        real_sync = os.fsync
        synced: list[tuple[int, int]] = []

        def capture_sync(fd: int) -> None:
            info = os.fstat(fd)
            synced.append((info.st_dev, info.st_ino))
            real_sync(fd)

        def check_publication(_parent: int, staging: str, _target: str) -> None:
            staged = self.root / staging
            info = staged.stat()
            self.assertFalse((staged / ".recovery-incomplete").exists())
            self.assertIn((info.st_dev, info.st_ino), synced)
            raise OSError("stop before publication")

        with (
            patch("tools.sqlite_recovery_admission.verify_backup"),
            patch(
                "tools.sqlite_recovery_admission.SQLiteBarrierSessionStore.observe_connection"
            ) as observe,
            patch("tools.sqlite_recovery_admission.os.fsync", side_effect=capture_sync),
            patch(
                "tools.sqlite_recovery_admission._publish_directory", side_effect=check_publication
            ),
            self.assertRaisesRegex(OSError, "stop before publication"),
        ):
            observe.return_value.status = "released"
            restore_pair(bundle, destination, self.binding)
        self.assertFalse(destination.exists())

    def test_source_swap_after_admission_rejects_changed_copy(self) -> None:
        bundle = self.root / "swap-bundle"
        bundle.mkdir()
        (bundle / "authority.sqlite3").write_bytes(self.authority.read_bytes())
        control = bundle / "control.sqlite3"
        control.write_bytes(self.control.read_bytes())
        (bundle / "manifest.json").write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "project_id": "project",
                    "authority": {},
                    "control_sha256": hashlib.sha256(control.read_bytes()).hexdigest(),
                }
            )
        )
        destination = self.root / "swap-target"
        real_admit = recovery.admit_recovery_pair
        calls = 0

        def swap_after_admission(*args: object) -> None:
            nonlocal calls
            real_admit(*args)  # type: ignore[arg-type]
            calls += 1
            if calls == 1:
                control.rename(bundle / "original-control")
                control.write_bytes(b"replacement")

        with (
            patch.object(recovery, "verify_backup"),
            patch.object(SQLiteBarrierSessionStore, "observe_connection") as observe,
            patch.object(recovery, "admit_recovery_pair", side_effect=swap_after_admission),
            self.assertRaisesRegex(RecoveryAdmissionError, "digest does not match"),
        ):
            observe.return_value.status = "released"
            restore_pair(bundle, destination, self.binding)
        self.assertFalse(destination.exists())
        self.assertTrue(
            next(self.root.glob(".recovery-*"), self.root)
            .joinpath(".recovery-incomplete")
            .is_file()
        )

    def test_staging_replacement_during_provisioning_is_rejected(self) -> None:
        bundle = self.root / "staging-bundle"
        bundle.mkdir()
        (bundle / "authority.sqlite3").write_bytes(self.authority.read_bytes())
        (bundle / "control.sqlite3").write_bytes(self.control.read_bytes())
        (bundle / "manifest.json").write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "project_id": "project",
                    "authority": {},
                    "control_sha256": hashlib.sha256(self.control.read_bytes()).hexdigest(),
                }
            )
        )
        destination = self.root / "staging-target"
        real_provision = provision_control_binding

        def replace_staging(*args: object) -> None:
            real_provision(*args)  # type: ignore[arg-type]
            staging = next(self.root.glob(".recovery-*"))
            original = self.root / "preserved-staging"
            staging.rename(original)
            staging.mkdir()

        with (
            patch.object(recovery, "verify_backup"),
            patch.object(SQLiteBarrierSessionStore, "observe_connection") as observe,
            patch.object(recovery, "provision_control_binding", side_effect=replace_staging),
            self.assertRaisesRegex(RecoveryAdmissionError, "staging directory changed"),
        ):
            observe.return_value.status = "released"
            restore_pair(bundle, destination, self.binding)
        self.assertFalse(destination.exists())
        self.assertTrue((self.root / "preserved-staging/.recovery-incomplete").is_file())

    def test_publication_never_replaces_existing_directory(self) -> None:
        staging = self.root / "stage"
        staging.mkdir()
        destination = self.root / "target"
        destination.mkdir()
        (destination / "evidence").write_text("preserve")
        parent = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY)
        try:
            with self.assertRaisesRegex(RecoveryAdmissionError, "already exists"):
                _publish_directory(parent, staging.name, destination.name)
        finally:
            os.close(parent)
        self.assertEqual("preserve", (destination / "evidence").read_text())
        self.assertTrue(staging.is_dir())

    def test_failed_parent_sync_leaves_published_marker(self) -> None:
        staging = self.root / "stage-sync"
        staging.mkdir()
        (staging / ".recovery-incomplete").touch()
        destination = self.root / "target-sync"
        parent = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY)
        try:
            with (
                patch("tools.sqlite_recovery_admission.os.fsync", side_effect=OSError("sync")),
                self.assertRaisesRegex(OSError, "sync"),
            ):
                _publish_directory(parent, staging.name, destination.name)
        finally:
            os.close(parent)
        self.assertTrue((destination / ".recovery-incomplete").exists())

    def test_symlinked_destination_ancestor_is_rejected(self) -> None:
        bundle = self.root / "bundle"
        bundle.mkdir()
        target = self.root / "target-parent"
        target.mkdir()
        alias = self.root / "alias"
        alias.symlink_to(target, target_is_directory=True)
        with self.assertRaisesRegex(RuntimeError, "parent must not contain symlinks"):
            restore_pair(bundle, alias / "runtime", self.binding)
        self.assertFalse((target / "runtime").exists())

    def test_command_admission_checks_binding_and_standalone_checkout(self) -> None:
        root = self.root / "state"
        root.mkdir()
        (root / ".git").mkdir()
        core = ModuleType("recovery_test_core")
        core.ROOT = root  # type: ignore[attr-defined]
        core.RUNTIME = root / ".runtime"  # type: ignore[attr-defined]
        core.project_binding = lambda: {"project_id": "project", "state_repository": "owner/state"}  # type: ignore[attr-defined]
        core.backend_selection = lambda: {"backend": "sqlite", "project_id": "project"}  # type: ignore[attr-defined]
        core.project_settings = lambda: {"project_id": "project"}  # type: ignore[attr-defined]
        core.git_repository_slug = lambda _: "owner/state"  # type: ignore[attr-defined]
        core.repository_slug = lambda value: value  # type: ignore[attr-defined]
        core.run = lambda _: SimpleNamespace(stdout=str(root))  # type: ignore[attr-defined]
        args = argparse.Namespace(bundle=self.root / "bundle", destination=self.root / "backup")
        with patch("tools.sqlite_recovery_admission.restore_pair") as restore:
            with patch("pathlib.Path.cwd", return_value=root):
                sqlite_recovery_cli.restore(core, args)
            restore.assert_called_once()
        with patch("tools.sqlite_recovery_admission.backup_pair") as backup:
            sqlite_recovery_cli.backup(core, args)
            backup.assert_called_once()
        with (
            patch("pathlib.Path.cwd", return_value=self.root),
            self.assertRaisesRegex(RuntimeError, "state repository root"),
        ):
            sqlite_recovery_cli.restore(core, args)
        with patch("pathlib.Path.cwd", return_value=root):
            with patch.object(core, "backend_selection", return_value={"backend": "git"}):
                with self.assertRaisesRegex(RuntimeError, "matching SQLite backend"):
                    sqlite_recovery_cli.restore(core, args)
                with self.assertRaisesRegex(RuntimeError, "requires the SQLite backend"):
                    sqlite_recovery_cli.backup(core, args)
            with (
                patch.object(core, "project_settings", return_value={"project_id": "foreign"}),
                self.assertRaisesRegex(RuntimeError, "profile does not match"),
            ):
                sqlite_recovery_cli.restore(core, args)
            with (
                patch.object(core, "git_repository_slug", return_value="owner/foreign"),
                self.assertRaisesRegex(RuntimeError, "origin does not match"),
            ):
                sqlite_recovery_cli.restore(core, args)

    def test_real_sqlite_roundtrip_preserves_history_and_reopens_fence(self) -> None:
        project = "11111111-1111-4111-8111-111111111111"
        binding = {
            "project_id": project,
            "state_repository": "owner/state",
            "product_repository": "owner/product",
        }
        live = self.root / "live"
        live.mkdir(mode=0o700)
        authority = live / "authority.sqlite"
        with sqlite3.connect(authority) as connection:
            connection.executescript(
                "CREATE TABLE metadata(key TEXT PRIMARY KEY,value TEXT);"
                "CREATE TABLE events(sequence INTEGER PRIMARY KEY, note TEXT);"
                "INSERT INTO events VALUES (1,\u0027first\u0027),(2,\u0027second\u0027);"
            )
            connection.executemany(
                "INSERT INTO metadata VALUES (?,?)",
                (
                    ("schema_version", "1"),
                    ("backend", "sqlite"),
                    ("project_id", project),
                    ("state_repository", "owner/state"),
                    ("product_repository", "owner/product"),
                    ("state", "active"),
                ),
            )
        authority.chmod(0o600)
        control = live / "coordinator.control.sqlite3"
        store = SQLiteRollbackControlStore(control, project, authority)
        values = {
            "schema_version": 1,
            "project_id": project,
            "attempt_id": "baseline-attempt",
            "state_revision": 1,
            "authority_revision_at_acquire": "initial",
            "durable_barrier_id": "baseline-barrier",
            "fencing_token": "baseline-fence",
            "fencing_owner": "coordinator-bootstrap",
        }
        values["identity_digest"] = canonical_barrier_session_digest(values)
        SQLiteBarrierSessionStore(store, lambda: "initial").provision_released(
            BarrierSessionIdentity.from_record(values)
        )
        bundle = self.root / "real-bundle"
        bundle.mkdir()
        manifest = backup_database(authority, bundle / "authority.sqlite3", binding)
        digest = backup_control(control, bundle / "control.sqlite3", project)
        (bundle / "manifest.json").write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "project_id": project,
                    "authority": manifest,
                    "control_sha256": digest,
                }
            )
        )
        restored = self.root / "restored"
        restore_pair(bundle, restored, binding)
        with sqlite3.connect(restored / "coordinator.sqlite3") as connection:
            self.assertEqual(
                [(1, "first"), (2, "second")],
                connection.execute("SELECT sequence,note FROM events ORDER BY sequence").fetchall(),
            )
        recovered_store = SQLiteRollbackControlStore(
            restored / "coordinator.control.sqlite3", project, restored / "coordinator.sqlite3"
        )
        state = SQLiteBarrierSessionStore(recovered_store).snapshot()
        assert state is not None
        self.assertEqual("released", state.status)


if __name__ == "__main__":
    unittest.main()
