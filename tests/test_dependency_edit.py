# Copyright (C) Huawei Technologies Co., Ltd. 2026. All rights reserved.
# SPDX-License-Identifier: MIT
"""Dependency graph editing on the Git authority."""

import argparse
import multiprocessing
from pathlib import Path
from typing import Any, cast
from unittest import TestCase
from unittest.mock import patch

import test_handoffctl as fixture

CORE = fixture.CORE


def apply(args: Any, meta: Any, tasks: Any) -> str:
    return cast(
        str,
        CORE.de.apply(
            args,
            meta,
            tasks,
            CORE.require_no_execution_reservation,
            CORE.retry_circuit.require_no_live_reservation,
            CORE.now(),
        ),
    )


def racing_dependency_edit(root: str, start: Any, outcomes: Any) -> None:
    fixture.configure_child(root)
    start.wait(5)
    args = argparse.Namespace(
        task="AR-0001", expected_revision=1, dependencies=["AR-0002"], note="race test"
    )
    try:
        with patch.object(CORE, "commit", return_value=True):
            CORE.mutate(args, "edit-dependencies")
    except RuntimeError as error:
        outcomes.put(("rejected", str(error)))
    else:
        outcomes.put(("accepted", ""))


def racing_graph_edit(root: str, start: Any, task_id: str, dependency: str, outcomes: Any) -> None:
    fixture.configure_child(root)
    start.wait(5)
    args = argparse.Namespace(
        task=task_id, expected_revision=1, dependencies=[dependency], note="race test"
    )
    try:
        with patch.object(CORE, "commit", return_value=True):
            CORE.mutate(args, "edit-dependencies")
    except RuntimeError as error:
        outcomes.put(("rejected", str(error)))
    else:
        outcomes.put(("accepted", task_id))


