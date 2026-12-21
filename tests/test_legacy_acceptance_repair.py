# Copyright (C) Huawei Technologies Co., Ltd. 2026. All rights reserved.
# SPDX-License-Identifier: MIT
"""Legacy acceptance correction must preserve evidence and fail closed."""

import argparse
import copy
import hashlib
import multiprocessing
from typing import Any
from unittest import TestCase
from unittest.mock import patch

import test_handoffctl as fixture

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

    def test_repair_preserves_old_acceptance(self) -> None:
        self.invoke()
        self.assertEqual(self.old, self.meta["legacy_acceptance_repairs"][0]["prior"])
        self.assertEqual(self.args.evidence_digest, self.meta["spec_acceptance"]["evidence_digest"])
        self.assertEqual("done", self.meta["status"])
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
