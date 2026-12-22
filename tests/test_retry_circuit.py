# Copyright (C) Huawei Technologies Co., Ltd. 2026. All rights reserved.
# SPDX-License-Identifier: MIT
"""Contract coverage for bounded retry-circuit admission and recovery."""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import json
import multiprocessing
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import jsonschema

from tools import retry_circuit, run_command

NOW = "2026-10-13T12:00:00+00:00"
LATER = "2026-10-13T12:02:00+00:00"


def reserve_in_independent_process(state_path: str, launches_path: str, identity: str) -> None:
    """Attempt one atomic pre-launch reservation from an independent process."""
    path = Path(state_path)
    with path.open("r+", encoding="utf-8") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        meta = json.load(handle)
        try:
            retry_circuit.reserve(
                meta,
                identity,
                3,
                multiprocessing.current_process().name[-1] * 32,
                NOW,
                "2026-10-13T12:01:01+00:00",
            )
        except RuntimeError:
            return
        handle.seek(0)
        json.dump(meta, handle, sort_keys=True)
        handle.truncate()
    with Path(launches_path).open("a", encoding="utf-8") as launches:
        launches.write("launched\n")


def cleanup_and_reserve_in_independent_process(
    state_path: str, launches_path: str, identity: str
) -> None:
    """Represent a later good worker recovering capacity after worker crashes."""
    path = Path(state_path)
    with path.open("r+", encoding="utf-8") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        meta = json.load(handle)
        retry_circuit.reserve(
            meta,
            identity,
            3,
            "f" * 32,
            LATER,
            "2026-10-13T12:03:00+00:00",
        )
        handle.seek(0)
        json.dump(meta, handle, sort_keys=True)
        handle.truncate()
    with Path(launches_path).open("a", encoding="utf-8") as launches:
        launches.write("recovered-launch\n")


class FailingRunRuntime:
    ROOT = object()
    retry_circuit = retry_circuit

    def __init__(self) -> None:
        self.meta: retry_circuit.Meta = {
            "id": "AR-0001",
            "owner": "worker",
            "status": "in_progress",
            "claim_expires": "2026-10-13T13:00:00+00:00",
            "task_revision": 2,
        }
        self.calls: list[str] = []

    def task_execution_locked(
        self, *_args: object, **_kwargs: object
    ) -> contextlib.AbstractContextManager[None]:
        return contextlib.nullcontext()

    def _cmd_run_fenced(
        self, args: argparse.Namespace
    ) -> tuple[object, str, float, bool, int, str | None, int | None]:
        identity = retry_circuit.normalized_identity("a" * 64, None, [])
        args.retry_circuit_identity = identity
        args.retry_circuit_reservation = "b" * 32
        retry_circuit.reserve(
            self.meta,
            identity,
            3,
            args.retry_circuit_reservation,
            NOW,
            "2026-10-13T12:01:01+00:00",
        )
        self.meta["task_revision"] += 1
        args.retry_circuit_resolution_revision = self.meta["task_revision"]
        return object(), "a" * 64, 1.0, False, 1, None, None

    def append_command_result(self, *_args: object) -> None:
        self.calls.append("journal")

    def locate(self, _task: str) -> tuple[None, retry_circuit.Meta, str]:
        return None, self.meta, ""

    def mutate(self, args: argparse.Namespace, kind: str, _policy: object) -> None:
        self.calls.append(kind)
        if kind == "retry-circuit-complete":
            retry_circuit.completion(args, self.meta, NOW)
        self.meta["task_revision"] += 1

    def backend_selection(self) -> dict[str, str]:
        return {"backend": "sqlite"}

    def now(self) -> str:
        return NOW

    def require_policy_unchanged(self, *_args: object) -> None:
        self.calls.append("policy")

    def reconcile(self, **_kwargs: object) -> None:
        self.calls.append("reconcile")

    class PostCommandReconcileError(RuntimeError):
        pass


class BoundRunRuntime(FailingRunRuntime):
    """Exercise the pre-existing bound execution envelope completion order."""

    def _cmd_run_fenced(
        self, _args: argparse.Namespace
    ) -> tuple[object, str, float, bool, int, str, int]:
        return object(), "a" * 64, 1.0, False, 0, "c" * 32, 2

    def mutate(self, _args: argparse.Namespace, kind: str, _policy: object) -> None:
        self.calls.append(kind)
        self.meta["task_revision"] += 1


class InterveningMutationRuntime(FailingRunRuntime):
    """Simulate an owner mutation while an unbound child is running."""

    def _cmd_run_fenced(
        self, args: argparse.Namespace
    ) -> tuple[object, str, float, bool, int, str | None, int | None]:
        result = super()._cmd_run_fenced(args)
        self.meta["task_revision"] += 1
        return result


