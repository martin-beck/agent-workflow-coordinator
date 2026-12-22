# Copyright (C) Huawei Technologies Co., Ltd. 2026. All rights reserved.
# SPDX-License-Identifier: MIT
"""Git authority coverage for concurrent wrapped-command completion."""

import argparse
import json
import subprocess
import unittest
from unittest.mock import patch

import test_handoffctl
from test_handoffctl import CORE


class ConcurrentRunCases(test_handoffctl.HandoffTest):
    def test_release_waits_for_preflight_and_cannot_inherit_reservation(self) -> None:  # noqa: C901
        import threading

        path = self.make_task(
            status="in_progress", owner="worker-a", claim_expires="2099-01-01T00:00:00+00:00"
        )
        CORE.CONFIG.parent.mkdir(exist_ok=True)
        CORE.CONFIG.write_text("{}")
        prepared = threading.Event()
        continue_preparation = threading.Event()
        child_started = threading.Event()
        continue_child = threading.Event()
        errors: list[BaseException] = []

        def prepare(*_args: object) -> None:
            prepared.set()
            if not continue_preparation.wait(10):
                raise RuntimeError("test preflight timed out")

        def child(command: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
            child_started.set()
            if not continue_child.wait(10):
                raise RuntimeError("test subprocess timed out")
            return subprocess.CompletedProcess(command, 0)

        def run_command() -> None:
            try:
                CORE.cmd_run(argparse.Namespace(task="AR-0001", owner="worker-a", command=["one"]))
            except BaseException as error:
                errors.append(error)

        def release() -> None:
            try:
                CORE.mutate(
                    argparse.Namespace(task="AR-0001", owner="worker-a", status="open"),
                    "release",
                )
            except BaseException as error:
                errors.append(error)

        with (
            patch.object(CORE.subprocess, "run", side_effect=child),
            patch.object(CORE.al, "prepare", side_effect=prepare),
            patch.object(CORE, "commit", return_value=True),
            patch.object(CORE, "reconcile", return_value=True),
        ):
            running = threading.Thread(target=run_command)
            releasing = threading.Thread(target=release)
            running.start()
            try:
                self.assertTrue(prepared.wait(10))
                releasing.start()
                releasing.join(timeout=0.2)
                self.assertTrue(releasing.is_alive(), "release must wait for preflight")
                continue_preparation.set()
                self.assertTrue(child_started.wait(10))
                releasing.join(timeout=10)
                self.assertFalse(releasing.is_alive())
                self.assertEqual(1, len(errors))
                self.assertIn("RETRY_CIRCUIT_IN_PROGRESS", str(errors[0]))
            finally:
                continue_preparation.set()
                continue_child.set()
                running.join(timeout=10)
                if releasing.ident is not None:
                    releasing.join(timeout=10)
        self.assertFalse(running.is_alive())
        self.assertEqual("in_progress", CORE.read_task(path)[0]["status"])

    def test_claim_rejects_legacy_live_unbound_slot(self) -> None:
        path = self.make_task(status="open")
        meta, body = CORE.read_task(path)
        identity = CORE.retry_circuit.normalized_identity("a" * 64, None, [])
        CORE.retry_circuit.reserve(
            meta,
            identity,
            3,
            "b" * 32,
            "2026-09-08T00:00:00+00:00",
            "2098-01-01T00:00:00+00:00",
        )
        CORE.write_task(path, meta, body)
        args = argparse.Namespace(task="AR-0001", owner="worker-a", lease_minutes=10)
        with self.assertRaisesRegex(RuntimeError, "RETRY_CIRCUIT_IN_PROGRESS"):
            CORE.mutate(args, "claim")
        self.assertEqual("open", CORE.read_task(path)[0]["status"])

    def test_release_and_pause_reject_live_unbound_slot(self) -> None:
        path = self.make_task(
            status="in_progress", owner="worker-a", claim_expires="2099-01-01T00:00:00+00:00"
        )
        meta, body = CORE.read_task(path)
        identity = CORE.retry_circuit.normalized_identity("a" * 64, None, [])
        CORE.retry_circuit.reserve(
            meta,
            identity,
            3,
            "b" * 32,
            "2026-09-08T00:00:00+00:00",
            "2098-01-01T00:00:00+00:00",
        )
        CORE.write_task(path, meta, body)
        for kind in ("release", "pause"):
            args = argparse.Namespace(
                task="AR-0001",
                owner="worker-a",
                status="open",
                note="pause",
                expected_revision=meta["task_revision"],
            )
            with (
                self.subTest(kind=kind),
                self.assertRaisesRegex(RuntimeError, "RETRY_CIRCUIT_IN_PROGRESS"),
            ):
                CORE.mutate(args, kind)
        current, _ = CORE.read_task(path)
        self.assertEqual("worker-a", current["owner"])
        self.assertEqual("b" * 32, current["retry_circuit"]["reservations"][0]["id"])

    def test_git_identity_bound_completion_survives_other_task_revisions(self) -> None:
        path = self.make_task(
            status="in_progress", owner="worker-a", claim_expires="2099-01-01T00:00:00+00:00"
        )
        meta, body = CORE.read_task(path)
        identity = CORE.retry_circuit.normalized_identity("a" * 64, None, [])
        for reservation in ("1" * 32, "2" * 32):
            CORE.retry_circuit.reserve(
                meta,
                identity,
                3,
                reservation,
                "2026-09-08T00:00:00+00:00",
                "2098-01-01T00:00:00+00:00",
            )
            meta["task_revision"] += 1
        CORE.write_task(path, meta, body)
        with patch.object(CORE, "commit", return_value=True):
            for reservation, code in (("1" * 32, 0), ("2" * 32, 1)):
                args = argparse.Namespace(
                    task="AR-0001",
                    owner="worker-a",
                    retry_circuit_identity=identity,
                    retry_circuit_reservation=reservation,
                    autonomy_returncode=code,
                    retry_circuit_classification="EXIT",
                    retry_circuit_failure="EXIT" if code else None,
                    note="Recorded command completion.",
                    _session_trigger="run",
                )
                CORE.mutate(args, "retry-circuit-complete")
        recorded, _ = CORE.read_task(path)
        self.assertEqual(5, recorded["task_revision"])
        self.assertEqual(2, len(recorded["retry_circuit"]["completions"]))
        self.assertEqual([], recorded["retry_circuit"]["reservations"])
        with patch.object(CORE, "commit", return_value=True) as commit:
            self.assertIn("already recorded", str(CORE.mutate(args, "retry-circuit-complete")))
            commit.assert_not_called()
        self.assertEqual(5, CORE.read_task(path)[0]["task_revision"])

    def test_git_overlapping_runs_record_both_results_once(self) -> None:
        import concurrent.futures
        import threading

        path = self.make_task(
            status="in_progress", owner="worker-a", claim_expires="2099-01-01T00:00:00+00:00"
        )
        CORE.CONFIG.parent.mkdir(exist_ok=True)
        CORE.CONFIG.write_text("{}")
        barrier = threading.Barrier(2)

        def child(command: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
            barrier.wait(timeout=10)
            return subprocess.CompletedProcess(command, 0 if command == ["one"] else 1)

        def execute(command: str) -> int:
            return int(
                CORE.cmd_run(
                    argparse.Namespace(task="AR-0001", owner="worker-a", command=[command])
                )
            )

        with (
            patch.object(CORE.subprocess, "run", side_effect=child),
            patch.object(CORE.al, "policy", return_value=None),
            patch.object(CORE, "commit", return_value=True),
            patch.object(CORE, "reconcile", return_value=True),
            concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool,
        ):
            results = list(pool.map(execute, ("one", "two")))
        self.assertEqual([0, 1], results)
        meta, _ = CORE.read_task(path)
        self.assertEqual(2, len(meta["retry_circuit"]["completions"]))
        self.assertEqual([], meta["retry_circuit"]["reservations"])
        journal = [
            json.loads(line)
            for line in (CORE.RUNTIME / "command-results.jsonl").read_text().splitlines()
        ]
        self.assertEqual([0, 1], sorted(item["returncode"] for item in journal))
        self.assertEqual(
            {item["id"] for item in meta["retry_circuit"]["completions"]},
            {item["reservation_id"] for item in journal},
        )
        self.assertEqual(journal, CORE.legacy_command_results())

    def test_git_completion_failure_retains_the_exact_reservation(self) -> None:
        path = self.make_task(
            status="in_progress", owner="worker-a", claim_expires="2099-01-01T00:00:00+00:00"
        )
        meta, body = CORE.read_task(path)
        identity = CORE.retry_circuit.normalized_identity("a" * 64, None, [])
        CORE.retry_circuit.reserve(
            meta,
            identity,
            3,
            "1" * 32,
            "2026-09-08T00:00:00+00:00",
            "2098-01-01T00:00:00+00:00",
        )
        meta["task_revision"] += 1
        CORE.write_task(path, meta, body)
        args = argparse.Namespace(
            task="AR-0001",
            owner="worker-a",
            retry_circuit_identity=identity,
            retry_circuit_reservation="1" * 32,
            autonomy_returncode=0,
            retry_circuit_classification="EXIT",
            retry_circuit_failure=None,
            note="Recorded command completion.",
            _session_trigger="run",
        )
        with (
            patch.object(CORE, "commit", side_effect=RuntimeError("simulated precommit crash")),
            self.assertRaisesRegex(RuntimeError, "simulated precommit crash"),
        ):
            CORE.mutate(args, "retry-circuit-complete")
        unchanged = CORE.read_task(path)[0]
        self.assertEqual("1" * 32, unchanged["retry_circuit"]["reservations"][0]["id"])
        self.assertNotIn("completions", unchanged["retry_circuit"])

    def test_journal_rejects_malformed_reservation(self) -> None:
        from tools import command_results

        with self.assertRaisesRegex(ValueError, "reservation is invalid"):
            command_results.append_file(
                CORE.RUNTIME,
                "AR-0001",
                "worker-a",
                "a" * 64,
                0,
                "EXIT",
                "2026-09-08",
                "invalid",
            )
        command_results.append_file(
            CORE.RUNTIME,
            "AR-0001",
            "worker-a",
            "a" * 64,
            0,
            "EXIT",
            "2026-09-08",
            "b" * 32,
        )
        path = CORE.RUNTIME / "command-results.jsonl"
        record = json.loads(path.read_text())
        record["reservation_id"] = "invalid"
        path.write_text(json.dumps(record) + "\n")
        with self.assertRaisesRegex(RuntimeError, "journal reservation"):
            command_results.load_file(CORE.RUNTIME)

    def test_journal_accepts_legacy_and_reserved_results_together(self) -> None:
        from tools import command_results

        command_results.append_file(
            CORE.RUNTIME, "AR-0001", "worker-a", "a" * 64, 0, "EXIT", "2026-09-08"
        )
        command_results.append_file(
            CORE.RUNTIME,
            "AR-0001",
            "worker-a",
            "a" * 64,
            1,
            "EXIT",
            "2026-09-08",
            "b" * 32,
        )
        legacy, reserved = command_results.load_file(CORE.RUNTIME)
        self.assertNotIn("reservation_id", legacy)
        self.assertEqual("b" * 32, reserved["reservation_id"])

    def test_completion_atomically_accounts_and_is_idempotent(self) -> None:
        path = self.make_task(
            status="in_progress", owner="worker-a", claim_expires="2099-01-01T00:00:00+00:00"
        )
        meta, body = CORE.read_task(path)
        identity = CORE.retry_circuit.normalized_identity("a" * 64, None, [])
        CORE.retry_circuit.reserve(
            meta,
            identity,
            3,
            "1" * 32,
            "2026-09-08T00:00:00+00:00",
            "2098-01-01T00:00:00+00:00",
        )
        meta["task_revision"] += 1
        CORE.write_task(path, meta, body)
        args = argparse.Namespace(
            task="AR-0001",
            owner="worker-a",
            retry_circuit_identity=identity,
            retry_circuit_reservation="1" * 32,
            autonomy_returncode=0,
            retry_circuit_classification="EXIT",
            retry_circuit_failure=None,
            autonomy_limits_policy={},
            note="Recorded command completion.",
            _session_trigger="run",
        )

        def account(_args: object, value: dict[str, object], _policy: object, _at: object) -> str:
            value["next_action"] = "Accounted once"
            return "accounted"

        with (
            patch.object(CORE, "commit", return_value=True),
            patch.object(CORE.al, "apply_record", side_effect=account) as accounting,
        ):
            CORE.mutate(args, "retry-circuit-complete")
            CORE.mutate(args, "retry-circuit-complete")
        accounting.assert_called_once()
        self.assertEqual("Accounted once", CORE.read_task(path)[0]["next_action"])


def load_tests(
    _loader: unittest.TestLoader, _standard: unittest.TestSuite, _pattern: str | None
) -> unittest.TestSuite:
    suite = unittest.TestSuite()
    for name in ConcurrentRunCases.__dict__:
        if name.startswith("test_"):
            suite.addTest(ConcurrentRunCases(name))
    return suite
