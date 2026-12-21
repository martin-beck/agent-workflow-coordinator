# Copyright (C) Huawei Technologies Co., Ltd. 2026. All rights reserved.
# SPDX-License-Identifier: MIT
"""Recovery admission rejects incomplete or ambiguous backup pairs."""

from __future__ import annotations

import hashlib
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tools.sqlite_recovery_admission import (
    RecoveryAdmissionError,
    admit_recovery_pair,
    backup_control,
    restore_pair,
)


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
        import json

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


if __name__ == "__main__":
    unittest.main()
