# Copyright (C) Huawei Technologies Co., Ltd. 2026. All rights reserved.
# SPDX-License-Identifier: MIT
"""Legacy acceptance correction must preserve evidence and fail closed."""

import argparse
import copy
import hashlib
import json
import multiprocessing
import subprocess
from pathlib import Path
from typing import Any
from unittest import TestCase
from unittest.mock import patch

import test_handoffctl as fixture
from jsonschema import Draft202012Validator

from tools import legacy_acceptance_repair as repair

CORE = fixture.CORE
ZERO = "sha256:" + "0" * 64


def race_repair(root: str, args: argparse.Namespace, start: Any, results: Any) -> None:
    fixture.configure_child(root)
    start.wait(5)
    try:
        with patch.object(CORE, "commit", return_value=True):
            CORE.mutate(args, "repair-legacy-acceptance")
    except RuntimeError:
        results.put("rejected")
    else:
        results.put("accepted")


class LegacyAcceptanceRepairTests(TestCase):
    def setUp(self) -> None:
        self.fixture = fixture.HandoffTest()
        self.fixture.setUp()
        self.root = self.fixture.root
        self.path = self.fixture.make_task("AR-0001", status="done")
        self.meta = CORE.locate("AR-0001")[1]
        self.old = {
            "status": "pass",
            "match": "best_effort",
            "evidence_class": "contract-test",
            "evidence_ref": "https://example.invalid/evidence",
            "evidence_digest": ZERO,
        }
        self.meta["spec_acceptance"] = copy.deepcopy(self.old)
        artifact = self.root / "proof.txt"
        artifact.write_bytes(b"reviewed evidence\n")
        self.args = argparse.Namespace(
            task="AR-0001",
            expected_revision=1,
            old_acceptance_digest=repair.canonical_digest(self.old),
            evidence_class="contract-test",
            evidence_ref="proof.txt",
            evidence_digest="sha256:" + hashlib.sha256(artifact.read_bytes()).hexdigest(),
            reason="Replace placeholder with verified evidence",
        )

    def tearDown(self) -> None:
        self.fixture.tearDown()

    def invoke(self) -> str:
        return repair.repair(CORE.__dict__, self.args, self.meta, None)

    def prepare_git(self) -> None:
        _, _, body = CORE.locate("AR-0001")
        CORE.write_task(self.path, self.meta, body)
        for args in (
            ["init", "-q", "-b", "main"],
            ["config", "user.name", "Test User"],
            ["config", "user.email", "test@example.invalid"],
            ["config", "commit.gpgsign", "false"],
            ["add", "."],
            ["commit", "-q", "-m", "initial"],
        ):
            subprocess.run(["git", "-C", str(self.root), *args], check=True)  # noqa: S603, S607

    def test_git_persists_snapshot_despite_source_replacement(self) -> None:
        self.prepare_git()
        original = repair.artifact_bytes

        def replace_after_read(root: Path, reference: str) -> bytes | None:
            evidence = original(root, reference)
            replacement = root / "replacement"
            replacement.write_text("different evidence", encoding="utf-8")
            replacement.replace(root / reference)
            return evidence

        with patch.object(repair, "artifact_bytes", side_effect=replace_after_read):
            CORE.mutate(self.args, "repair-legacy-acceptance")
        committed = subprocess.run(  # noqa: S603
            [
                "/usr/bin/git",
                "-C",
                str(self.root),
                "show",
                f"HEAD:{self.path.relative_to(self.root)}",
            ],
            check=True,
            capture_output=True,
            text=True,
        ).stdout
        self.assertIn("reviewed evidence", committed)
        self.assertNotIn("different evidence", committed)
        self.assertEqual(
            "reviewed evidence\n",
            CORE.locate("AR-0001")[1]["legacy_acceptance_repairs"][0]["evidence"],
        )

    def test_git_private_evidence_and_commit_failure_restore_authority(self) -> None:
        self.prepare_git()
        before = self.path.read_bytes()
        proof = self.root / "proof.txt"
        proof.write_text(
            "private /" + "/".join(("home", "person", "secret")) + "\n", encoding="utf-8"
        )
        self.args.evidence_digest = "sha256:" + hashlib.sha256(proof.read_bytes()).hexdigest()
        with self.assertRaises(RuntimeError):
            CORE.mutate(self.args, "repair-legacy-acceptance")
        self.assertEqual(before, self.path.read_bytes())
        proof.write_bytes(b"reviewed evidence\n")
        self.args.evidence_digest = "sha256:" + hashlib.sha256(proof.read_bytes()).hexdigest()
        with (
            patch.object(CORE, "commit", side_effect=RuntimeError("injected commit failure")),
            self.assertRaisesRegex(RuntimeError, "injected commit failure"),
        ):
            CORE.mutate(self.args, "repair-legacy-acceptance")
        self.assertEqual(before, self.path.read_bytes())
        self.assertEqual(1, CORE.locate("AR-0001")[1]["task_revision"])

    def test_repair_preserves_old_acceptance(self) -> None:
        self.invoke()
        self.assertEqual(self.old, self.meta["legacy_acceptance_repairs"][0]["prior"])
        self.assertEqual(self.args.evidence_digest, self.meta["spec_acceptance"]["evidence_digest"])
        self.assertEqual("done", self.meta["status"])
        schema = json.loads(
            (Path(__file__).parents[1] / "schema/task-record.schema.json").read_text()
        )
        Draft202012Validator(schema).validate(self.meta)
        with self.assertRaises(RuntimeError):
            self.invoke()

    def test_invalid_fences_and_evidence_leave_metadata_unchanged(self) -> None:
        for field, value in (
            ("expected_revision", 0),
            ("old_acceptance_digest", ZERO),
            ("evidence_digest", ZERO),
            ("evidence_digest", "sha256:" + "f" * 64),
            ("evidence_ref", "missing"),
            ("evidence_ref", "../proof.txt"),
            ("reason", ""),
            ("reason", "bad\nreason"),
            ("reason", "bad\x7freason"),
        ):
            with self.subTest(field=field, value=value):
                previous = getattr(self.args, field)
                setattr(self.args, field, value)
                before = copy.deepcopy(self.meta)
                with self.assertRaises(RuntimeError):
                    self.invoke()
                self.assertEqual(before, self.meta)
                setattr(self.args, field, previous)
        for field, value in (
            ("status", "open"),
            ("owner", "someone"),
            ("claim_expires", "present"),
        ):
            before = self.meta[field]
            self.meta[field] = value
            with self.assertRaises(RuntimeError):
                self.invoke()
            self.meta[field] = before
        with (
            patch.object(
                CORE, "require_no_execution_reservation", side_effect=RuntimeError("active")
            ),
            self.assertRaisesRegex(RuntimeError, "active"),
        ):
            self.invoke()

    def test_symlinks_are_rejected(self) -> None:
        (self.root / "link").symlink_to(self.root / "proof.txt")
        self.args.evidence_ref = "link"
        with self.assertRaisesRegex(RuntimeError, "unavailable"):
            self.invoke()

    def test_committed_evidence_is_independent_of_source_replacement(self) -> None:
        self.invoke()
        (self.root / "proof.txt").write_text("replacement", encoding="utf-8")
        self.assertEqual(
            "reviewed evidence\n", self.meta["legacy_acceptance_repairs"][0]["evidence"]
        )
        self.assertEqual([], repair.history_errors(self.meta))
        self.meta["legacy_acceptance_repairs"][0]["evidence"] = "tampered"
        self.assertTrue(repair.history_errors(self.meta))

    def test_malformed_history_is_rejected(self) -> None:
        self.meta["legacy_acceptance_repairs"] = [{"prior": {}}]
        with self.assertRaisesRegex(RuntimeError, "history"):
            self.invoke()

    def test_source_replaced_after_read_retains_verified_snapshot(self) -> None:
        original = repair.artifact_bytes

        def read_then_replace(root: Path, reference: str) -> bytes | None:
            data = original(root, reference)
            replacement = root / "replacement"
            replacement.write_text("different evidence", encoding="utf-8")
            replacement.replace(root / reference)
            return data

        with patch.object(repair, "artifact_bytes", side_effect=read_then_replace):
            self.invoke()
        self.assertEqual(
            "reviewed evidence\n", self.meta["legacy_acceptance_repairs"][0]["evidence"]
        )
        self.assertEqual([], repair.history_errors(self.meta))

    def test_malformed_prior_audit_cannot_be_retained(self) -> None:
        self.meta["legacy_acceptance_repairs"] = [
            {"prior": self.old, "prior_digest": ZERO, "reason": "old", "evidence": "invalid"}
        ]
        with self.assertRaisesRegex(RuntimeError, "history"):
            self.invoke()

    def test_artifact_read_fails_closed_for_unsafe_files_and_invalid_text(self) -> None:
        artifact = self.root / "proof.txt"
        for content in (b"\xff", b"x" * (32768 + 1)):
            with self.subTest(length=len(content)):
                artifact.write_bytes(content)
                self.args.evidence_digest = "sha256:" + hashlib.sha256(content).hexdigest()
                with self.assertRaises(RuntimeError):
                    self.invoke()
        self.args.evidence_ref = "."
        with self.assertRaises(RuntimeError):
            self.invoke()
        (self.root / "link-dir").symlink_to(self.root, target_is_directory=True)
        self.args.evidence_ref = "link-dir/proof.txt"
        with self.assertRaises(RuntimeError):
            self.invoke()

    def test_invalid_prior_history_fields_are_rejected(self) -> None:
        self.invoke()
        valid = copy.deepcopy(self.meta)
        bad_rows = [
            None,
            [],
            [None],
            [{}],
            [dict(valid["legacy_acceptance_repairs"][0], prior_digest=ZERO)],
            [dict(valid["legacy_acceptance_repairs"][0], reason="")],
            [dict(valid["legacy_acceptance_repairs"][0], evidence=123)],
            [dict(valid["legacy_acceptance_repairs"][0], unexpected=True)],
            valid["legacy_acceptance_repairs"] * 17,
        ]
        for history in bad_rows:
            with self.subTest(history=history):
                meta = copy.deepcopy(valid)
                meta["legacy_acceptance_repairs"] = history
                if history is None:
                    self.assertEqual([], repair.history_errors(meta))
                else:
                    self.assertTrue(repair.history_errors(meta))

    def test_invalid_prior_acceptance_history_is_rejected(self) -> None:
        self.invoke()
        valid = copy.deepcopy(self.meta)
        prior = valid["legacy_acceptance_repairs"][0]["prior"]
        invalid = [
            None,
            {},
            dict(prior, match="exact"),
            dict(prior, status="fail"),
            dict(prior, evidence_class=""),
            dict(prior, evidence_class="x" * 129),
            dict(prior, evidence_ref=""),
            dict(prior, evidence_ref="x" * 1025),
            dict(prior, evidence_digest="sha256:" + "a" * 64),
            {key: value for key, value in prior.items() if key != "match"},
            {
                **{key: value for key, value in prior.items() if key != "match"},
                "spec_ref": "",
                "spec_revision": 1,
            },
            {
                **{key: value for key, value in prior.items() if key != "match"},
                "spec_ref": "spec.json",
                "spec_revision": 0,
            },
            {
                **{key: value for key, value in prior.items() if key != "match"},
                "spec_ref": "spec.json",
                "spec_revision": True,
            },
        ]
        for value in invalid:
            with self.subTest(prior=value):
                candidate = copy.deepcopy(valid)
                row = candidate["legacy_acceptance_repairs"][0]
                row["prior"] = value
                row["prior_digest"] = repair.canonical_digest(value)
                self.assertTrue(repair.history_errors(candidate))

    def test_history_evidence_and_reason_bounds(self) -> None:
        self.invoke()
        valid = copy.deepcopy(self.meta)
        for field, value in (
            ("reason", "x" * 513),
            ("reason", "bad\nreason"),
            ("reason", "bad\x7freason"),
            ("reason", None),
            ("evidence", "x" * 32769),
        ):
            with self.subTest(field=field):
                candidate = copy.deepcopy(valid)
                candidate["legacy_acceptance_repairs"][0][field] = value
                self.assertTrue(repair.history_errors(candidate))
        valid["spec_acceptance"] = None
        self.assertTrue(repair.history_errors(valid))

    def test_validation_reports_surrogate_in_persisted_evidence(self) -> None:
        self.invoke()
        self.meta["legacy_acceptance_repairs"][0]["evidence"] = "\ud800"
        _, _, body = CORE.locate("AR-0001")
        CORE.write_task(self.path, self.meta, body)
        loaded = CORE.locate("AR-0001")[1]
        self.assertIn(
            "legacy acceptance repair history is invalid", CORE.basic_task_errors(self.path, loaded)
        )

    def test_short_title_validation(self) -> None:
        privacy = lambda _path, value: "private" in value  # noqa: E731
        path = self.path.relative_to(self.root)
        self.assertEqual([], repair.short_title_errors(path, "AR-0001", None, privacy))
        self.assertEqual([], repair.short_title_errors(path, "AR-0001", "Concise title", privacy))
        for value in ("", "bad\ntitle", "x" * 121, "one two three four five", "private title", 1):
            with self.subTest(value=value):
                self.assertTrue(repair.short_title_errors(path, "AR-0001", value, privacy))

    def test_repair_rejects_ledger_unknown_class_and_nonplaceholder(self) -> None:
        self.meta["evidence_ledger"] = []
        with self.assertRaisesRegex(RuntimeError, "ledger"):
            self.invoke()
        del self.meta["evidence_ledger"]
        self.args.evidence_class = "unknown-class"
        with self.assertRaisesRegex(RuntimeError, "class"):
            self.invoke()
        self.args.evidence_class = "contract-test"
        self.meta["spec_acceptance"]["evidence_digest"] = "sha256:" + "a" * 64
        self.args.old_acceptance_digest = repair.canonical_digest(self.meta["spec_acceptance"])
        with self.assertRaisesRegex(RuntimeError, "placeholder"):
            self.invoke()

    def test_git_mutation_records_prior_and_rejects_replay(self) -> None:
        _, _, body = CORE.locate("AR-0001")
        CORE.write_task(self.path, self.meta, body)
        with patch.object(CORE, "commit", return_value=True):
            CORE.mutate(self.args, "repair-legacy-acceptance")
        updated = CORE.locate("AR-0001")[1]
        self.assertEqual(self.old, updated["legacy_acceptance_repairs"][0]["prior"])
        self.assertEqual(2, updated["task_revision"])
        with self.assertRaisesRegex(RuntimeError, "stale"):
            CORE.mutate(self.args, "repair-legacy-acceptance")

    def test_git_concurrent_repairs_have_one_winner(self) -> None:
        _, _, body = CORE.locate("AR-0001")
        CORE.write_task(self.path, self.meta, body)
        context = multiprocessing.get_context("fork")
        start = context.Event()
        results = context.Queue()
        workers = [
            context.Process(target=race_repair, args=(str(self.root), self.args, start, results))
            for _ in range(2)
        ]
        for worker in workers:
            worker.start()
        start.set()
        self.assertEqual(["accepted", "rejected"], sorted(results.get(timeout=10) for _ in workers))
        for worker in workers:
            worker.join(10)
            self.assertEqual(0, worker.exitcode)

    def test_private_reason_does_not_change_authority(self) -> None:
        _, _, body = CORE.locate("AR-0001")
        CORE.write_task(self.path, self.meta, body)
        before = self.path.read_bytes()
        self.args.reason = "private " + "/".join(("home", "person", "secret"))
        with self.assertRaises(RuntimeError):
            CORE.mutate(self.args, "repair-legacy-acceptance")
        self.assertEqual(before, self.path.read_bytes())