class DependencyEditTest(TestCase):
    root: Path

    def setUp(self) -> None:
        self.fixture = fixture.HandoffTest()
        self.fixture.setUp()
        self.root = self.fixture.root

    def tearDown(self) -> None:
        self.fixture.tearDown()

    def make_task(self, task_id: str, **changes: object) -> Path:
        return self.fixture.make_task(task_id, **changes)

    def test_graph_validation(self) -> None:
        self.make_task("AR-0001", status="blocked")
        self.make_task("AR-0002", status="planned")
        tasks = CORE.all_tasks()
        meta = tasks[0][1]
        args = argparse.Namespace(
            task="AR-0001", expected_revision=1, dependencies=["AR-0002"], note="waiting"
        )
        note = apply(args, meta, tasks)
        self.assertEqual(["AR-0002"], meta["depends_on"])
        self.assertIn("waiting", note)
        with self.assertRaisesRegex(RuntimeError, "does not change"):
            apply(args, meta, tasks)
        for dependencies in (["AR-0001"], ["AR-9999"], ["AR-0002", "AR-0002"]):
            args.dependencies = dependencies
            with self.assertRaisesRegex(RuntimeError, "invalid dependency graph"):
                apply(args, meta, tasks)
        tasks[1][1]["depends_on"] = ["AR-0001"]
        args.dependencies = ["AR-0002"]
        meta["depends_on"] = []
        with self.assertRaisesRegex(RuntimeError, "cycle"):
            apply(args, meta, tasks)
        args.expected_revision = 0
        with self.assertRaisesRegex(RuntimeError, "stale revision"):
            apply(args, meta, tasks)
        args.expected_revision = 1
        meta["status"] = "done"
        with self.assertRaisesRegex(RuntimeError, "inactive nonterminal"):
            apply(args, meta, tasks)

    def test_owner_lease_reason_and_reservations_fail_closed(self) -> None:
        self.make_task("AR-0001", status="blocked")
        self.make_task("AR-0002")
        tasks = CORE.all_tasks()
        meta = tasks[0][1]
        args = argparse.Namespace(
            task="AR-0001", expected_revision=1, dependencies=["AR-0002"], note="reason"
        )
        for field in ("owner", "claim_expires"):
            meta[field] = "present"
            with self.assertRaisesRegex(RuntimeError, "without a lease"):
                apply(args, meta, tasks)
            meta[field] = ""
        for reason in ("", " ", "x" * 513, "two\nlines"):
            args.note = reason
            with self.assertRaisesRegex(RuntimeError, "bounded single-line"):
                apply(args, meta, tasks)
        args.note = "reason"
        for target in ("require_no_execution_reservation",):
            with (
                patch.object(CORE, target, side_effect=RuntimeError("active execution")),
                self.assertRaisesRegex(RuntimeError, "active execution"),
            ):
                apply(args, meta, tasks)
        with (
            patch.object(
                CORE.retry_circuit,
                "require_no_live_reservation",
                side_effect=RuntimeError("live retry reservation"),
            ),
            self.assertRaisesRegex(RuntimeError, "live retry reservation"),
        ):
            apply(args, meta, tasks)
        self.assertEqual([], meta["depends_on"])

    def test_transitive_started_dependents_block_edits(self) -> None:
        path = self.make_task("AR-0001", status="blocked")
        self.make_task("AR-0002", status="planned")
        self.make_task("AR-0003", status="open", depends_on=["AR-0001"])
        self.make_task("AR-0004", status="open", depends_on=["AR-0003"])
        tasks = CORE.all_tasks()
        args = argparse.Namespace(
            task="AR-0001", expected_revision=1, dependencies=["AR-0002"], note="waiting"
        )
        before = path.read_bytes()
        for status in ("in_progress", "done", "cancelled", "superseded"):
            tasks[3][1]["status"] = status
            with self.subTest(status=status), self.assertRaisesRegex(RuntimeError, "AR-0004"):
                apply(args, tasks[0][1], tasks)
            self.assertEqual([], tasks[0][1]["depends_on"])
        tasks[3][1]["status"] = "open"
        tasks[3][1]["depends_on"] = []
        tasks[3][1]["superseded_by"] = "AR-0003"
        tasks[3][1]["status"] = "superseded"
        with self.assertRaisesRegex(RuntimeError, "AR-0004"):
            apply(args, tasks[0][1], tasks)
        self.assertEqual(before, path.read_bytes())

    def test_git_mutation_rejects_started_dependent_without_writes(self) -> None:
        path = self.make_task("AR-0001", status="blocked")
        self.make_task("AR-0002", status="planned")
        self.make_task("AR-0003", status="done", depends_on=["AR-0001"])
        before = path.read_bytes()
        args = argparse.Namespace(
            task="AR-0001", expected_revision=1, dependencies=["AR-0002"], note="waiting"
        )
        with self.assertRaisesRegex(RuntimeError, "active or terminal dependents"):
            CORE.mutate(args, "edit-dependencies")
        self.assertEqual(before, path.read_bytes())

    def test_git_cross_node_cycle_race_accepts_only_one_writer(self) -> None:
        self.make_task("AR-0001")
        self.make_task("AR-0002")
        context = multiprocessing.get_context("fork")
        start = context.Event()
        outcomes = context.Queue()
        workers = [
            context.Process(
                target=racing_graph_edit, args=(str(self.root), start, source, target, outcomes)
            )
            for source, target in (("AR-0001", "AR-0002"), ("AR-0002", "AR-0001"))
        ]
        for worker in workers:
            worker.start()
        start.set()
        results = [outcomes.get(timeout=10) for _ in workers]
        for worker in workers:
            worker.join(10)
            self.assertEqual(0, worker.exitcode)
        self.assertEqual(["accepted", "rejected"], sorted(item[0] for item in results))
        self.assertEqual([], CORE.graph_errors(CORE.all_tasks()))

    def test_private_reason_does_not_change_git_state(self) -> None:
        path = self.make_task("AR-0001", status="blocked")
        self.make_task("AR-0002")
        before = path.read_bytes()
        args = argparse.Namespace(
            task="AR-0001",
            expected_revision=1,
            dependencies=["AR-0002"],
            note="/".join(("", "home", "private-user", "secret")),
        )
        with self.assertRaisesRegex(RuntimeError, "absolute Linux home path"):
            CORE.mutate(args, "edit-dependencies")
        self.assertEqual(before, path.read_bytes())

    def test_git_mutation_and_rollback(self) -> None:
        path = self.make_task("AR-0001", status="blocked")
        self.make_task("AR-0002")
        args = argparse.Namespace(
            task="AR-0001",
            expected_revision=1,
            dependencies=["AR-0002"],
            note="waiting for dependency",
        )
        with patch.object(CORE, "commit", return_value=True):
            CORE.mutate(args, "edit-dependencies")
        _, updated, body = CORE.locate("AR-0001")
        self.assertEqual(["AR-0002"], updated["depends_on"])
        self.assertEqual(2, updated["task_revision"])
        self.assertIn("waiting for dependency", " ".join(body.split()))
        self.assertEqual([], CORE.generated_view_errors(CORE.all_tasks()))
        before = path.read_bytes()
        args.expected_revision = 2
        args.dependencies = []
        with (
            patch.object(CORE, "commit", side_effect=RuntimeError("injected")),
            self.assertRaisesRegex(RuntimeError, "injected"),
        ):
            CORE.mutate(args, "edit-dependencies")
        self.assertEqual(before, path.read_bytes())
        self.assertEqual([], CORE.generated_view_errors(CORE.all_tasks()))

    def test_git_race_has_one_winner(self) -> None:
        self.make_task("AR-0001", status="blocked")
        self.make_task("AR-0002")
        context = multiprocessing.get_context("fork")
        start = context.Event()
        outcomes = context.Queue()
        workers = [
            context.Process(target=racing_dependency_edit, args=(str(self.root), start, outcomes))
            for _ in range(2)
        ]
        for worker in workers:
            worker.start()
        start.set()
        results = [outcomes.get(timeout=10) for _ in workers]
        for worker in workers:
            worker.join(10)
            self.assertEqual(0, worker.exitcode)
        self.assertEqual(["accepted", "rejected"], sorted(item[0] for item in results))
        self.assertEqual(2, CORE.locate("AR-0001")[1]["task_revision"])