class RetryCircuitTests(unittest.TestCase):
    def setUp(self) -> None:
        self.meta: retry_circuit.Meta = {"id": "AR-0001", "task_revision": 2}
        self.identity = retry_circuit.normalized_identity("a" * 64, "test", ["tests"])

    def _failure(self, revision: int, at: str) -> str:
        self.meta["task_revision"] = revision
        return retry_circuit.record_failure(self.meta, self.identity, "EXIT", 3, at)

    def test_completion_receipts_fence_owner_expiry_identity_and_duplicates(self) -> None:
        meta: retry_circuit.Meta = {
            "id": "AR-0001",
            "owner": "worker",
            "status": "in_progress",
            "claim_expires": "2026-10-13T13:00:00+00:00",
            "task_revision": 2,
        }
        for reservation in ("a" * 32, "b" * 32):
            retry_circuit.reserve(meta, self.identity, 3, reservation, NOW, LATER)
            meta["task_revision"] += 1

        def result(reservation: str, code: int) -> argparse.Namespace:
            return argparse.Namespace(
                retry_circuit_reservation=reservation,
                retry_circuit_identity=self.identity,
                owner="worker",
                autonomy_returncode=code,
                retry_circuit_classification="EXIT",
                retry_circuit_failure="EXIT" if code else None,
            )

        first = result("a" * 32, 0)
        self.assertIn("Recorded", retry_circuit.completion(first, meta, NOW))
        meta["task_revision"] += 1
        self.assertEqual("already recorded", retry_circuit.completion(first, meta, NOW))
        with self.assertRaisesRegex(RuntimeError, "conflicts"):
            retry_circuit.completion(result("a" * 32, 1), meta, NOW)
        second = result("b" * 32, 1)
        with self.assertRaisesRegex(RuntimeError, "active task owner"):
            retry_circuit.completion(
                argparse.Namespace(**{**vars(second), "owner": "other"}), meta, NOW
            )
        with self.assertRaisesRegex(RuntimeError, "expired"):
            retry_circuit.completion(second, meta, LATER)
        self.assertIn("Recorded", retry_circuit.completion(second, meta, NOW))
        retry_circuit.validate(meta["retry_circuit"])
        self.assertEqual(2, len(meta["retry_circuit"]["completions"]))
        self.assertEqual(1, len(meta["retry_circuit"]["attempts"]))

    def test_completion_schema_accepts_receipts_and_rejects_extra_fields(self) -> None:
        schema = json.loads(
            (Path(__file__).resolve().parents[1] / "schema/task-record.schema.json").read_text()
        )["properties"]["retry_circuit"]
        state = retry_circuit.empty()
        state["completions"] = [
            {
                "id": "a" * 32,
                "identity": self.identity,
                "owner": "worker",
                "returncode": 0,
                "classification": "EXIT",
            }
        ]
        jsonschema.validate(state, schema)
        retry_circuit.validate(state)
        state["completions"][0]["output"] = "private data"
        with self.assertRaises(jsonschema.ValidationError):
            jsonschema.validate(state, schema)
        with self.assertRaisesRegex(ValueError, "completion"):
            retry_circuit.validate(state)

    def test_completion_rejects_invalid_results_and_duplicate_reservations(self) -> None:
        meta: retry_circuit.Meta = {
            "id": "AR-0001",
            "owner": "worker",
            "status": "in_progress",
            "claim_expires": LATER,
            "task_revision": 2,
        }
        retry_circuit.reserve(meta, self.identity, 3, "a" * 32, NOW, LATER)
        valid = {
            "retry_circuit_reservation": "a" * 32,
            "retry_circuit_identity": self.identity,
            "owner": "worker",
            "autonomy_returncode": 0,
            "retry_circuit_classification": "EXIT",
            "retry_circuit_failure": None,
        }
        for changes, error in (
            ({"autonomy_returncode": True}, "result is invalid"),
            ({"retry_circuit_classification": "OTHER"}, "result is invalid"),
            ({"retry_circuit_failure": "EXIT"}, "classification"),
            (
                {
                    "retry_circuit_classification": "SUBPROCESS_TIMEOUT",
                    "autonomy_returncode": 1,
                    "retry_circuit_failure": "SUBPROCESS_TIMEOUT",
                },
                "timeout",
            ),
            ({"retry_circuit_identity": "sha256:" + "b" * 64}, "not current"),
            ({"retry_circuit_reservation": "b" * 32}, "not current"),
        ):
            with self.subTest(changes=changes), self.assertRaisesRegex(RuntimeError, error):
                retry_circuit.completion(argparse.Namespace(**(valid | changes)), meta, NOW)
        bad = dict(meta["retry_circuit"])
        bad["completions"] = [
            {
                "id": "a" * 32,
                "identity": self.identity,
                "owner": "worker",
                "returncode": 0,
                "classification": "EXIT",
            }
        ]
        with self.assertRaisesRegex(ValueError, "live reservation"):
            retry_circuit.validate(bad)
        retry_circuit.completion(argparse.Namespace(**valid), meta, NOW)
        meta["owner"] = "other"
        with self.assertRaisesRegex(RuntimeError, "active task owner"):
            retry_circuit.completion(argparse.Namespace(**valid), meta, NOW)

    def test_completion_metadata_malformed_entries_are_rejected(self) -> None:
        record = {
            "id": "a" * 32,
            "identity": self.identity,
            "owner": "worker",
            "returncode": 0,
            "classification": "EXIT",
        }
        invalid = [
            None,
            {},
            record | {"id": "bad"},
            record | {"identity": "bad"},
            record | {"owner": ""},
            record | {"owner": None},
            record | {"returncode": True},
            record | {"classification": "other"},
            record | {"unexpected": "value"},
        ]
        for item in invalid:
            state = retry_circuit.empty()
            state["completions"] = [item]
            with self.subTest(item=item), self.assertRaises(ValueError):
                retry_circuit.validate(state)
        state = retry_circuit.empty()
        state["completions"] = [record, record]
        with self.assertRaisesRegex(ValueError, "duplicated"):
            retry_circuit.validate(state)
        state["completions"] = [record] * 65
        with self.assertRaisesRegex(ValueError, "completions are invalid"):
            retry_circuit.validate(state)

    def test_completion_owner_expiry_and_failure_classification(self) -> None:
        meta: retry_circuit.Meta = {
            "id": "AR-0001",
            "owner": "worker",
            "status": "in_progress",
            "claim_expires": LATER,
            "task_revision": 2,
        }
        identity = self.identity
        retry_circuit.reserve(meta, identity, 3, "a" * 32, NOW, "2026-10-13T12:03:00+00:00")
        base = {
            "retry_circuit_reservation": "a" * 32,
            "retry_circuit_identity": identity,
            "owner": "worker",
            "autonomy_returncode": 124,
            "retry_circuit_classification": "SUBPROCESS_TIMEOUT",
            "retry_circuit_failure": "SUBPROCESS_TIMEOUT",
        }
        with self.assertRaisesRegex(RuntimeError, "unexpired owner"):
            retry_circuit.completion(argparse.Namespace(**base), meta, LATER)
        retry_circuit.completion(argparse.Namespace(**base), meta, NOW)
        self.assertEqual("SUBPROCESS_TIMEOUT", meta["retry_circuit"]["attempts"][-1]["failure"])
        meta["task_revision"] += 1
        retry_circuit.reserve(meta, identity, 3, "b" * 32, NOW, LATER)
        retry = base | {
            "retry_circuit_reservation": "b" * 32,
            "autonomy_returncode": 75,
            "retry_circuit_classification": "EXIT",
            "retry_circuit_failure": "RETRYABLE",
        }
        retry_circuit.completion(argparse.Namespace(**retry), meta, NOW)
        self.assertEqual("RETRYABLE", meta["retry_circuit"]["attempts"][-1]["failure"])

    def test_completion_disposition_and_retry_recovery_paths(self) -> None:
        meta: retry_circuit.Meta = {
            "id": "AR-0001",
            "owner": "worker",
            "status": "in_progress",
            "claim_expires": LATER,
            "task_revision": 2,
        }
        for index in range(3):
            reservation = str(index + 1) * 32
            retry_circuit.reserve(meta, self.identity, 3, reservation, NOW, LATER)
            meta["task_revision"] += 1
            result = argparse.Namespace(
                retry_circuit_reservation=reservation,
                retry_circuit_identity=self.identity,
                owner="worker",
                autonomy_returncode=1,
                retry_circuit_classification="EXIT",
                retry_circuit_failure="EXIT",
            )
            retry_circuit.completion(result, meta, NOW)
            meta["task_revision"] += 1
        with self.assertRaisesRegex(RuntimeError, "RETRY_CIRCUIT_OPEN"):
            retry_circuit.admit(meta, self.identity)
        retry_circuit.recover(meta, self.identity, "changed-approach", "retry safely", NOW)
        retry_circuit.admit(meta, self.identity)
        retry_circuit.validate(meta["retry_circuit"])

    def test_completion_receipt_validation_edge_cases(self) -> None:
        record = {
            "id": "a" * 32,
            "identity": self.identity,
            "owner": "worker",
            "returncode": 0,
            "classification": "EXIT",
        }
        cases: list[dict[str, object]] = [
            {"id": 12},
            {"identity": None},
            {"owner": 42},
            {"returncode": "0"},
            {"returncode": None},
            {"classification": None},
        ]
        for changes in cases:
            state = retry_circuit.empty()
            state["completions"] = [record | changes]
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                retry_circuit.validate(state)

    def test_completion_receipts_stay_bounded_after_many_runs(self) -> None:
        meta: retry_circuit.Meta = {
            "id": "AR-0001",
            "owner": "worker",
            "status": "in_progress",
            "claim_expires": LATER,
            "task_revision": 2,
        }
        for index in range(70):
            reservation = f"{index:032x}"
            retry_circuit.reserve(meta, self.identity, 3, reservation, NOW, LATER)
            meta["task_revision"] += 1
            args = argparse.Namespace(
                retry_circuit_reservation=reservation,
                retry_circuit_identity=self.identity,
                owner="worker",
                autonomy_returncode=0,
                retry_circuit_classification="EXIT",
                retry_circuit_failure=None,
            )
            retry_circuit.completion(args, meta, NOW)
            meta["task_revision"] += 1
        self.assertEqual(64, len(meta["retry_circuit"]["completions"]))
        retry_circuit.validate(meta["retry_circuit"])

    def test_completion_validates_all_receipt_fields_and_conflicts(self) -> None:
        state = retry_circuit.empty()
        record = {
            "id": "a" * 32,
            "identity": self.identity,
            "owner": "worker",
            "returncode": 0,
            "classification": "EXIT",
        }
        for field in tuple(record):
            altered = dict(record)
            del altered[field]
            state["completions"] = [altered]
            with self.subTest(field=field), self.assertRaises(ValueError):
                retry_circuit.validate(state)
        state["completions"] = [record]
        state["extra"] = "unexpected"
        with self.assertRaisesRegex(ValueError, "fields are not exact"):
            retry_circuit.validate(state)

    def test_completion_replay_result_remains_available_after_lease_expiry(self) -> None:
        meta: retry_circuit.Meta = {
            "id": "AR-0001",
            "owner": "worker",
            "status": "in_progress",
            "claim_expires": LATER,
            "task_revision": 2,
        }
        retry_circuit.reserve(meta, self.identity, 3, "a" * 32, NOW, LATER)
        args = argparse.Namespace(
            retry_circuit_reservation="a" * 32,
            retry_circuit_identity=self.identity,
            owner="worker",
            autonomy_returncode=0,
            retry_circuit_classification="EXIT",
            retry_circuit_failure=None,
        )
        retry_circuit.completion(args, meta, NOW)
        self.assertEqual("already recorded", retry_circuit.completion(args, meta, LATER))

    def test_completion_record_validation_timeout_and_retryable_codes(self) -> None:
        base = {
            "retry_circuit_reservation": "a" * 32,
            "retry_circuit_identity": self.identity,
            "owner": "worker",
            "autonomy_returncode": 124,
            "retry_circuit_classification": "SUBPROCESS_TIMEOUT",
            "retry_circuit_failure": "SUBPROCESS_TIMEOUT",
        }
        self.assertEqual(
            "SUBPROCESS_TIMEOUT",
            retry_circuit.completion_record(argparse.Namespace(**base))["classification"],
        )
        valid_retry = base | {
            "autonomy_returncode": 75,
            "retry_circuit_classification": "EXIT",
            "retry_circuit_failure": "RETRYABLE",
        }
        self.assertEqual(
            75, retry_circuit.completion_record(argparse.Namespace(**valid_retry))["returncode"]
        )
        with self.assertRaisesRegex(RuntimeError, "classification"):
            retry_circuit.completion_record(
                argparse.Namespace(**(valid_retry | {"retry_circuit_failure": "EXIT"}))
            )

    def test_completion_preserves_abandoned_slots_for_audit(self) -> None:
        meta: retry_circuit.Meta = {
            "id": "AR-0001",
            "owner": "worker",
            "status": "in_progress",
            "claim_expires": "2026-10-13T13:00:00+00:00",
            "task_revision": 2,
        }
        retry_circuit.reserve(meta, self.identity, 3, "a" * 32, NOW, LATER)
        self.assertEqual(1, retry_circuit.cleanup_expired(meta, LATER))
        meta["task_revision"] += 1
        retry_circuit.reserve(meta, self.identity, 3, "b" * 32, LATER, "2026-10-13T12:03:00+00:00")
        args = argparse.Namespace(
            retry_circuit_reservation="b" * 32,
            retry_circuit_identity=self.identity,
            owner="worker",
            autonomy_returncode=0,
            retry_circuit_classification="EXIT",
            retry_circuit_failure=None,
        )
        retry_circuit.completion(args, meta, LATER)
        self.assertEqual("a" * 32, meta["retry_circuit"]["abandoned"][0]["id"])
        retry_circuit.validate(meta["retry_circuit"])

    def test_completion_rejects_reuse_of_a_recorded_reservation_id(self) -> None:
        meta: retry_circuit.Meta = {
            "id": "AR-0001",
            "owner": "worker",
            "status": "in_progress",
            "claim_expires": LATER,
            "task_revision": 2,
        }
        retry_circuit.reserve(meta, self.identity, 3, "a" * 32, NOW, LATER)
        args = argparse.Namespace(
            retry_circuit_reservation="a" * 32,
            retry_circuit_identity=self.identity,
            owner="worker",
            autonomy_returncode=0,
            retry_circuit_classification="EXIT",
            retry_circuit_failure=None,
        )
        retry_circuit.completion(args, meta, NOW)
        with self.assertRaisesRegex(ValueError, "live reservation"):
            retry_circuit.reserve(meta, self.identity, 3, "a" * 32, NOW, LATER)

    def test_reservation_rechecks_owner_lease_at_mutation(self) -> None:
        meta: retry_circuit.Meta = {
            "id": "AR-0001",
            "owner": "worker",
            "status": "in_progress",
            "claim_expires": NOW,
            "task_revision": 2,
        }
        args = argparse.Namespace(
            owner="worker",
            expected_revision=2,
            retry_circuit_identity=self.identity,
            retry_window=3,
            retry_circuit_reservation="a" * 32,
            retry_circuit_expires_at=LATER,
        )
        with self.assertRaisesRegex(RuntimeError, "unexpired owner lease"):
            retry_circuit.apply_reserve(args, meta, NOW)
        self.assertNotIn("retry_circuit", meta)

    def test_completion_failure_keeps_other_live_reservations(self) -> None:
        meta: retry_circuit.Meta = {
            "id": "AR-0001",
            "owner": "worker",
            "status": "in_progress",
            "claim_expires": LATER,
            "task_revision": 2,
        }
        for token in ("a" * 32, "b" * 32):
            retry_circuit.reserve(meta, self.identity, 3, token, NOW, LATER)
            meta["task_revision"] += 1
        args = argparse.Namespace(
            retry_circuit_reservation="a" * 32,
            retry_circuit_identity=self.identity,
            owner="worker",
            autonomy_returncode=1,
            retry_circuit_classification="EXIT",
            retry_circuit_failure="EXIT",
        )
        retry_circuit.completion(args, meta, NOW)
        self.assertEqual("b" * 32, meta["retry_circuit"]["reservations"][0]["id"])
        self.assertEqual("EXIT", meta["retry_circuit"]["attempts"][0]["failure"])

    def test_completion_tampering_never_clears_the_reservation(self) -> None:
        meta: retry_circuit.Meta = {
            "id": "AR-0001",
            "owner": "worker",
            "status": "in_progress",
            "claim_expires": LATER,
            "task_revision": 2,
        }
        retry_circuit.reserve(meta, self.identity, 3, "a" * 32, NOW, LATER)
        valid = {
            "retry_circuit_reservation": "a" * 32,
            "retry_circuit_identity": self.identity,
            "owner": "worker",
            "autonomy_returncode": 0,
            "retry_circuit_classification": "EXIT",
            "retry_circuit_failure": None,
        }
        for field, value in (
            ("owner", "other"),
            ("retry_circuit_identity", "sha256:" + "b" * 64),
            ("retry_circuit_reservation", "b" * 32),
        ):
            with self.subTest(field=field), self.assertRaises(RuntimeError):
                retry_circuit.completion(argparse.Namespace(**(valid | {field: value})), meta, NOW)
            self.assertEqual("a" * 32, meta["retry_circuit"]["reservations"][0]["id"])

    def test_completion_timeout_must_have_a_timeout_exit_code(self) -> None:
        args = argparse.Namespace(
            retry_circuit_reservation="a" * 32,
            retry_circuit_identity=self.identity,
            owner="worker",
            autonomy_returncode=0,
            retry_circuit_classification="SUBPROCESS_TIMEOUT",
            retry_circuit_failure=None,
        )
        with self.assertRaisesRegex(RuntimeError, "timeout has an invalid return code"):
            retry_circuit.completion_record(args)

    def test_completion_keeps_failure_history_after_later_success(self) -> None:
        meta: retry_circuit.Meta = {
            "id": "AR-0001",
            "owner": "worker",
            "status": "in_progress",
            "claim_expires": LATER,
            "task_revision": 2,
        }
        for token, code in (("a" * 32, 1), ("b" * 32, 0)):
            retry_circuit.reserve(meta, self.identity, 3, token, NOW, LATER)
            meta["task_revision"] += 1
            args = argparse.Namespace(
                retry_circuit_reservation=token,
                retry_circuit_identity=self.identity,
                owner="worker",
                autonomy_returncode=code,
                retry_circuit_classification="EXIT",
                retry_circuit_failure="EXIT" if code else None,
            )
            retry_circuit.completion(args, meta, NOW)
            meta["task_revision"] += 1
        self.assertEqual(1, len(meta["retry_circuit"]["attempts"]))
        self.assertEqual(2, len(meta["retry_circuit"]["completions"]))

    def test_completion_attributes_failure_to_reserved_progress(self) -> None:
        meta: retry_circuit.Meta = {
            "id": "AR-0001",
            "owner": "worker",
            "status": "in_progress",
            "claim_expires": LATER,
            "task_revision": 2,
        }
        old_progress = retry_circuit.progress_digest(meta)
        retry_circuit.reserve(meta, self.identity, 3, "a" * 32, NOW, LATER)
        meta["task_revision"] += 1
        meta["checkpoint_commit"] = "c" * 40
        args = argparse.Namespace(
            retry_circuit_reservation="a" * 32,
            retry_circuit_identity=self.identity,
            owner="worker",
            autonomy_returncode=1,
            retry_circuit_classification="EXIT",
            retry_circuit_failure="EXIT",
        )
        retry_circuit.completion(args, meta, NOW)
        self.assertNotEqual(old_progress, retry_circuit.progress_digest(meta))
        self.assertEqual(old_progress, meta["retry_circuit"]["attempts"][0]["progress_digest"])

    def test_old_progress_completion_does_not_replace_current_hold(self) -> None:
        meta: retry_circuit.Meta = {
            "id": "AR-0001",
            "owner": "worker",
            "status": "in_progress",
            "claim_expires": LATER,
            "task_revision": 2,
        }
        retry_circuit.record_failure(meta, self.identity, "EXIT", 3, NOW)
        meta["task_revision"] += 1
        retry_circuit.record_failure(meta, self.identity, "EXIT", 3, NOW)
        meta["task_revision"] += 1
        retry_circuit.reserve(meta, self.identity, 3, "a" * 32, NOW, LATER)
        meta["task_revision"] += 1
        meta["checkpoint_commit"] = "c" * 40
        other = retry_circuit.normalized_identity("b" * 64, None, [])
        for _ in range(3):
            retry_circuit.record_failure(meta, other, "EXIT", 3, NOW)
            meta["task_revision"] += 1
        args = argparse.Namespace(
            retry_circuit_reservation="a" * 32,
            retry_circuit_identity=self.identity,
            owner="worker",
            autonomy_returncode=1,
            retry_circuit_classification="EXIT",
            retry_circuit_failure="EXIT",
        )
        retry_circuit.completion(args, meta, NOW)
        self.assertEqual(other, meta["retry_circuit"]["hold"]["identity"])
        with self.assertRaisesRegex(RuntimeError, "RETRY_CIRCUIT_OPEN"):
            retry_circuit.admit(meta, other)

    def test_completion_rejects_all_expired_or_malformed_claims(self) -> None:
        meta: retry_circuit.Meta = {
            "id": "AR-0001",
            "owner": "worker",
            "status": "in_progress",
            "claim_expires": LATER,
            "task_revision": 2,
        }
        retry_circuit.reserve(meta, self.identity, 3, "a" * 32, NOW, LATER)
        args = argparse.Namespace(
            retry_circuit_reservation="a" * 32,
            retry_circuit_identity=self.identity,
            owner="worker",
            autonomy_returncode=0,
            retry_circuit_classification="EXIT",
            retry_circuit_failure=None,
        )
        for expiry in ("", "not-a-date", "2026-10-13T12:01:00", NOW):
            meta["claim_expires"] = expiry
            with self.subTest(expiry=expiry), self.assertRaises((RuntimeError, ValueError)):
                retry_circuit.completion(args, meta, NOW)

    def test_normalized_identity_is_stable_and_never_retains_argv(self) -> None:
        first = retry_circuit.normalized_identity("a" * 64, "test", ["src", "tests"])
        second = retry_circuit.normalized_identity("a" * 64, "test", ["tests", "src"])
        self.assertEqual(first, second)
        with self.assertRaisesRegex(ValueError, "scope"):
            retry_circuit.normalized_identity("a" * 64, "test", ["../escape"])

    def test_bounded_unchanged_failures_open_and_hold_the_exact_identity(self) -> None:
        self.assertIn("1/3", self._failure(2, "one"))
        self.assertIn("2/3", self._failure(3, "two"))
        self.assertIn("opened", self._failure(4, "three"))
        with self.assertRaisesRegex(RuntimeError, "RETRY_CIRCUIT_OPEN"):
            retry_circuit.admit(self.meta, self.identity)
        other = retry_circuit.normalized_identity("b" * 64, "test", ["tests"])
        retry_circuit.admit(self.meta, other)

    def test_changed_durable_progress_reopens_without_erasing_auditable_hold(self) -> None:
        for revision in range(2, 5):
            self._failure(revision, str(revision))
        self.meta["checkpoint_commit"] = "c" * 40
        retry_circuit.admit(self.meta, self.identity)
        self.assertIsNotNone(self.meta["retry_circuit"]["hold"])

    def test_recovery_routes_are_explicit_and_checkpoint_requires_checkpoint(self) -> None:
        for revision in range(2, 5):
            self._failure(revision, str(revision))
        self.meta["task_revision"] = 5
        with self.assertRaisesRegex(RuntimeError, "recorded checkpoint"):
            retry_circuit.recover(self.meta, self.identity, "checkpoint", "saved", "four")
        self.assertIn(
            "changed-approach",
            retry_circuit.recover(
                self.meta, self.identity, "changed-approach", "use a new fixture", "five"
            ),
        )
        retry_circuit.admit(self.meta, self.identity)
        self.assertEqual("changed-approach", self.meta["retry_circuit"]["recoveries"][-1]["kind"])
        self.meta["task_revision"] = 6
        self.assertIn(
            "Reserved retry circuit launch slot",
            retry_circuit.reserve(
                self.meta,
                self.identity,
                3,
                "c" * 32,
                "2026-10-13T12:00:00+00:00",
                "2026-10-13T12:01:01+00:00",
            ),
        )
        self.assertEqual(3, len(self.meta["retry_circuit"]["attempts"]))

    def test_malicious_tampering_and_window_changes_fail_closed(self) -> None:
        self._failure(2, "one")
        self.meta["task_revision"] = 3
        with self.assertRaisesRegex(RuntimeError, "window changed"):
            retry_circuit.record_failure(self.meta, self.identity, "EXIT", 4, "two")
        corrupted = dict(self.meta["retry_circuit"])
        corrupted["attempts"] = []
        with self.assertRaisesRegex(ValueError, "attempts"):
            retry_circuit.validate(corrupted)

    def test_recovery_apply_fences_owner_revision_and_attempt_identity(self) -> None:
        meta: retry_circuit.Meta = {
            "id": "AR-0001",
            "owner": "worker",
            "status": "in_progress",
            "task_revision": 2,
        }
        for revision in range(2, 5):
            meta["task_revision"] = revision
            retry_circuit.record_failure(meta, self.identity, "EXIT", 3, str(revision))
        meta["task_revision"] = 5
        args = argparse.Namespace(
            owner="worker",
            expected_revision=5,
            attempt=self.identity,
            retry_circuit_action="retry-exception",
            reason="known transient test provider failure",
        )
        self.assertIn("recovered", retry_circuit.apply(args, meta, "now"))
        args.owner = "other"
        with self.assertRaisesRegex(RuntimeError, "active task owner"):
            retry_circuit.apply(args, meta, "later")

    def test_recovery_apply_rejects_an_unrelated_live_reservation(self) -> None:
        meta: retry_circuit.Meta = {
            "id": "AR-0001",
            "owner": "worker",
            "status": "in_progress",
            "task_revision": 2,
        }
        for revision in range(2, 5):
            meta["task_revision"] = revision
            retry_circuit.record_failure(meta, self.identity, "EXIT", 3, str(revision))
        meta["task_revision"] = 5
        other = retry_circuit.normalized_identity("b" * 64, "test", ["tests"])
        retry_circuit.reserve(meta, other, 3, "b" * 32, NOW, "2026-10-13T12:01:01+00:00")
        args = argparse.Namespace(
            owner="worker",
            expected_revision=5,
            attempt=self.identity,
            retry_circuit_action="retry-exception",
            reason="separate command remains live",
        )
        with self.assertRaisesRegex(RuntimeError, "live unbound retry reservation"):
            retry_circuit.apply(args, meta, NOW)

    def test_parser_requires_fenced_recovery_arguments(self) -> None:
        parser = argparse.ArgumentParser()
        commands = parser.add_subparsers(dest="command", required=True)
        retry_circuit.add_command_parser(commands)
        values = parser.parse_args(
            [
                "retry-circuit",
                "changed-approach",
                "AR-0001",
                "--owner",
                "worker",
                "--expected-revision",
                "2",
                "--attempt",
                self.identity,
                "--reason",
                "new method",
            ]
        )
        self.assertEqual("changed-approach", values.retry_circuit_action)
        with self.assertRaises(SystemExit):
            parser.parse_args(["retry-circuit", "retry-exception", "AR-0001"])

    def test_nonzero_wrapped_command_records_before_ordinary_completion_update(self) -> None:
        runtime = FailingRunRuntime()
        result = run_command.cmd_run(
            runtime,
            argparse.Namespace(
                task="AR-0001",
                owner="worker",
                command=["false"],
                command_class=None,
                scope_path=[],
                retry_window=3,
            ),
        )
        self.assertEqual(1, result)
        self.assertEqual(
            ["journal", "retry-circuit-complete", "policy", "reconcile"], runtime.calls
        )
        self.assertEqual(1, len(runtime.meta["retry_circuit"]["attempts"]))

    def test_unbound_resolution_accepts_an_intervening_revision(self) -> None:
        runtime = InterveningMutationRuntime()
        result = run_command.cmd_run(
            runtime,
            argparse.Namespace(
                task="AR-0001",
                owner="worker",
                command=["false"],
                command_class=None,
                scope_path=[],
                retry_window=3,
            ),
        )
        self.assertEqual(1, result)
        self.assertEqual(5, runtime.meta["task_revision"])
        self.assertEqual(0, len(runtime.meta["retry_circuit"]["reservations"]))
        self.assertIn("journal", runtime.calls)

    def test_journal_failure_after_execution_keeps_reservation_and_warns_against_retry(
        self,
    ) -> None:
        runtime = FailingRunRuntime()
        args = argparse.Namespace(task="AR-0001", owner="worker", command=["effect"])
        with (
            patch.object(runtime, "append_command_result", side_effect=OSError("disk failed")),
            self.assertRaisesRegex(RuntimeError, "COMMAND_RESULT_UNKNOWN.*before any retry"),
        ):
            run_command.cmd_run(runtime, args)
        self.assertEqual("b" * 32, runtime.meta["retry_circuit"]["reservations"][0]["id"])
        self.assertNotIn("retry-circuit-complete", runtime.calls)

    def test_identity_validation_rejects_malformed_inputs(self) -> None:
        invalid: tuple[tuple[str, str | None, list[str]], ...] = (
            ("bad", None, []),
            ("a" * 64, "unknown", []),
            ("a" * 64, "read", ["../escape"]),
            ("a" * 64, "read", ["/absolute"]),
            ("a" * 64, "read", ["bad\x00path"]),
        )
        for digest, command_class, scope in invalid:
            with (
                self.subTest(digest=digest, command_class=command_class, scope=scope),
                self.assertRaises(ValueError),
            ):
                retry_circuit.normalized_identity(digest, command_class, scope)

    def test_reservation_rejects_invalid_id_and_expiry(self) -> None:
        for reservation, expires in (("bad", LATER), ("b" * 32, NOW)):
            with (
                self.subTest(reservation=reservation, expires=expires),
                self.assertRaises(ValueError),
            ):
                retry_circuit.reserve(self.meta, self.identity, 3, reservation, NOW, expires)

    def test_bound_journal_failure_reports_unknown_without_finish(self) -> None:
        runtime = BoundRunRuntime()
        args = argparse.Namespace(task="AR-0001", owner="worker", command=["effect"])
        with (
            patch.object(runtime, "append_command_result", side_effect=OSError("disk failed")),
            self.assertRaisesRegex(RuntimeError, "EXECUTION_RESULT_UNKNOWN"),
        ):
            run_command.cmd_run(runtime, args)
        self.assertEqual(["execution-result"], runtime.calls)

    def test_autonomy_accounting_failure_preserves_command_journal(self) -> None:
        runtime = FailingRunRuntime()

        class Accounting:
            def diff_bytes(self, _root: object) -> int:
                raise RuntimeError("accounting unavailable")

        runtime.al = Accounting()  # type: ignore[attr-defined]
        with self.assertRaisesRegex(RuntimeError, "accounting unavailable"):
            run_command.cmd_run(
                runtime,
                argparse.Namespace(
                    task="AR-0001",
                    owner="worker",
                    command=["false"],
                    command_class=None,
                    scope_path=[],
                    retry_window=3,
                    autonomy_limits_policy={},
                ),
            )
        self.assertEqual(["journal"], runtime.calls)

    def test_bound_run_keeps_execution_envelope_result_journal_finish_sequence(self) -> None:
        runtime = BoundRunRuntime()
        result = run_command.cmd_run(
            runtime,
            argparse.Namespace(task="AR-0001", owner="worker", command=["true"]),
        )
        self.assertEqual(0, result)
        self.assertEqual(
            ["execution-result", "journal", "execution-finish", "policy", "reconcile"],
            runtime.calls,
        )
        self.assertNotIn("retry-circuit-resolve", runtime.calls)

    def test_independent_process_reservations_cap_unbound_launches_at_window(self) -> None:
        """Concurrent unbound workers may launch no more than the durable retry window."""
        with TemporaryDirectory() as directory:
            root = Path(directory)
            state_path = root / "state.json"
            launches_path = root / "launches.txt"
            state_path.write_text(
                json.dumps({"task_revision": 1, "owner": "worker", "status": "in_progress"}),
                encoding="utf-8",
            )
            identity = retry_circuit.normalized_identity("a" * 64, None, [])
            context = multiprocessing.get_context("spawn")
            workers = [
                context.Process(
                    target=reserve_in_independent_process,
                    args=(str(state_path), str(launches_path), identity),
                    name=f"reserve-worker-{index}",
                )
                for index in range(6)
            ]
            for worker in workers:
                worker.start()
            for worker in workers:
                worker.join(timeout=20)
                self.assertEqual(0, worker.exitcode)
            self.assertEqual(3, launches_path.read_text(encoding="utf-8").count("launched\n"))

            # The successful reservers intentionally exit without resolving,
            # simulating child crashes after their external launch boundary.
            cleaner = context.Process(
                target=cleanup_and_reserve_in_independent_process,
                args=(str(state_path), str(launches_path), identity),
            )
            cleaner.start()
            cleaner.join(timeout=20)
            self.assertEqual(0, cleaner.exitcode)
            self.assertIn("recovered-launch", launches_path.read_text(encoding="utf-8"))
            recovered = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(3, len(recovered["retry_circuit"]["abandoned"]))

    def test_expired_crash_slots_are_durably_cleaned_before_a_new_launch(self) -> None:
        """A crashed worker cannot consume the retry window indefinitely."""
        for index in range(3):
            retry_circuit.reserve(
                self.meta,
                self.identity,
                3,
                f"{index:x}" * 32,
                NOW,
                "2026-10-13T12:00:01+00:00",
            )
        with self.assertRaisesRegex(RuntimeError, "fully reserved"):
            retry_circuit.reserve(
                self.meta,
                self.identity,
                3,
                "d" * 32,
                NOW,
                "2026-10-13T12:00:01+00:00",
            )
        self.meta["task_revision"] = 3
        message = retry_circuit.reserve(
            self.meta,
            self.identity,
            3,
            "e" * 32,
            LATER,
            "2026-10-13T12:03:00+00:00",
        )
        self.assertIn("expired_slots_cleaned=3", message)
        state = self.meta["retry_circuit"]
        self.assertEqual(1, len(state["reservations"]))
        self.assertEqual(3, len(state["abandoned"]))

    def test_expiry_records_are_validated_and_stale_resolution_is_rejected(self) -> None:
        retry_circuit.reserve(
            self.meta,
            self.identity,
            3,
            "b" * 32,
            NOW,
            "2026-10-13T12:00:01+00:00",
        )
        retry_circuit.cleanup_expired(self.meta, LATER)
        with self.assertRaisesRegex(RuntimeError, "not current"):
            retry_circuit.resolve(self.meta, self.identity, "b" * 32, "EXIT", LATER)
        retry_circuit.validate(self.meta["retry_circuit"])

    def test_schema_matches_strict_reservation_and_abandoned_state(self) -> None:
        retry_circuit.reserve(
            self.meta,
            self.identity,
            3,
            "b" * 32,
            NOW,
            "2026-10-13T12:00:01+00:00",
        )
        retry_circuit.cleanup_expired(self.meta, LATER)
        schema = json.loads(
            (Path(__file__).resolve().parents[1] / "schema/task-record.schema.json").read_text()
        )
        validator = jsonschema.Draft202012Validator(schema["properties"]["retry_circuit"])
        validator.validate(self.meta["retry_circuit"])
        invalid = dict(self.meta["retry_circuit"])
        invalid.pop("reservations")
        with self.assertRaises(jsonschema.ValidationError):
            validator.validate(invalid)
