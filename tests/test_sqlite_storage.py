# Copyright (C) Huawei Technologies Co., Ltd. 2026. All rights reserved.
# SPDX-License-Identifier: MIT

"""SQLite backend conformance, fault and real multiprocess tests."""

import argparse
import ast
import datetime as dt
import hashlib
import importlib.util
import inspect
import io
import json
import multiprocessing
import os
import signal
import sqlite3
import subprocess
import sys
import time
import unittest
from collections.abc import Callable
from contextlib import closing, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Literal, cast
from unittest.mock import patch

from fixture_ids import project_uuid
from test_legacy_binding_repair import bound_envelope

from tools import change_drift
from tools import worktree_binding_recovery as binding_recovery
from tools.sqlite_storage import (
    SQLiteAuthorityBinding,
    SQLiteBackend,
    StorageContentionError,
    _translate,
    create_database,
    require_local_filesystem,
)
from tools.task_spec import evidence_ledger_errors

ROOT = Path(__file__).resolve().parent.parent
TOOLS = ROOT / "tools"
sys.path.insert(0, str(TOOLS))

SPEC = importlib.util.spec_from_file_location("handoffctl_sqlite_test", TOOLS / "handoffctl.py")
if SPEC is None or SPEC.loader is None:
    raise RuntimeError("cannot load handoffctl")
CORE: Any = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(CORE)

BINDING = {
    "schema_version": 1,
    "project_id": project_uuid("1"),
    "state_repository": "owner/state",
    "product_repository": "owner/product",
}


# Diagnostic only: terminate an authority writer after an uncommitted WAL
# update and verify that SQLite reopens the prior durable state. This does not
# claim barrier admission, authority-route fencing, or formal refinement.
_CRASHING_AUTHORITY_SCRIPT = r"""
import os
import signal
import sqlite3
import sys
from pathlib import Path

database = Path(sys.argv[1])
ready = database.with_name(database.name + ".ready")
connection = sqlite3.connect(database)
connection.execute("PRAGMA journal_mode=WAL")
connection.execute("BEGIN IMMEDIATE")
connection.execute(
    "UPDATE tasks SET body=?, revision=revision+1 WHERE id=?",
    ("# crashed before commit\n", "AR-0001"),
)
ready.write_text("uncommitted-wal\n", encoding="utf-8")
with ready.open("rb") as stream:
    os.fsync(stream.fileno())
os.kill(os.getpid(), signal.SIGKILL)
"""


def _commit_then_crash_before_projection(database: str, tasks_root: str) -> None:
    """Commit the SQLite CAS, then die before disposable projections are written."""
    CORE.DATABASE = Path(database)
    CORE.TASKS = Path(tasks_root)
    arguments = argparse.Namespace(task="AR-0001", owner="worker", lease_minutes=10)

    def crash(*_args: object, **_kwargs: object) -> None:
        os.kill(os.getpid(), signal.SIGKILL)

    with patch.object(CORE, "export_sqlite_projections", side_effect=crash):
        CORE.mutate(arguments, "claim")


def _migration_journal_process(started: Any, completed: Any, errors: Any) -> None:
    """Append through the real CLI journal in a separate process."""
    try:
        started.set()
        CORE.append_command_result("AR-0001", "worker", "a" * 64, 0, False, "b" * 32)
    except BaseException as error:
        errors.put((type(error).__name__, str(error)))
    finally:
        completed.set()


def task(
    task_id: str, *, status: str = "open", revision: int = 1, **changes: object
) -> tuple[Path, dict[str, Any], str]:
    meta = {
        "schema_version": 1,
        "id": task_id,
        "title": "Test task",
        "status": status,
        "priority": "P1",
        "summary": "Ready.",
        "next_action": "Test.",
        "task_revision": revision,
        "updated_at": "2026-09-08T00:00:00+00:00",
        "owner": "",
        "claim_expires": "",
        "worktree_key": "",
        "branch": "",
        "checkpoint_commit": "",
        "plan": "",
        "depends_on": [],
    }
    meta.update(changes)
    return Path(f"{task_id}-test.md"), meta, "# Test\n"


def claim_worker(database: str, tasks_root: str, start: Any, owner: str, outcomes: Any) -> None:
    backend = SQLiteBackend(Path(database), BINDING, Path(tasks_root))
    start.wait(5)

    def claim(meta: dict[str, Any], _tasks: list[Any]) -> tuple[str, str]:
        if meta["status"] != "open":
            raise RuntimeError("not open")
        meta["status"] = "in_progress"
        meta["owner"] = owner
        meta["claim_expires"] = "2099-01-01T00:00:00+00:00"
        return "claimed", "# Test\n- claimed\n"

    try:
        backend.mutate("AR-0001", 1, "claim", "2026-09-08T00:01:00+00:00", claim)
    except RuntimeError as error:
        outcomes.put(("rejected", str(error)))
    else:
        outcomes.put(("accepted", owner))


def revision_stress_worker(
    database: str, tasks_root: str, start: Any, task_id: str, iterations: int, outcomes: Any
) -> None:
    """Commit many CAS-fenced updates with stale-revision retry in an independent process."""
    backend = SQLiteBackend(Path(database), BINDING, Path(tasks_root))
    start.wait(5)
    completed = 0
    while completed < iterations:
        tasks = backend.load_tasks()
        revision = int(next(item[1] for item in tasks if item[1]["id"] == task_id)["task_revision"])

        def update(meta: dict[str, Any], _tasks: list[Any]) -> tuple[str, str]:
            meta["summary"] = "stress update"
            return "stress", "# stress\n"

        try:
            backend.mutate(task_id, revision, "update", "2026-09-08T00:01:00+00:00", update)
        except RuntimeError as error:
            if "stale revision" not in str(error):
                outcomes.put(("error", str(error)))
                return
        else:
            completed += 1
    outcomes.put(("done", task_id, completed))


def execution_reservation_worker(
    start: Any, outcomes: Any, execution_id: str, expected_revision: int
) -> None:
    """Race the real CLI transition from an independent SQLite process."""
    start.wait(5)
    arguments = argparse.Namespace(
        task="AR-0001",
        owner="worker-a",
        expected_revision=expected_revision,
        execution_id=execution_id,
        execution_expires_at="2099-01-01T00:00:00+00:00",
        command_class="test",
        scope_digest="sha256:" + "a" * 64,
        argv_digest="b" * 64,
    )
    try:
        CORE.mutate(arguments, "execution-start")
    except RuntimeError as error:
        outcomes.put(("rejected", str(error)))
    else:
        outcomes.put(("accepted", execution_id))


def predispatch_race_worker(start: Any, outcomes: Any, kind: str) -> None:
    """Compete across processes for an exact prepared reservation."""
    args = argparse.Namespace(
        task="AR-0001", owner="worker-a", expected_revision=2, execution_id="a" * 32
    )
    start.wait(5)
    try:
        if kind == "execution-dispatch":
            with CORE.task_execution_locked(args.task, exclusive=True):
                CORE.mutate(args, kind)
        else:
            CORE.mutate(args, kind)
    except RuntimeError as error:
        outcomes.put((kind, "rejected", str(error)))
    else:
        outcomes.put((kind, "accepted", ""))


def predispatch_crash_after_commit(args: Any, kind: str) -> None:
    def die(*_args: object, **_kwargs: object) -> None:
        os.kill(os.getpid(), signal.SIGKILL)

    with patch.object(CORE, "export_sqlite_projections", side_effect=die):
        CORE.mutate(args, kind)


def sqlite_unblock_worker(start: Any, outcomes: Any) -> None:
    """Race the supported external unblock against one SQLite authority."""
    start.wait(5)
    try:
        CORE.mutate(
            argparse.Namespace(task="AR-0001", expected_revision=1, note="external clear"),
            "unblock",
        )
    except RuntimeError as error:
        outcomes.put(("rejected", str(error)))
    else:
        outcomes.put(("accepted", "open"))


def sqlite_resume_worker(start: Any, outcomes: Any) -> None:
    """Race the supported paused resume against one SQLite authority."""
    start.wait(5)
    try:
        CORE.mutate(
            argparse.Namespace(
                task="AR-0001",
                expected_revision=1,
                session="AR-0001@1",
                note="resume",
            ),
            "resume",
        )
    except RuntimeError as error:
        outcomes.put(("rejected", str(error)))
    else:
        outcomes.put(("accepted", "open"))


def sqlite_binding_recovery_worker(start: Any, outcomes: Any) -> None:
    """Compete to recover the same exact binding on SQLite authority."""
    start.wait(5)
    try:
        CORE.mutate(binding_recovery_args(), "recover-worktree-binding")
    except RuntimeError as error:
        outcomes.put(("rejected", str(error)))
    else:
        outcomes.put(("accepted", "recovered"))


def sqlite_dependency_edit_worker(start: Any, outcomes: Any) -> None:
    """Compete to edit the same graph node at one expected revision."""
    start.wait(5)
    try:
        CORE.mutate(
            argparse.Namespace(
                task="AR-0001",
                expected_revision=1,
                dependencies=["AR-0002"],
                note="race test",
            ),
            "edit-dependencies",
        )
    except RuntimeError as error:
        outcomes.put(("rejected", str(error)))
    else:
        outcomes.put(("accepted", "edited"))


def sqlite_acceptance_repair_worker(start: Any, args: Any, outcomes: Any) -> None:
    start.wait(5)
    try:
        CORE.mutate(args, "repair-legacy-acceptance")
    except RuntimeError as error:
        outcomes.put(("rejected", str(error)))
    else:
        outcomes.put(("accepted", "repaired"))


def sqlite_acceptance_repair_crash(args: Any, point: str) -> None:
    def die(*_args: object, **_kwargs: object) -> None:
        os.kill(os.getpid(), signal.SIGKILL)

    if point == "before_commit":
        with patch.object(CORE, "basic_task_errors", side_effect=die):
            CORE.mutate(args, "repair-legacy-acceptance")
    else:
        with patch.object(CORE, "export_sqlite_projections", side_effect=die):
            CORE.mutate(args, "repair-legacy-acceptance")


def sqlite_graph_edit_worker(start: Any, task_id: str, dependency: str, outcomes: Any) -> None:
    start.wait(5)
    args = argparse.Namespace(
        task=task_id, expected_revision=1, dependencies=[dependency], note="race test"
    )
    try:
        CORE.mutate(args, "edit-dependencies")
    except RuntimeError as error:
        outcomes.put(("rejected", str(error)))
    else:
        outcomes.put(("accepted", task_id))


def binding_recovery_args(**changes: object) -> argparse.Namespace:
    values = {
        "task": "AR-0001",
        "expected_revision": 1,
        "old_branch": "feature/old",
        "old_worktree_key": "old-worker",
        "branch": "",
        "worktree_key": "",
        "note": "verified inactive",
    }
    values.update(changes)
    return argparse.Namespace(**values)


class SQLiteStorageTest(unittest.TestCase):
    def test_sqlite_read_views_bound_history_and_check_full_authority(self) -> None:
        from tools import campaign_runtime, resume_card_runtime

        self.configure_core(backend="sqlite")
        path, meta, _ = task("AR-0001")
        backend = self.create([(path, meta, "# Description\n")])
        for revision in range(1, 251):
            at = "2026-09-08T00:00:00Z"
            note = f"event {revision} " + "x" * 1000
            backend.mutate(
                "AR-0001",
                revision,
                "update",
                at,
                lambda _meta, tasks: (note, CORE._transition_note(tasks[0][2], note, at)),  # noqa: B023
            )
        self.assertGreater(len(backend.load_tasks()[0][2].encode()), 200000)
        args = argparse.Namespace(
            task="AR-0001", json=True, observed_at=dt.datetime(2026, 9, 8, tzinfo=dt.UTC)
        )
        with patch.object(CORE, "config", return_value={"projects_root": str(self.root)}):
            for dispatch in (resume_card_runtime.dispatch, campaign_runtime.dispatch):
                first, second = io.StringIO(), io.StringIO()
                with redirect_stdout(first):
                    dispatch(args, CORE)
                with redirect_stdout(second):
                    dispatch(args, CORE)
                self.assertEqual(json.loads(first.getvalue()), json.loads(second.getvalue()))
            original_body = backend.load_tasks()[0][2]
            with closing(sqlite3.connect(self.database)) as connection:
                connection.execute(
                    "UPDATE tasks SET body=? WHERE id=?",
                    ("# /" + "home/person/private\n" + original_body, "AR-0001"),
                )
                connection.commit()
            for dispatch in (resume_card_runtime.dispatch, campaign_runtime.dispatch):
                with self.assertRaisesRegex(RuntimeError, "private|home"):
                    dispatch(args, CORE)
            with closing(sqlite3.connect(self.database)) as connection:
                connection.execute(
                    "UPDATE tasks SET body=? WHERE id=?",
                    ("# " + "x" * 200001, "AR-0001"),
                )
                connection.commit()
            for dispatch in (resume_card_runtime.dispatch, campaign_runtime.dispatch):
                with self.assertRaisesRegex(RuntimeError, "description or metadata"):
                    dispatch(args, CORE)

    def test_projection_preserves_timestamped_description_with_verified_history(self) -> None:
        from tools.private_history import sqlite_task_projection

        description = "# Task\n\n- 2026-01-01T00:00:00Z: description, not history\n"
        events = [(1, "2026-01-01T00:00:00Z", "imported", "import")]
        body = description
        for revision in range(2, 302):
            at = "2026-01-01T00:00:00Z"
            note = f"event {revision} " + "unicode-ä" * 80
            body = CORE._transition_note(body, note, at)
            events.append((revision, at, note, "update"))
        projected = sqlite_task_projection({"task_revision": 301}, body, events)
        self.assertIn(description, projected)
        self.assertIn("Earlier task history omitted", projected)
        self.assertLessEqual(len(projected.encode()), 200000)
        self.assertEqual(projected, sqlite_task_projection({"task_revision": 301}, body, events))

    def test_unverified_history_is_not_trimmed(self) -> None:
        from tools.private_history import sqlite_task_projection

        body = "# Task\n\n" + "- 2026-01-01T00:00:00Z: description\n\n" * 7000
        for events in (
            [],
            [(1, "2026-01-01T00:00:00Z", "description", "import")],
            [(2, "2026-01-01T00:00:00Z", "description", "unknown")],
            [(3, "2026-01-01T00:00:00Z", "description", "update")],
        ):
            with (
                self.subTest(events=events),
                self.assertRaisesRegex(RuntimeError, "no verified history boundary"),
            ):
                sqlite_task_projection({"task_revision": 2}, body, events)

    def test_decoded_metadata_windows_path_rejected(self) -> None:
        from tools.private_history import sqlite_projection_errors

        self.configure_core(backend="sqlite")
        path, meta, body = task("AR-0001")
        meta["summary"] = "C:\\Users\\person\\private"
        self.assertTrue(sqlite_projection_errors(vars(CORE), [(self.tasks / path, meta, body)]))

    def test_event_history_stops_at_nonbody_unknown_and_broken_revision(self) -> None:
        from tools.private_history import sqlite_event_history

        at = "2026-01-01T00:00:00Z"
        first = CORE._transition_note("description", "same note", at)
        body = CORE._transition_note(first, "same note", at)
        events = [(1, at, "import", "import"), (2, at, "same note", "update")]
        events += [(3, at, "Recorded live worktree state.", "reconcile")]
        events += [(4, at, "same note", "update")]
        prefix, suffix = sqlite_event_history(body, 4, events)
        self.assertEqual("description", prefix)
        self.assertEqual(2, len(suffix))
        repaired = [events[0], events[1], (3, at, "redacted", "repair-private-history"), events[3]]
        prefix, suffix = sqlite_event_history(body, 4, repaired)
        self.assertEqual("description", prefix)
        self.assertEqual(2, len(suffix))
        for event in (
            (3, at, "changed", "unknown"),
            (2, at, "same note", "reconcile"),
        ):
            broken = [events[0], events[1], event, events[3]]
            with self.subTest(event=event):
                prefix, suffix = sqlite_event_history(body, 4, broken)
                self.assertEqual(first, prefix)
                self.assertEqual(1, len(suffix))

    def test_event_history_keeps_exact_unicode_boundary_for_large_suffix(self) -> None:
        from tools.private_history import sqlite_event_history

        at = "2026-01-01T00:00:00Z"
        description = "description with ä and a matching fragment\n"
        body = description
        events = []
        expected = []
        for revision in range(1, 2001):
            note = f"entry {revision} ä " + "x" * 120
            previous = body
            body = CORE._transition_note(body, note, at)
            expected.append(body[len(previous) :])
            events.append((revision, at, note, "update"))
        prefix, entries = sqlite_event_history(body, len(events), events)
        self.assertEqual(description, prefix)
        self.assertEqual(expected, entries)

        truncated = body[:-1]
        self.assertEqual((truncated, []), sqlite_event_history(truncated, len(events), events))
        self.assertEqual((body, []), sqlite_event_history(body, len(events) + 1, events))
        longer_event = [(1, at, "x" * (len(body) + 1), "update")]
        self.assertEqual((body, []), sqlite_event_history(body, 1, longer_event))

    def test_redacted_history_remains_an_unverified_boundary(self) -> None:
        from tools.private_history import sqlite_event_history, sqlite_task_projection

        at = "2026-01-01T00:00:00Z"
        redaction = "- [private history redacted; sha256=" + "a" * 64 + "]\n"
        body = "description\n\n" + redaction
        events = [(1, at, "private event note redacted", "update")]
        for revision in range(2, 1502):
            note = f"public event {revision} " + "x" * 150
            body = CORE._transition_note(body, note, at)
            events.append((revision, at, note, "autonomy-limits-record"))
        events.append((1502, at, "redacted", "repair-private-history"))
        prefix, entries = sqlite_event_history(body, 1502, events)
        self.assertEqual("description\n\n" + redaction, prefix)
        self.assertEqual(1500, len(entries))
        projection = sqlite_task_projection({"task_revision": 1502}, body, events)
        self.assertIn(redaction, projection)
        self.assertIn("Earlier task history omitted", projection)

        # A late redaction cannot prove the preceding history boundary.
        late_body = "description\n\n" + "older unverified text\n" * 12000 + redaction
        late_body = CORE._transition_note(late_body, "latest", at)
        late_events = [(1, at, "latest", "update"), (2, at, "redacted", "repair-private-history")]
        with self.assertRaisesRegex(RuntimeError, "description or metadata exceeds"):
            sqlite_task_projection({"task_revision": 2}, late_body, late_events)

    def test_event_history_covers_lifecycle_and_autonomy_transitions(self) -> None:
        from tools.private_history import BODY_EVENT_KINDS, sqlite_event_history

        tree = ast.parse(inspect.getsource(CORE.lifecycle_transition_handler))
        declared = next(
            [
                key.value
                for key in node.keys
                if isinstance(key, ast.Constant) and isinstance(key.value, str)
            ]
            for node in ast.walk(tree)
            if isinstance(node, ast.Dict)
            and any(
                isinstance(key, ast.Constant) and key.value == "execution-result"
                for key in node.keys
            )
        )
        expected = (
            set(CORE.LIFECYCLE_MUTATION_COMMANDS)
            | set(declared)
            | {
                "heartbeat",
                "release",
                "update",
                "autonomy-limits",
                "autonomy-limits-preflight",
                "autonomy-limits-record",
            }
        )
        self.assertEqual(expected, BODY_EVENT_KINDS)
        at = "2026-01-01T00:00:00Z"
        for kind in sorted(expected):
            body = CORE._transition_note("description", "generated note", at)
            with self.subTest(kind=kind):
                prefix, entries = sqlite_event_history(body, 2, [(2, at, "generated note", kind)])
                self.assertEqual("description", prefix)
                self.assertEqual(1, len(entries))

    def test_autonomy_history_is_bounded_without_losing_description(self) -> None:
        from tools.private_history import sqlite_task_projection

        at = "2026-01-01T00:00:00Z"
        description = "# Task\n\nDescription stays intact.\n"
        body = description
        events = []
        for revision in range(2, 1502):
            note = "Autonomy limits recorded " + "detail " * 24
            body = CORE._transition_note(body, note, at)
            events.append((revision, at, note, "autonomy-limits-record"))
        self.assertGreater(len(body.encode()), 200000)
        projected = sqlite_task_projection({"task_revision": 1501}, body, events)
        self.assertIn(description, projected)
        self.assertIn("Earlier task history omitted", projected)
        self.assertLessEqual(len(projected.encode()), 200000)

    def test_large_imported_description_fails_closed_even_after_valid_event(self) -> None:
        from tools.private_history import sqlite_task_projection

        at = "2026-01-01T00:00:00Z"
        description = "# Task\n" + "- 2026-01-01T00:00:00Z: description\n\n" * 7000
        body = CORE._transition_note(description, "a new event", at)
        events = [(1, at, "import", "import"), (2, at, "a new event", "update")]
        with self.assertRaisesRegex(RuntimeError, "description or metadata"):
            sqlite_task_projection({"task_revision": 2}, body, events)

    def test_unprojectable_other_task_rejects_claim_before_commit(self) -> None:
        self.configure_core(backend="sqlite")
        first_path, first_meta, first_body = task("AR-0001")
        second_path, second_meta, _ = task("AR-0002")
        backend = self.create(
            [(first_path, first_meta, first_body), (second_path, second_meta, "# " + "x" * 200001)]
        )
        with self.assertRaisesRegex(RuntimeError, "AR-0002.*description or metadata"):
            CORE.mutate(
                argparse.Namespace(task="AR-0001", owner="worker", lease_minutes=10), "claim"
            )
        self.assertEqual("open", backend.load_tasks()[0][1]["status"])
        self.assertEqual(1, backend.load_tasks()[0][1]["task_revision"])

    def test_command_result_survives_unprojectable_other_task(self) -> None:
        self.configure_core(backend="sqlite")
        first_path, first_meta, first_body = task("AR-0001")
        second_path, second_meta, _ = task("AR-0002")
        backend = self.create(
            [(first_path, first_meta, first_body), (second_path, second_meta, "# " + "x" * 200001)]
        )
        writer = CORE.mutating_sqlite_backend()
        writer.append_command_result("AR-0001", "worker", "a" * 64, 0, "EXIT", "2026-01-01")
        self.assertTrue(backend.has_command_result("AR-0001", "worker", "a" * 64))

    def test_unbound_run_records_result_when_projection_breaks_during_subprocess(self) -> None:
        self.configure_core(backend="sqlite")
        active = task(
            "AR-0001",
            status="in_progress",
            owner="worker-a",
            claim_expires="2099-01-01T00:00:00+00:00",
        )
        backend = self.create([active, task("AR-0002")])
        CORE.export_sqlite_projections()
        command = [sys.executable, "-c", "pass"]
        command_hash = hashlib.sha256("\0".join(command).encode()).hexdigest()
        real_run = CORE.subprocess.run

        def run_then_invalidate(*args: Any, **kwargs: Any) -> Any:
            result = real_run(*args, **kwargs)
            if args and args[0] == command:
                with closing(sqlite3.connect(self.database)) as connection:
                    connection.execute(
                        "UPDATE tasks SET body=? WHERE id=?", ("# " + "x" * 200001, "AR-0002")
                    )
                    connection.commit()
            return result

        with (
            patch.object(CORE.subprocess, "run", side_effect=run_then_invalidate),
            self.assertRaisesRegex(CORE.StorageCommittedError, "SQLITE_COMMITTED_EXPORT_FAILED"),
        ):
            CORE.cmd_run(
                argparse.Namespace(
                    task="AR-0001",
                    owner="worker-a",
                    timeout_seconds=5.0,
                    command=command,
                )
            )
        completed = backend.load_tasks()[0][1]
        self.assertFalse(completed.get("retry_circuit", {}).get("reservations", []))
        self.assertTrue(backend.has_command_result("AR-0001", "worker-a", command_hash))
        with closing(sqlite3.connect(self.database)) as connection:
            connection.execute("UPDATE tasks SET body=? WHERE id=?", ("# Test\n", "AR-0002"))
            connection.commit()
        CORE.export_sqlite_projections()
        self.assertTrue(backend.has_command_result("AR-0001", "worker-a", command_hash))

    def test_execution_result_survives_unprojectable_other_task(self) -> None:
        from test_sqlite_execution_envelope_durability import SQLiteExecutionEnvelopeDurabilityTests

        self.configure_core(backend="sqlite")
        first_path, first_meta, first_body = task("AR-0001")
        second_path, second_meta, _ = task("AR-0002")
        backend = self.create(
            [(first_path, first_meta, first_body), (second_path, second_meta, "# " + "x" * 200001)]
        )
        execution_id = project_uuid("1")
        envelope = SQLiteExecutionEnvelopeDurabilityTests.envelope(execution_id)
        result = SQLiteExecutionEnvelopeDurabilityTests.result(execution_id)
        backend.record_execution_envelope(envelope)
        writer = CORE.mutating_sqlite_backend()
        self.assertEqual(result, writer.record_execution_result(result))
        self.assertEqual([result], backend.load_execution_results())

    def test_projection_plan_rejects_private_checkpoint_before_commit(self) -> None:
        self.configure_core(backend="sqlite")
        path, meta, body = task("AR-0001")
        backend = self.create([(path, meta, body)])
        at = "2026-09-08T00:00:00+00:00"
        writer = CORE.mutating_sqlite_backend()

        def private_checkpoint(updated: dict[str, Any]) -> dict[str, Any]:
            state = dict(updated, next_action="inspect /" + "home/person/private")
            return cast(dict[str, Any], CORE.build_checkpoint(state, body, "a" * 40, at))

        with self.assertRaisesRegex(RuntimeError, "home|private"):
            writer.mutate(
                "AR-0001",
                1,
                "update",
                at,
                lambda _meta, tasks: ("ok", CORE._transition_note(tasks[0][2], "ok", at)),
                checkpoint_factory=private_checkpoint,
            )
        self.assertEqual(1, backend.load_tasks()[0][1]["task_revision"])
        self.assertEqual([], backend.load_checkpoint_records())

    def test_large_sqlite_projection_retains_authority_and_recovers(self) -> None:
        self.configure_core(backend="sqlite")
        path, meta, _ = task("AR-0001")
        backend = self.create([(path, meta, "# Original description\n")])
        for revision in range(1, 301):
            at = "2026-09-08T00:00:00Z"
            note = f"event {revision} " + "unicode-ä" * 80
            backend.mutate(
                "AR-0001",
                revision,
                "update",
                at,
                lambda _meta, tasks: (note, CORE._transition_note(tasks[0][2], note, at)),  # noqa: B023
            )
        body = backend.load_tasks()[0][2]
        CORE.export_sqlite_projections()
        projected = (self.tasks / path.name).read_text()
        self.assertLessEqual(len(projected.encode()), 200000)
        self.assertIn("# Original description", projected)
        self.assertIn("Earlier task history omitted", projected)
        self.assertEqual(body, backend.load_tasks()[0][2])
        CORE.export_sqlite_projections()
        self.assertEqual(projected, (self.tasks / path.name).read_text())
        CORE.mutate(argparse.Namespace(task="AR-0001", owner="worker", lease_minutes=10), "claim")
        self.assertEqual(302, backend.load_tasks()[0][1]["task_revision"])
        self.assertTrue(backend.load_tasks()[0][2].startswith(body))

    def test_large_description_rejected_before_projection(self) -> None:
        from tools.private_history import sqlite_task_projection

        with self.assertRaisesRegex(RuntimeError, "description or metadata"):
            sqlite_task_projection({}, "x" * 200001)

    def test_large_checkpoint_projection_preserves_sqlite_authority_and_blocks_git(self) -> None:
        from tools.private_history import CHECKPOINT_PROJECTION_MARKER

        self.configure_core(backend="sqlite")
        path, meta, body = task("AR-0001")
        backend = self.create([(path, meta, body)])
        at = "2026-09-08T00:00:00+00:00"
        writer = CORE.mutating_sqlite_backend()
        for revision in range(1, 5):

            def checkpoint(updated: dict[str, Any]) -> dict[str, Any]:
                state = dict(updated, next_action="unicode-ä" * 6000)
                return cast(dict[str, Any], CORE.build_checkpoint(state, body, "a" * 40, at))

            writer.mutate(
                "AR-0001",
                revision,
                "update",
                at,
                lambda _meta, tasks: ("ok", CORE._transition_note(tasks[0][2], "ok", at)),
                checkpoint_factory=checkpoint,
            )
        authority = backend.load_checkpoint_records()
        self.assertEqual(4, len(authority))
        raw = "".join(
            json.dumps(item, sort_keys=True, separators=(",", ":")) + "\n" for item in authority
        )
        checkpoint_path = self.root / "checkpoints/AR-0001.jsonl"
        checkpoint_path.parent.mkdir(exist_ok=True)
        checkpoint_path.write_text(raw)
        self.assertGreater(len(raw.encode()), 200000)
        CORE.export_sqlite_projections()
        projection = checkpoint_path.read_text()
        self.assertTrue(projection.startswith(CHECKPOINT_PROJECTION_MARKER))
        self.assertLessEqual(len(projection.encode()), 200000)
        self.assertEqual(authority, backend.load_checkpoint_records())
        with self.assertRaisesRegex(RuntimeError, "migration would lose checkpoint history"):
            CORE.cmd_migrate(argparse.Namespace(to="git"))
        self.assertEqual("sqlite", CORE.backend_selection()["backend"])
        self.assertEqual(authority, backend.load_checkpoint_records())
        CORE.mutate(argparse.Namespace(task="AR-0001", owner="worker", lease_minutes=10), "claim")
        self.assertEqual(authority, backend.load_checkpoint_records())
        backup = self.root / "checkpoint-backup.sqlite3"
        with (
            closing(sqlite3.connect(self.database)) as source,
            closing(sqlite3.connect(backup)) as target,
        ):
            source.backup(target)
        copied = CORE.SQLiteBackend(backup, backend.binding, self.tasks)
        self.assertEqual(authority, copied.load_checkpoint_records())

    def test_single_oversized_checkpoint_projection_is_marked(self) -> None:
        from tools.private_history import CHECKPOINT_PROJECTION_MARKER

        self.configure_core(backend="sqlite")
        path, meta, body = task("AR-0001")
        backend = self.create([(path, meta, body)])
        at = "2026-09-08T00:00:00+00:00"

        def checkpoint(updated: dict[str, Any]) -> dict[str, Any]:
            state = dict(updated, next_action="x" * 210000)
            return cast(dict[str, Any], CORE.build_checkpoint(state, body, "a" * 40, at))

        CORE.mutating_sqlite_backend().mutate(
            "AR-0001",
            1,
            "update",
            at,
            lambda _meta, tasks: ("ok", CORE._transition_note(tasks[0][2], "ok", at)),
            checkpoint_factory=checkpoint,
        )
        CORE.export_sqlite_projections()
        self.assertEqual(
            CHECKPOINT_PROJECTION_MARKER,
            (self.root / "checkpoints/AR-0001.jsonl").read_text(),
        )
        self.assertEqual(1, len(backend.load_checkpoint_records()))

    def test_omitted_checkpoint_still_checked_for_privacy(self) -> None:
        self.configure_core(backend="sqlite")
        path, meta, body = task("AR-0001")
        backend = self.create([(path, meta, body)])
        at = "2026-09-08T00:00:00+00:00"

        def checkpoint(updated: dict[str, Any]) -> dict[str, Any]:
            state = dict(
                updated, next_action="x" * 210000 + "/" + "/".join(("home", "person", "private"))
            )
            return cast(dict[str, Any], CORE.build_checkpoint(state, body, "a" * 40, at))

        with self.assertRaisesRegex(RuntimeError, "home|private"):
            CORE.mutating_sqlite_backend().mutate(
                "AR-0001",
                1,
                "update",
                at,
                lambda _meta, tasks: ("ok", CORE._transition_note(tasks[0][2], "ok", at)),
                checkpoint_factory=checkpoint,
            )
        self.assertEqual([], backend.load_checkpoint_records())
        self.assertEqual(1, backend.load_tasks()[0][1]["task_revision"])

    def test_concurrent_unrelated_mutations_with_large_checkpoint_projection(self) -> None:
        from concurrent.futures import ThreadPoolExecutor

        self.configure_core(backend="sqlite")
        first = task("AR-0001")
        second = task("AR-0002")
        backend = self.create([first, second])
        at = "2026-09-08T00:00:00+00:00"

        def checkpoint(updated: dict[str, Any]) -> dict[str, Any]:
            state = dict(updated, next_action="x" * 210000)
            return cast(dict[str, Any], CORE.build_checkpoint(state, first[2], "a" * 40, at))

        writer = CORE.mutating_sqlite_backend()
        writer.mutate(
            "AR-0001",
            1,
            "update",
            at,
            lambda _meta, tasks: ("ok", CORE._transition_note(tasks[0][2], "ok", at)),
            checkpoint_factory=checkpoint,
        )

        def update(item: tuple[str, int]) -> None:
            task_id, revision = item
            writer.mutate(
                task_id,
                revision,
                "update",
                at,
                lambda _meta, tasks: (
                    "ok",
                    CORE._transition_note(
                        next(body for _path, meta, body in tasks if meta["id"] == task_id), "ok", at
                    ),
                ),
            )

        with ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(update, [("AR-0001", 2), ("AR-0002", 1)]))
        self.assertEqual(1, len(backend.load_checkpoint_records()))
        self.assertEqual(
            [3, 2], [meta["task_revision"] for _path, meta, _body in backend.load_tasks()]
        )

    def test_checkpoint_waits_for_sqlite_to_git_retirement(self) -> None:
        import threading

        self.configure_core(backend="sqlite")
        first = task("AR-0001")
        backend = self.create([first])
        reached_snapshot = threading.Event()
        release_snapshot = threading.Event()
        writer_started = threading.Event()
        failures: list[BaseException] = []
        original = backend._load

        def delayed_load(connection: Any) -> Any:
            tasks = original(connection)
            reached_snapshot.set()
            if not release_snapshot.wait(15):
                raise RuntimeError("test timed out waiting for migration")
            return tasks

        def migrate() -> None:
            try:
                backend.retire(lambda _tasks: None, lambda: None)
            except BaseException as error:
                failures.append(error)

        def checkpoint() -> None:
            writer_started.set()
            try:
                backend.mutate(
                    "AR-0001",
                    1,
                    "update",
                    "2026-09-08T00:00:00+00:00",
                    lambda _meta, tasks: ("ok", tasks[0][2]),
                    checkpoint_factory=lambda meta: CORE.build_checkpoint(
                        meta, first[2], "a" * 40, "2026-09-08T00:00:00+00:00"
                    ),
                )
            except BaseException as error:
                failures.append(error)

        with patch.object(backend, "_load", side_effect=delayed_load):
            migration = threading.Thread(target=migrate)
            writer = threading.Thread(target=checkpoint)
            migration.start()
            try:
                self.assertTrue(reached_snapshot.wait(15))
                writer.start()
                self.assertTrue(writer_started.wait(15))
                writer.join(timeout=0.2)
                self.assertTrue(writer.is_alive())
            finally:
                release_snapshot.set()
                migration.join(timeout=20)
                if writer.ident is not None:
                    writer.join(timeout=20)
        self.assertFalse(migration.is_alive())
        self.assertFalse(writer.is_alive())
        self.assertEqual(1, len(failures))
        self.assertIn("SQLITE_BACKEND_INACTIVE", str(failures[0]))
        with closing(sqlite3.connect(self.database)) as connection:
            self.assertIsNone(
                connection.execute(
                    "SELECT name FROM sqlite_schema WHERE name='checkpoint_records'"
                ).fetchone()
            )

    def test_existing_large_history_is_not_migrated_lossily(self) -> None:
        self.configure_core(backend="sqlite")
        path, meta, _ = task("AR-0001")
        backend = self.create([(path, meta, "# Test\n")])
        for revision in range(1, 251):
            at = "2026-09-08T00:00:00Z"
            note = f"event {revision} " + "x" * 1000
            backend.mutate(
                "AR-0001",
                revision,
                "update",
                at,
                lambda _meta, tasks: (note, CORE._transition_note(tasks[0][2], note, at)),  # noqa: B023
            )
        body = backend.load_tasks()[0][2]
        CORE.export_sqlite_projections()
        with self.assertRaisesRegex(RuntimeError, "migration would lose task history"):
            CORE.cmd_migrate(argparse.Namespace(to="git"))
        self.assertEqual("sqlite", CORE.backend_selection()["backend"])
        self.assertEqual(body, backend.load_tasks()[0][2])

    def test_omitted_history_still_checked_for_privacy(self) -> None:
        self.configure_core(backend="sqlite")
        path, meta, _ = task("AR-0001")
        private = "/" + "/".join(("home", "person", "secret"))
        body = "# Test\n\n- 2026-09-08T00:00:00Z: " + private + "\n\n"
        body += "".join(
            f"- 2026-09-08T00:00:00Z: {index} " + "x" * 1000 + "\n\n" for index in range(250)
        )
        self.create([(path, meta, body)])
        with self.assertRaisesRegex(RuntimeError, "privacy|private|home"):
            CORE.export_sqlite_projections()

    def test_large_essential_body_rejects_mutation_before_commit(self) -> None:
        self.configure_core(backend="sqlite")
        path, meta, _ = task("AR-0001")
        backend = self.create([(path, meta, "# " + "x" * 200001)])
        with self.assertRaisesRegex(RuntimeError, "description or metadata"):
            CORE.mutate(
                argparse.Namespace(task="AR-0001", owner="worker", lease_minutes=10), "claim"
            )
        self.assertEqual(1, backend.load_tasks()[0][1]["task_revision"])

    def test_task_history_reads_full_sqlite_body(self) -> None:
        import contextlib
        import io

        self.configure_core(backend="sqlite")
        path, meta, _ = task("AR-0001")
        body = "# Complete task\n\n" + "".join(
            f"- 2026-09-08T00:00:00Z: {index} " + "x" * 1000 + "\n\n" for index in range(250)
        )
        self.create([(path, meta, body)])
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            self.assertEqual(
                0,
                CORE.dispatch_read_only_command(
                    argparse.Namespace(cmd="task-history", task="AR-0001")
                ),
            )
        self.assertEqual(body, output.getvalue())

    def acceptance_fixture(self) -> tuple[SQLiteBackend, argparse.Namespace]:
        self.configure_core(backend="sqlite")
        old = {
            "status": "pass",
            "match": "best_effort",
            "evidence_class": "contract-test",
            "evidence_ref": "https://example.invalid/evidence",
            "evidence_digest": "sha256:" + "0" * 64,
        }
        backend = self.create([task("AR-0001", status="done", spec_acceptance=old)])
        CORE.export_sqlite_projections()
        proof = self.root / "proof.txt"
        proof.write_bytes(b"reviewed evidence\n")
        args = argparse.Namespace(
            task="AR-0001",
            expected_revision=1,
            old_acceptance_digest=CORE.lar.canonical_digest(old),
            evidence_class="contract-test",
            evidence_ref="proof.txt",
            evidence_digest="sha256:" + hashlib.sha256(proof.read_bytes()).hexdigest(),
            reason="Replace placeholder evidence",
        )
        return backend, args

    def test_acceptance_repair_sqlite_persists_snapshot_after_source_mutation(self) -> None:
        backend, args = self.acceptance_fixture()
        original = CORE.lar.artifact_bytes

        def mutate_after_read(root: Path, reference: str) -> bytes | None:
            evidence: bytes | None = original(root, reference)
            (root / reference).write_text("changed evidence", encoding="utf-8")
            return evidence

        with patch.object(CORE.lar, "artifact_bytes", side_effect=mutate_after_read):
            CORE.mutate(args, "repair-legacy-acceptance")
        meta = backend.load_tasks()[0][1]
        self.assertEqual("reviewed evidence\n", meta["legacy_acceptance_repairs"][0]["evidence"])
        self.assertEqual([], CORE.lar.history_errors(meta))
        self.assertIn("reviewed evidence", (self.tasks / "AR-0001-test.md").read_text())

    def test_acceptance_repair_sqlite_rejects_private_evidence(self) -> None:
        backend, args = self.acceptance_fixture()
        proof = self.root / "proof.txt"
        proof.write_text(
            "private /" + "/".join(("home", "person", "secret")) + "\n", encoding="utf-8"
        )
        args.evidence_digest = "sha256:" + hashlib.sha256(proof.read_bytes()).hexdigest()
        before = backend.load_tasks()[0][1]
        with self.assertRaises(RuntimeError):
            CORE.mutate(args, "repair-legacy-acceptance")
        self.assertEqual(before, backend.load_tasks()[0][1])

    def test_acceptance_repair_sqlite_process_death_at_commit_boundaries(self) -> None:
        backend, args = self.acceptance_fixture()
        context = multiprocessing.get_context("fork")
        worker = context.Process(
            target=sqlite_acceptance_repair_crash, args=(args, "before_commit")
        )
        worker.start()
        worker.join(10)
        self.assertEqual(-signal.SIGKILL, worker.exitcode)
        self.assertEqual(1, backend.load_tasks()[0][1]["task_revision"])
        worker = context.Process(target=sqlite_acceptance_repair_crash, args=(args, "after_commit"))
        worker.start()
        worker.join(10)
        self.assertEqual(-signal.SIGKILL, worker.exitcode)
        meta = backend.load_tasks()[0][1]
        self.assertEqual(2, meta["task_revision"])
        self.assertEqual("reviewed evidence\n", meta["legacy_acceptance_repairs"][0]["evidence"])
        CORE.export_sqlite_projections()
        self.assertIn(args.evidence_digest, (self.tasks / "AR-0001-test.md").read_text())
        with self.assertRaisesRegex(RuntimeError, "stale"):
            CORE.mutate(args, "repair-legacy-acceptance")

    def test_legacy_acceptance_repair_race_has_one_winner(self) -> None:
        self.configure_core(backend="sqlite")
        old = {
            "status": "pass",
            "match": "best_effort",
            "evidence_class": "contract-test",
            "evidence_ref": "https://example.invalid/evidence",
            "evidence_digest": "sha256:" + "0" * 64,
        }
        backend = self.create([task("AR-0001", status="done", spec_acceptance=old)])
        CORE.export_sqlite_projections()
        proof = self.root / "proof.txt"
        proof.write_bytes(b"reviewed evidence\n")
        args = argparse.Namespace(
            task="AR-0001",
            expected_revision=1,
            old_acceptance_digest=CORE.lar.canonical_digest(old),
            evidence_class="contract-test",
            evidence_ref="proof.txt",
            evidence_digest="sha256:" + hashlib.sha256(proof.read_bytes()).hexdigest(),
            reason="Replace placeholder evidence",
        )
        context = multiprocessing.get_context("fork")
        start = context.Event()
        outcomes: Any = context.Queue()
        workers = [
            context.Process(target=sqlite_acceptance_repair_worker, args=(start, args, outcomes))
            for _ in range(2)
        ]
        for worker in workers:
            worker.start()
        start.set()
        self.assertEqual(
            ["accepted", "rejected"], sorted(outcomes.get(timeout=10)[0] for _ in workers)
        )
        for worker in workers:
            worker.join(10)
            self.assertEqual(0, worker.exitcode)
        self.assertEqual(2, backend.load_tasks()[0][1]["task_revision"])

    def test_legacy_acceptance_repair_is_atomic_and_recoverable(self) -> None:
        self.configure_core(backend="sqlite")
        old = {
            "status": "pass",
            "match": "best_effort",
            "evidence_class": "contract-test",
            "evidence_ref": "https://example.invalid/evidence",
            "evidence_digest": "sha256:" + "0" * 64,
        }
        backend = self.create([task("AR-0001", status="done", spec_acceptance=old)])
        CORE.export_sqlite_projections()
        proof = self.root / "proof.txt"
        proof.write_bytes(b"reviewed evidence\n")
        args = argparse.Namespace(
            task="AR-0001",
            expected_revision=1,
            old_acceptance_digest=CORE.lar.canonical_digest(old),
            evidence_class="contract-test",
            evidence_ref="proof.txt",
            evidence_digest="sha256:" + hashlib.sha256(proof.read_bytes()).hexdigest(),
            reason="Replace placeholder evidence",
        )
        with (
            patch.object(CORE, "export_sqlite_projections", side_effect=OSError("injected")),
            self.assertRaisesRegex(Exception, "SQLITE_COMMITTED_EXPORT_FAILED"),
        ):
            CORE.mutate(args, "repair-legacy-acceptance")
        updated = backend.load_tasks()[0][1]
        self.assertEqual(2, updated["task_revision"])
        self.assertEqual(old, updated["legacy_acceptance_repairs"][0]["prior"])
        CORE.export_sqlite_projections()
        self.assertIn(args.evidence_digest, (self.tasks / "AR-0001-test.md").read_text())
        with self.assertRaisesRegex(RuntimeError, "stale"):
            CORE.mutate(args, "repair-legacy-acceptance")

    def test_dependency_edit_sqlite_cross_node_cycle_race(self) -> None:
        self.configure_core(backend="sqlite")
        backend = self.create([task("AR-0001"), task("AR-0002")])
        CORE.export_sqlite_projections()
        context = multiprocessing.get_context("fork")
        start = context.Event()
        outcomes: Any = context.Queue()
        workers = [
            context.Process(target=sqlite_graph_edit_worker, args=(start, source, target, outcomes))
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
        self.assertEqual([], CORE.graph_errors(backend.load_tasks()))

    def test_dependency_edit_rejects_transitive_terminal_dependent(self) -> None:
        self.configure_core(backend="sqlite")
        backend = self.create(
            [
                task("AR-0001", status="blocked"),
                task("AR-0002", status="planned"),
                task("AR-0003", depends_on=["AR-0001"]),
                task("AR-0004", status="done", depends_on=["AR-0003"]),
            ]
        )
        CORE.export_sqlite_projections()
        before = backend.load_tasks()
        args = argparse.Namespace(
            task="AR-0001", expected_revision=1, dependencies=["AR-0002"], note="waiting"
        )
        with self.assertRaisesRegex(RuntimeError, "AR-0004"):
            CORE.mutate(args, "edit-dependencies")
        self.assertEqual(before, backend.load_tasks())

    def test_dependency_edit_sqlite_race_has_one_winner(self) -> None:
        self.configure_core(backend="sqlite")
        backend = self.create([task("AR-0001", status="blocked"), task("AR-0002")])
        CORE.export_sqlite_projections()
        context = multiprocessing.get_context("fork")
        start = context.Event()
        outcomes: Any = context.Queue()
        workers = [
            context.Process(target=sqlite_dependency_edit_worker, args=(start, outcomes))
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
        updated = backend.load_tasks()[0][1]
        self.assertEqual((2, ["AR-0002"]), (updated["task_revision"], updated["depends_on"]))

    def test_dependency_edit_updates_graph_and_projection_atomically(self) -> None:
        self.configure_core(backend="sqlite")
        backend = self.create([task("AR-0001", status="blocked"), task("AR-0002")])
        CORE.export_sqlite_projections()
        args = argparse.Namespace(
            task="AR-0001",
            expected_revision=1,
            dependencies=["AR-0002"],
            note="waiting for dependency",
        )
        CORE.mutate(args, "edit-dependencies")
        updated = backend.load_tasks()[0][1]
        self.assertEqual(["AR-0002"], updated["depends_on"])
        self.assertEqual(2, updated["task_revision"])
        self.assertIn("AR-0002", (self.tasks / "AR-0001-test.md").read_text())
        with self.assertRaisesRegex(RuntimeError, "stale revision"):
            CORE.mutate(args, "edit-dependencies")
        args.expected_revision = 2
        args.dependencies = ["AR-0001"]
        with self.assertRaisesRegex(RuntimeError, "self dependency"):
            CORE.mutate(args, "edit-dependencies")
        self.assertEqual(updated, backend.load_tasks()[0][1])

    def test_dependency_edit_recovers_projection_after_commit(self) -> None:
        self.configure_core(backend="sqlite")
        backend = self.create([task("AR-0001", status="blocked"), task("AR-0002")])
        CORE.export_sqlite_projections()
        args = argparse.Namespace(
            task="AR-0001",
            expected_revision=1,
            dependencies=["AR-0002"],
            note="waiting for dependency",
        )
        with (
            patch.object(CORE, "export_sqlite_projections", side_effect=OSError("injected")),
            self.assertRaisesRegex(Exception, "SQLITE_COMMITTED_EXPORT_FAILED"),
        ):
            CORE.mutate(args, "edit-dependencies")
        self.assertEqual(["AR-0002"], backend.load_tasks()[0][1]["depends_on"])
        self.assertEqual(2, backend.load_tasks()[0][1]["task_revision"])
        CORE.export_sqlite_projections()
        self.assertIn("AR-0002", (self.tasks / "AR-0001-test.md").read_text())

    def test_binding_recovery_sqlite_rejects_private_audit(self) -> None:
        self.configure_core(backend="sqlite")
        branch = "feature/ai" + "-ws"
        backend = self.create([task("AR-0001", branch=branch, worktree_key="old-worker")])
        before = backend.load_tasks()
        with self.assertRaisesRegex(RuntimeError, "audit must be privacy-safe"):
            CORE.mutate(binding_recovery_args(old_branch=branch), "recover-worktree-binding")
        self.assertEqual(before, backend.load_tasks())

    def test_binding_recovery_sqlite_audit_and_exact_fences(self) -> None:
        self.configure_core(backend="sqlite")
        binding = bound_envelope()
        item = task("AR-0001", branch="feature/old", worktree_key="old-worker")
        item[1].update(binding)
        backend = self.create([item])
        CORE.export_sqlite_projections()
        for changes in (
            {"expected_revision": 2},
            {"old_branch": "feature/wrong"},
            {"old_worktree_key": "wrong"},
            {"note": "pass" + "word=fixture-secret"},
        ):
            with self.subTest(changes=changes), self.assertRaises(RuntimeError):
                CORE.mutate(binding_recovery_args(**changes), "recover-worktree-binding")
            self.assertEqual(1, backend.load_tasks()[0][1]["task_revision"])
        with patch.object(binding_recovery, "require_product_worktree"):
            CORE.mutate(
                binding_recovery_args(branch="feature/new", worktree_key="new-worker"),
                "recover-worktree-binding",
            )
        _, updated, body = backend.load_tasks()[0]
        self.assertEqual(
            ("feature/new", "new-worker", 2),
            (updated["branch"], updated["worktree_key"], updated["task_revision"]),
        )
        self.assertIn("old-worker on feature/old", body)
        self.assertIn("new-worker on feature/new", " ".join(body.split()))
        self.assertIn("verified inactive", body)
        self.assertIn(str(binding["execution_envelope_digest"]), body)
        self.assertIn(str(binding["execution_envelope_ref"]), body)
        self.assertTrue(updated["execution_envelope_rebind_required"])
        self.assertNotIn("execution_envelope", updated)
        with self.assertRaisesRegex(RuntimeError, "newly bound"):
            CORE.run_envelope_timeout(argparse.Namespace(task="AR-0001"))
        projection = (self.tasks / "AR-0001-test.md").read_bytes()
        CORE.export_sqlite_projections()
        self.assertEqual(projection, (self.tasks / "AR-0001-test.md").read_bytes())

    def test_sqlite_rollback_cannot_change_retired_envelope_specification(self) -> None:
        self.configure_core(backend="sqlite")
        item = task("AR-0001", branch="feature/old", worktree_key="old-worker")
        item[1].update(bound_envelope())
        backend = self.create([item])
        CORE.export_sqlite_projections()
        CORE.mutate(binding_recovery_args(), "recover-worktree-binding")
        before = backend.load_tasks()[0]
        checkpoint = {
            "state": {"id": "AR-0001", "status": "open", "spec_revision": 2},
            "name": "AR-0001-r0001",
            "source_commit": "a" * 40,
        }
        with self.assertRaisesRegex(RuntimeError, "specification conflicts"):
            CORE.mutate(
                argparse.Namespace(
                    task="AR-0001", expected_revision=2, rollback_checkpoint=checkpoint
                ),
                "rollback",
            )
        self.assertEqual(before, backend.load_tasks()[0])

    def test_binding_recovery_sqlite_race(self) -> None:
        self.configure_core(backend="sqlite")
        backend = self.create([task("AR-0001", branch="feature/old", worktree_key="old-worker")])
        CORE.export_sqlite_projections()
        context = multiprocessing.get_context("fork")
        start = context.Event()
        outcomes: Any = context.Queue()
        workers = [
            context.Process(target=sqlite_binding_recovery_worker, args=(start, outcomes))
            for _ in range(2)
        ]
        for worker in workers:
            worker.start()
        start.set()
        for worker in workers:
            worker.join(10)
            self.assertEqual(0, worker.exitcode)
        self.assertEqual(
            ["accepted", "rejected"], sorted(outcomes.get(timeout=2)[0] for _ in workers)
        )
        self.assertEqual(
            ("", "", 2),
            tuple(
                backend.load_tasks()[0][1][name]
                for name in ("branch", "worktree_key", "task_revision")
            ),
        )

    def test_binding_recovery_projection_failure_is_recoverable(self) -> None:
        self.configure_core(backend="sqlite")
        backend = self.create([task("AR-0001", branch="feature/old", worktree_key="old-worker")])
        CORE.export_sqlite_projections()
        with (
            patch.object(CORE, "export_sqlite_projections", side_effect=OSError(28, "disk full")),
            self.assertRaisesRegex(CORE.StorageCommittedError, "SQLITE_COMMITTED_EXPORT_FAILED"),
        ):
            CORE.mutate(binding_recovery_args(), "recover-worktree-binding")
        self.assertEqual(2, backend.load_tasks()[0][1]["task_revision"])
        self.assertIn("feature/old", (self.tasks / "AR-0001-test.md").read_text())
        CORE.export_sqlite_projections()
        projected = (self.tasks / "AR-0001-test.md").read_text()
        self.assertIn("verified inactive", projected)
        self.assertIn('"branch": ""', projected)

    def test_private_history_repair_is_atomic_and_revision_fenced(self) -> None:
        entry = "- 2026-09-08T00:00:00+00:00: note in /" + "home/user/private.\n"
        digest = hashlib.sha256(entry.encode()).hexdigest()
        backend = self.create([(task("AR-0001")[0], task("AR-0001")[1], "# Test\n\n" + entry)])
        with sqlite3.connect(self.database) as connection:
            connection.execute(
                "UPDATE events SET note=?, recorded_at=? WHERE task_id=? AND revision=?",
                ("note in /" + "home/user/private.", "2026-09-08T00:00:00+00:00", "AR-0001", 1),
            )

        def check(_path: Path, value: str) -> bool:
            return "/" + "home/" in value

        with self.assertRaisesRegex(RuntimeError, "stale"):
            backend.repair_private_history("AR-0001", 2, digest, "2026-09-09", check, 8)
        with self.assertRaisesRegex(RuntimeError, "lowercase"):
            backend.repair_private_history("AR-0001", 1, "bad", "2026-09-09", check, 8)
        with self.assertRaisesRegex(RuntimeError, "outside"):
            backend.repair_private_history("AR-0001", 1, "0" * 64, "2026-09-09", check, 8)
        backend.repair_private_history("AR-0001", 1, digest, "2026-09-09", check, 8)
        _, meta, body = backend.load_tasks()[0]
        self.assertEqual(2, meta["task_revision"])
        self.assertIn(digest, body)
        self.assertNotIn("user/private", body)
        with sqlite3.connect(self.database) as connection:
            events = list(connection.execute("SELECT revision,note FROM events ORDER BY revision"))
        self.assertEqual([1, 2], [row[0] for row in events])
        self.assertNotIn("user/private", repr(events))
        self.assertIn(
            hashlib.sha256(("note in /" + "home/user/private.").encode()).hexdigest(), events[0][1]
        )

    def test_private_history_repair_rejects_active_or_nonprivate_entries(self) -> None:
        from tools.sqlite_storage import (
            private_history_candidates,
            redact_private_history_entry,
            validate_private_history_target,
        )

        entry = "- 2026-09-08T00:00:00+00:00: ordinary note.\n"
        digest = hashlib.sha256(entry.encode()).hexdigest()
        with self.assertRaisesRegex(RuntimeError, "no privacy finding"):
            redact_private_history_entry(entry, digest, lambda _: False)
        meta = task("AR-0001", status="in_progress", owner="worker", claim_expires="future")[1]
        with self.assertRaisesRegex(RuntimeError, "inactive"):
            validate_private_history_target(meta, 1)
        with self.assertRaisesRegex(RuntimeError, "too many"):
            private_history_candidates((entry + "\n") * 1025, lambda _: True)

    def test_private_history_rejects_split_entry_before_inspection_and_repair(self) -> None:
        from tools.sqlite_storage import private_history_candidates, redact_private_history_entry

        entry = "- 2026-09-08T00:00:00+00:00: private /" + "home/user/file.\n"
        digest = hashlib.sha256(entry.encode()).hexdigest()
        for continuation in ("  ", " ", "\t"):
            body = "# Task\n\n" + entry + "\n" + continuation + "private continuation\n"
            for operation in (
                lambda text=body: private_history_candidates(text, lambda _: True),
                lambda text=body: redact_private_history_entry(text, digest, lambda _: True),
            ):
                with (
                    self.subTest(continuation=continuation),
                    self.assertRaisesRegex(RuntimeError, "ambiguous history continuation"),
                ):
                    operation()

    def test_private_history_never_redacts_timestamped_description(self) -> None:
        from tools.sqlite_storage import private_history_candidates, redact_private_history_entry

        description = "- 2026-09-08T00:00:00+00:00: private /" + "home/user/file.\n"
        history = "- 2026-09-09T00:00:00+00:00: actual history.\n"
        body = "# Task\n\n" + description + "\nDescription ends here.\n\n" + history
        self.assertEqual([], private_history_candidates(body, lambda value: "home/" in value))
        with self.assertRaisesRegex(RuntimeError, "exactly one"):
            redact_private_history_entry(
                body, hashlib.sha256(description.encode()).hexdigest(), lambda _: True
            )

    def test_private_history_rejects_description_bullet_adjacent_to_history(self) -> None:
        from tools.sqlite_storage import private_history_candidates

        body = (
            "# Task\n\n- 2026-09-08T00:00:00+00:00: description.\n"
            "- 2026-09-09T00:00:00+00:00: actual history.\n"
        )
        with self.assertRaisesRegex(RuntimeError, "blank separator"):
            private_history_candidates(body, lambda _: True)

    def test_sqlite_history_boundary_excludes_timestamped_description(self) -> None:
        description = "- 2026-09-08T00:00:00+00:00: private /" + "home/user/file.\n"
        history = "- 2026-09-09T00:00:00+00:00: actual history.\n"
        body = "# Task\n\n" + description + "\n" + history
        path, meta, _ = task("AR-0001")
        backend = self.create([(path, meta, body)])
        digest = hashlib.sha256(description.encode()).hexdigest()
        for boundary, message in ((len(body) - len(history), "outside"), (1, "boundary")):
            with self.subTest(boundary=boundary), self.assertRaisesRegex(RuntimeError, message):
                backend.repair_private_history(
                    "AR-0001",
                    1,
                    digest,
                    "2026-09-10",
                    lambda _, value: "home/" in value,
                    boundary,
                )
            self.assertEqual(body, backend.load_tasks()[0][2])

    def test_sqlite_rejects_new_private_note_before_commit(self) -> None:
        backend = self.create()
        self.configure_core(backend="sqlite")
        CORE.export_sqlite_projections()
        CORE.mutate(argparse.Namespace(task="AR-0001", owner="worker", lease_minutes=10), "claim")
        before = backend.load_tasks()[0]
        with self.assertRaisesRegex(RuntimeError, "newly introduced"):
            CORE.mutate(
                argparse.Namespace(
                    task="AR-0001",
                    owner="worker",
                    expected_revision=2,
                    note="private /" + "home/user/file",
                    next_action=None,
                    status=None,
                ),
                "update",
            )
        self.assertEqual(before, backend.load_tasks()[0])

    def test_sqlite_rejects_private_note_split_by_wrapping(self) -> None:
        backend = self.create()
        self.configure_core(backend="sqlite")
        CORE.export_sqlite_projections()
        CORE.mutate(argparse.Namespace(task="AR-0001", owner="worker", lease_minutes=10), "claim")
        before = backend.load_tasks()[0]
        with self.assertRaisesRegex(RuntimeError, "credential"):
            CORE.mutate(
                argparse.Namespace(
                    task="AR-0001",
                    owner="worker",
                    expected_revision=2,
                    note="x " * 40 + "pass" + "word=" + "y" * 50,
                    status=None,
                ),
                "update",
            )
        self.assertEqual(before, backend.load_tasks()[0])

    def test_sqlite_rejects_generated_private_recovery_note(self) -> None:
        backend = self.create()
        self.configure_core(backend="sqlite")
        CORE.export_sqlite_projections()
        before = backend.load_tasks()[0]
        args = argparse.Namespace(task="AR-0001", expected_revision=1)
        with (
            patch.object(CORE, "apply_transition", return_value="recovered by ai" + "-ws"),
            self.assertRaisesRegex(RuntimeError, "private host alias"),
        ):
            CORE.mutate(args, "repair-legacy-binding")
        self.assertEqual(before, backend.load_tasks()[0])

    def test_sqlite_rejects_windows_path_in_decoded_metadata(self) -> None:
        backend = self.create()
        self.configure_core(backend="sqlite")
        CORE.export_sqlite_projections()
        CORE.mutate(argparse.Namespace(task="AR-0001", owner="worker", lease_minutes=10), "claim")
        before = backend.load_tasks()[0]
        with self.assertRaisesRegex(RuntimeError, "Windows"):
            CORE.mutate(
                argparse.Namespace(
                    task="AR-0001",
                    owner="worker",
                    expected_revision=2,
                    status=None,
                    note="Safe note.",
                    summary="C:\\Users\\private\\file",
                ),
                "update",
            )
        self.assertEqual(before, backend.load_tasks()[0])

    def test_sqlite_rejects_replacing_existing_private_windows_path(self) -> None:
        path, meta, body = task("AR-0001")
        meta["summary"] = "C:\\Users\\first\\file"
        backend = self.create([(path, meta, body)])
        self.configure_core(backend="sqlite")
        before = backend.load_tasks()[0]
        with self.assertRaisesRegex(RuntimeError, "Windows"):
            CORE.mutate(
                argparse.Namespace(task="AR-0001", owner="worker", lease_minutes=10), "claim"
            )
        self.assertEqual(before, backend.load_tasks()[0])

    def test_private_history_repair_rejects_nested_markdown(self) -> None:
        from tools.sqlite_storage import redact_private_history_entry

        for line in ("  - unrelated", "    - unrelated", "    code", "  ~~~", "  | table"):
            with self.subTest(line=line):
                entry = "- 2026-09-08T00:00:00+00:00: private /" + "home/user/file.\n" + line + "\n"
                with self.assertRaisesRegex(RuntimeError, "structural markdown"):
                    redact_private_history_entry(
                        entry, hashlib.sha256(entry.encode()).hexdigest(), lambda _: True
                    )

    def test_sqlite_rejects_private_in_place_envelope_replacement(self) -> None:
        from test_execution_envelope_replacement import ReplacementTests, _envelope

        replacement = ReplacementTests()
        meta = replacement._meta()
        meta["execution_envelope_replacements"] = []
        path, defaults, body = task("AR-0001")
        defaults.update(meta)
        backend = self.create([(path, defaults, body)])
        self.configure_core(backend="sqlite")
        before = backend.load_tasks()[0]
        args = replacement._args()
        args.envelope_ref = "envelopes/ai" + "-ws-e2.json"
        with (
            patch.object(CORE, "require_role_admission"),
            patch.object(CORE.execution_envelope, "load", return_value=(_envelope(2), "", [])),
            self.assertRaisesRegex(RuntimeError, "private host alias"),
        ):
            CORE.mutate(args, "replace-envelope")
        self.assertEqual(before, backend.load_tasks()[0])

    def test_private_history_repair_rejects_suffix_only_event_match(self) -> None:
        entry = "- 2026-09-08T00:00:00+00:00: prefix: private /" + "home/user/file.\n"
        path, meta, _ = task("AR-0001")
        backend = self.create([(path, meta, entry)])
        with sqlite3.connect(self.database) as connection:
            connection.execute(
                "UPDATE events SET note=?, recorded_at=? WHERE task_id=?",
                ("private /" + "home/user/file.", "2026-09-08T00:00:00+00:00", "AR-0001"),
            )
        with self.assertRaisesRegex(RuntimeError, "unmatched"):
            backend.repair_private_history(
                "AR-0001",
                1,
                hashlib.sha256(entry.encode()).hexdigest(),
                "2026-09-09",
                lambda _path, value: "home/" in value,
                0,
            )
        self.assertEqual(entry, backend.load_tasks()[0][2])

    def test_private_history_repair_rejects_wrong_event_timestamp(self) -> None:
        entry = "- 2026-09-08T00:00:00+00:00: private /" + "home/user/file.\n"
        path, meta, _ = task("AR-0001")
        backend = self.create([(path, meta, entry)])
        with sqlite3.connect(self.database) as connection:
            connection.execute(
                "UPDATE events SET note=?, recorded_at=? WHERE task_id=?",
                ("private /" + "home/user/file.", "2026-09-09T00:00:00+00:00", "AR-0001"),
            )
        with self.assertRaisesRegex(RuntimeError, "timestamp"):
            backend.repair_private_history(
                "AR-0001",
                1,
                hashlib.sha256(entry.encode()).hexdigest(),
                "2026-09-09",
                lambda _path, value: "home/" in value,
                0,
            )
        self.assertEqual(entry, backend.load_tasks()[0][2])

    def test_sqlite_repair_command_restores_projections_and_doctor(self) -> None:
        entry = "- 2026-09-08T00:00:00+00:00: private /" + "home/user/file.\n"
        digest = hashlib.sha256(entry.encode()).hexdigest()
        path, meta, _ = task("AR-0001")
        backend = self.create([(path, meta, "# Test\n\n" + entry)])
        self.configure_core(backend="sqlite")
        CORE.write_task(self.tasks / path.name, meta, "# Test\n\n" + entry)
        self.assertTrue(CORE.privacy_errors())
        CORE.repair_private_history(
            argparse.Namespace(
                task="AR-0001", expected_revision=1, entry_sha256=digest, history_start=8
            )
        )
        self.assertEqual([], CORE.privacy_errors())
        self.assertEqual(2, backend.load_tasks()[0][1]["task_revision"])

    def test_sqlite_repair_reports_committed_export_failure(self) -> None:
        entry = "- 2026-09-08T00:00:00+00:00: private /" + "home/user/file.\n"
        path, meta, _ = task("AR-0001")
        backend = self.create([(path, meta, entry)])
        self.configure_core(backend="sqlite")
        args = argparse.Namespace(
            task="AR-0001",
            expected_revision=1,
            entry_sha256=hashlib.sha256(entry.encode()).hexdigest(),
            history_start=0,
        )
        with (
            patch.object(CORE, "export_sqlite_projections", side_effect=OSError("injected")),
            self.assertRaisesRegex(CORE.StorageCommittedError, "SQLITE_COMMITTED_EXPORT_FAILED"),
        ):
            CORE.repair_private_history(args)
        self.assertEqual(2, backend.load_tasks()[0][1]["task_revision"])
        self.assertNotIn("user/file", backend.load_tasks()[0][2])

    def test_multiple_private_histories_can_be_repaired_incrementally(self) -> None:
        entry = "- 2026-09-08T00:00:00+00:00: private /" + "home/user/file.\n"
        first_path, first_meta, _ = task("AR-0001")
        second_path, second_meta, _ = task("AR-0002")
        backend = self.create(
            [
                (first_path, first_meta, "# Test\n\n" + entry),
                (second_path, second_meta, "# Test\n\n" + entry),
            ]
        )
        self.configure_core(backend="sqlite")
        for task_id in ("AR-0001", "AR-0002"):
            args = argparse.Namespace(
                task=task_id,
                expected_revision=1,
                entry_sha256=hashlib.sha256(entry.encode()).hexdigest(),
                history_start=8,
            )
            if task_id == "AR-0001":
                with self.assertRaisesRegex(
                    CORE.StorageCommittedError, "SQLITE_COMMITTED_EXPORT_FAILED"
                ):
                    CORE.repair_private_history(args)
            else:
                CORE.repair_private_history(args)
        self.assertEqual([2, 2], [meta["task_revision"] for _, meta, _ in backend.load_tasks()])
        self.assertTrue(all("user/file" not in body for _, _, body in backend.load_tasks()))

    def test_private_history_repair_rolls_back_event_updates_on_failure(self) -> None:
        entry = "- 2026-09-08T00:00:00+00:00: private /" + "home/user/file.\n"
        digest = hashlib.sha256(entry.encode()).hexdigest()
        path, meta, _ = task("AR-0001")
        backend = self.create([(path, meta, entry)])
        with sqlite3.connect(self.database) as connection:
            connection.execute(
                "UPDATE events SET note=? WHERE task_id=?",
                ("private /" + "home/user/file.", "AR-0001"),
            )
            connection.execute(
                "CREATE TRIGGER fail_history_repair BEFORE UPDATE ON tasks "
                "BEGIN SELECT RAISE(ABORT, 'injected failure'); END"
            )
        with self.assertRaises(RuntimeError):
            backend.repair_private_history(
                "AR-0001", 1, digest, "2026-09-09", lambda _path, value: "home/" in value, 0
            )
        self.assertEqual(entry, backend.load_tasks()[0][2])
        with sqlite3.connect(self.database) as connection:
            self.assertIn("user/file", connection.execute("SELECT note FROM events").fetchone()[0])

    def test_private_history_repair_rejects_ambiguous_event_association(self) -> None:
        first = "- 2026-09-08T00:00:00+00:00: private /" + "home/user/file.\n"
        second = "- 2026-09-09T00:00:00+00:00: private /" + "home/user/file.\n"
        path, meta, _ = task("AR-0001")
        backend = self.create([(path, meta, first + "\n" + second)])
        with sqlite3.connect(self.database) as connection:
            connection.execute(
                "UPDATE events SET note=? WHERE task_id=?",
                ("private /" + "home/user/file.", "AR-0001"),
            )
        with self.assertRaisesRegex(RuntimeError, "ambiguous"):
            backend.repair_private_history(
                "AR-0001",
                1,
                hashlib.sha256(first.encode()).hexdigest(),
                "2026-09-10",
                lambda _path, value: "home/" in value,
                0,
            )
        self.assertEqual(first + "\n" + second, backend.load_tasks()[0][2])

    def test_private_history_repair_rejects_corrupt_authority(self) -> None:
        entry = "- 2026-09-08T00:00:00+00:00: private /" + "home/user/file.\n"
        path, meta, _ = task("AR-0001")
        backend = self.create([(path, meta, entry)])
        with sqlite3.connect(self.database) as connection:
            connection.execute("PRAGMA foreign_keys=OFF")
            connection.execute(
                "INSERT INTO events(task_id,revision,kind,recorded_at,note) VALUES(?,?,?,?,?)",
                ("AR-9999", 1, "update", "2026-09-08", "orphan"),
            )
        with self.assertRaisesRegex(RuntimeError, "foreign key"):
            backend.repair_private_history(
                "AR-0001",
                1,
                hashlib.sha256(entry.encode()).hexdigest(),
                "2026-09-09",
                lambda _path, value: "home/" in value,
                0,
            )
        self.assertEqual(entry, backend.load_tasks()[0][2])

    def test_private_history_concurrent_repairs_have_one_winner(self) -> None:
        from concurrent.futures import ThreadPoolExecutor

        entry = "- 2026-09-08T00:00:00+00:00: private /" + "home/user/file.\n"
        path, meta, _ = task("AR-0001")
        backend = self.create([(path, meta, entry)])
        digest = hashlib.sha256(entry.encode()).hexdigest()

        def attempt() -> str:
            try:
                backend.repair_private_history(
                    "AR-0001", 1, digest, "2026-09-09", lambda _path, value: "home/" in value, 0
                )
            except RuntimeError as error:
                return str(error)
            return "ok"

        with ThreadPoolExecutor(max_workers=2) as executor:
            outcomes = list(executor.map(lambda _: attempt(), range(2)))
        self.assertEqual(1, outcomes.count("ok"))
        self.assertTrue(any("stale" in outcome for outcome in outcomes))

    def test_change_drift_history_round_trips_and_keeps_the_revision_fence(self) -> None:
        record = change_drift._record(
            "baseline",
            "AR-0001",
            1,
            "2026-10-12T00:00:00+00:00",
            {"head": "", "entries": [], "scope": ["src"]},
        )
        backend = self.create([task("AR-0001", change_drift=[record])])
        self.assertEqual([record], backend.load_tasks()[0][1]["change_drift"])

        def append(meta: dict[str, Any], _tasks: list[Any]) -> tuple[str, str]:
            history = change_drift.records(meta)
            meta["change_drift"] = [
                *history,
                change_drift.rescope(
                    "AR-0001", 2, "2026-10-12T00:01:00+00:00", record["digest"], ["src", "tests"]
                ),
            ]
            return "rescope", "# Test\n"

        backend.mutate("AR-0001", 1, "change-drift", "2026-10-12T00:01:00+00:00", append)
        self.assertEqual(2, len(backend.load_tasks()[0][1]["change_drift"]))
        with self.assertRaisesRegex(RuntimeError, "stale revision"):
            backend.mutate("AR-0001", 1, "change-drift", "2026-10-12T00:02:00+00:00", append)

    def test_authority_sidecar_descriptor_failures_are_fail_closed(self) -> None:
        with TemporaryDirectory() as directory:
            root = Path(directory)
            root.chmod(0o700)
            authority = root / "authority.sqlite"
            authority.write_bytes(b"authority")
            parent = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                with self.assertRaisesRegex(RuntimeError, "sidecar is unavailable"):
                    SQLiteAuthorityBinding._open_retained(parent, "missing-wal", "sidecar")

                hardlink_source = root / "hardlink-source"
                hardlink_source.write_bytes(b"unsafe")
                os.link(hardlink_source, root / "unsafe-wal")
                with self.assertRaisesRegex(RuntimeError, "sidecar is unsafe"):
                    SQLiteAuthorityBinding._open_retained(parent, "unsafe-wal", "sidecar")

                retained = root / "retained-wal"
                retained.write_bytes(b"retained")
                retained.chmod(0o600)
                descriptor, identity = SQLiteAuthorityBinding._open_retained(
                    parent, retained.name, "sidecar"
                )
                try:
                    retained.unlink()
                    with self.assertRaisesRegex(RuntimeError, "sidecar is unavailable"):
                        SQLiteAuthorityBinding._assert_retained(
                            parent, retained.name, descriptor, identity, "sidecar"
                        )
                    retained.write_bytes(b"replacement")
                    retained.chmod(0o600)
                    with self.assertRaisesRegex(RuntimeError, "sidecar identity changed"):
                        SQLiteAuthorityBinding._assert_retained(
                            parent, retained.name, descriptor, identity, "sidecar"
                        )
                    retained.chmod(0o644)
                    with self.assertRaisesRegex(RuntimeError, "sidecar identity changed"):
                        SQLiteAuthorityBinding._assert_retained(
                            parent, retained.name, descriptor, identity, "sidecar"
                        )
                finally:
                    os.close(descriptor)

                with self.assertRaisesRegex(RuntimeError, "sidecar is unavailable"):
                    SQLiteAuthorityBinding._open_sidecar_set(parent, authority)
            finally:
                os.close(parent)

    def test_retained_authority_parent_identity_rejects_ancestor_replacement(self) -> None:
        with TemporaryDirectory() as directory:
            root = Path(directory)
            authority = root / "authority.sqlite"
            authority.write_bytes(b"authority")
            parent = root.stat()
            with self.assertRaisesRegex(RuntimeError, "parent identity changed"):
                SQLiteAuthorityBinding._assert_parent_identity(
                    authority, (parent.st_dev, parent.st_ino), (parent.st_dev, parent.st_ino + 1)
                )

    def setUp(self) -> None:
        self.temporary = TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.tasks = self.root / "tasks"
        self.tasks.mkdir()
        self.database = self.root / ".runtime/coordinator.sqlite3"

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def create(
        self,
        tasks: list[Any] | None = None,
        *,
        session_records: list[dict[str, Any]] | None = None,
    ) -> SQLiteBackend:
        create_database(
            self.database,
            BINDING,
            tasks or [task("AR-0001")],
            imported_at="2026-09-08T00:00:00+00:00",
            source_backend="git",
            source_checkpoint="a" * 40,
            session_records=session_records or (),
        )
        return SQLiteBackend(self.database, BINDING, self.tasks)

    def configure_core(self, *, backend: str = "git") -> None:
        """Point the CLI module at this isolated project fixture."""
        CORE.ROOT = self.root
        CORE.TASKS = self.tasks
        CORE.RUNTIME = self.root / ".runtime"
        CORE.LOCK = CORE.RUNTIME / "state.lock"
        CORE.CONFIG = CORE.RUNTIME / "config.json"
        CORE.REPLICA_BLOCKED = CORE.RUNTIME / "replica-blocked.json"
        CORE.PROJECT_CONFIG = self.root / ".handoffctl.json"
        CORE.BINDING = self.root / "coordinator.binding.json"
        CORE.BACKEND_CONFIG = self.root / "coordinator.backend.json"
        CORE.CONTROL_DATABASE = CORE.RUNTIME / "coordinator.control.sqlite3"
        CORE.AUTHORITY_MARKER = CORE.RUNTIME / "coordinator.authority-marker.json"
        CORE.AUTHORITY_LIFECYCLE = CORE.RUNTIME / "coordinator.authority-lifecycle.json"
        CORE.AUTHORITY_LOCK = CORE.RUNTIME / "coordinator.authority.lock"
        CORE.CONTROL_BINDING = CORE.RUNTIME / "coordinator.control-binding.json"
        CORE.CONTROL_LOCK = CORE.RUNTIME / ".coordinator.control.sqlite3.lock"
        CORE.DATABASE = self.database
        CORE.PROJECT_CONFIG.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "project_id": BINDING["project_id"],
                    "project_name": "test-project",
                    "project_title": "Test Project",
                    "status_view": False,
                    "commit_signoff": False,
                }
            )
        )
        CORE.BINDING.write_text(json.dumps(BINDING))
        CORE.BACKEND_CONFIG.write_text(
            json.dumps(
                {"schema_version": 1, "project_id": BINDING["project_id"], "backend": backend}
            )
        )

    def test_incomplete_recovery_blocks_read_and_mutation_backends(self) -> None:
        self.configure_core(backend="sqlite")
        self.create()
        (CORE.RUNTIME / ".recovery-incomplete").touch()
        with self.assertRaisesRegex(RuntimeError, "recovery is incomplete"):
            CORE.storage_backend()
        with self.assertRaisesRegex(RuntimeError, "recovery is incomplete"):
            CORE.mutating_sqlite_backend()
        with self.assertRaisesRegex(RuntimeError, "recovery is incomplete"):
            CORE._assert_storage_binding(BINDING)

    def enable_additive_policy(self) -> bytes:
        """Commit the supported project policy in this backend fixture."""
        payload = (
            json.dumps(
                {
                    "schema_version": 1,
                    "additional_evidence_classes": [
                        "hosted",
                        "offline",
                        "privacy",
                        "journey",
                        "quality",
                    ],
                }
            )
            + "\n"
        ).encode()
        (self.root / "task-spec-policy.json").write_bytes(payload)
        subprocess.run(  # noqa: S603
            ["/usr/bin/git", "init", "-q", str(self.root)], check=True
        )
        subprocess.run(  # noqa: S603
            ["/usr/bin/git", "-C", str(self.root), "add", "task-spec-policy.json"],
            check=True,
        )
        subprocess.run(  # noqa: S603
            [
                "/usr/bin/git",
                "-C",
                str(self.root),
                "-c",
                "user.name=Policy Test",
                "-c",
                "user.email=policy@example.invalid",
                "commit",
                "-qm",
                "policy fixture",
            ],
            check=True,
        )
        return payload

    def write_git_tasks(self, values: list[Any] | None = None) -> None:
        for path, meta, body in values or [task("AR-0001")]:
            CORE.write_task(self.tasks / path.name, meta, body)
        CORE.atomic(self.root / "CURRENT.md", CORE.render_current(CORE.git_tasks()))

    def test_database_is_wal_full_durable_bound_and_strict(self) -> None:
        backend = self.create()
        connection = sqlite3.connect(self.database)
        self.assertEqual("wal", connection.execute("PRAGMA journal_mode").fetchone()[0])
        self.assertEqual(2, connection.execute("PRAGMA synchronous").fetchone()[0])
        self.assertEqual(
            "strict",
            connection.execute(
                "SELECT strict FROM pragma_table_list WHERE name='tasks'"
            ).fetchone()[0]
            and "strict",
        )
        connection.close()
        self.assertEqual("AR-0001", backend.load_tasks()[0][1]["id"])
        copied = SQLiteBackend(self.database, {**BINDING, "project_id": "other"}, self.tasks)
        with self.assertRaisesRegex(RuntimeError, "BINDING_MISMATCH"):
            copied.load_tasks()

    def test_authority_writer_death_rolls_back_uncommitted_wal_update(self) -> None:
        """Diagnostic SQLite WAL rollback only; no fencing or refinement claim."""
        backend = self.create()
        ready = self.database.with_name(self.database.name + ".ready")
        process = subprocess.Popen(  # noqa: S603 - fixed interpreter and test script
            [sys.executable, "-c", _CRASHING_AUTHORITY_SCRIPT, str(self.database)],
            cwd=ROOT,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            deadline = time.monotonic() + 10
            while not ready.exists() and time.monotonic() < deadline:
                if process.poll() is not None:
                    stdout, stderr = process.communicate()
                    self.fail(
                        f"authority crash fixture exited early: {process.returncode}; "
                        f"stdout={stdout!r}; stderr={stderr!r}"
                    )
                time.sleep(0.01)
            self.assertTrue(ready.exists(), "authority crash fixture did not reach WAL checkpoint")
            self.assertEqual("uncommitted-wal", ready.read_text(encoding="utf-8").strip())
            self.assertEqual(-signal.SIGKILL, process.wait(timeout=10))
            stdout, stderr = process.communicate()
            self.assertEqual("", stdout)
            self.assertEqual("", stderr)
        finally:
            if process.poll() is None:
                process.kill()
            process.communicate(timeout=5)

        task_row = next(item for item in backend.load_tasks() if item[1]["id"] == "AR-0001")
        self.assertEqual(1, task_row[1]["task_revision"])
        self.assertEqual("# Test\n", task_row[2])
        self.assertEqual([], backend.integrity_errors())

    def test_exact_revision_cas_events_and_aba_prevention(self) -> None:
        backend = self.create()

        def update(meta: dict[str, Any], _tasks: list[Any]) -> tuple[str, str]:
            meta["summary"] = "changed"
            return "changed", "body"

        backend.mutate("AR-0001", 1, "update", "2026-09-08T00:01:00+00:00", update)
        with self.assertRaisesRegex(RuntimeError, "stale revision"):
            backend.mutate("AR-0001", 1, "update", "2026-09-08T00:02:00+00:00", update)
        connection = sqlite3.connect(self.database)
        self.assertEqual(2, connection.execute("SELECT revision FROM tasks").fetchone()[0])
        self.assertEqual(2, connection.execute("SELECT count(*) FROM events").fetchone()[0])
        connection.close()

    def test_bind_worktree_uses_the_same_live_owner_and_identity_fence(self) -> None:
        active = task("AR-0001", status="in_progress")
        active[1].update(
            owner="worker-a",
            claim_expires="2099-01-01T00:00:00+00:00",
        )
        conflict = task("AR-0002", status="in_progress")
        conflict[1].update(
            owner="worker-b",
            claim_expires="2099-01-01T00:00:00+00:00",
            branch="repair/existing",
            worktree_key="existing-worker",
        )
        candidate = task("AR-0003", status="in_progress")
        candidate[1].update(owner="worker-c", claim_expires="2099-01-01T00:00:00+00:00")
        backend = self.create([active, conflict, candidate])
        self.configure_core(backend="sqlite")
        CORE.RUNTIME.mkdir(exist_ok=True)
        CORE.CONFIG.write_text(
            json.dumps(
                {
                    "projects_root": str(self.root.parent),
                    "product_worktree": "product",
                    "github_repository": "owner/product",
                    "push_enabled": False,
                }
            )
        )
        args = argparse.Namespace(
            task="AR-0001",
            owner="worker-a",
            expected_revision=1,
            branch="repair/ar-0001",
            worktree_key="worker-one",
        )
        CORE.mutate(args, "bind-worktree")
        bound = next(item[1] for item in backend.load_tasks() if item[1]["id"] == "AR-0001")
        self.assertEqual(
            ("repair/ar-0001", "worker-one", 2),
            (bound["branch"], bound["worktree_key"], bound["task_revision"]),
        )
        connection = sqlite3.connect(self.database)
        events_before = connection.execute("SELECT count(*) FROM events").fetchone()[0]
        connection.close()
        self.assertEqual(
            "Worktree worker-one on branch repair/ar-0001 is already bound.",
            CORE.mutate(
                argparse.Namespace(**{**vars(args), "expected_revision": 2}), "bind-worktree"
            ),
        )
        replayed = next(item[1] for item in backend.load_tasks() if item[1]["id"] == "AR-0001")
        self.assertEqual(2, replayed["task_revision"])
        connection = sqlite3.connect(self.database)
        self.assertEqual(
            events_before, connection.execute("SELECT count(*) FROM events").fetchone()[0]
        )
        connection.close()
        with self.assertRaisesRegex(RuntimeError, "identity conflicts with an active task"):
            CORE.mutate(
                argparse.Namespace(
                    task="AR-0003",
                    owner="worker-c",
                    expected_revision=1,
                    branch="repair/existing",
                    worktree_key="candidate-worker",
                ),
                "bind-worktree",
            )

    def test_sqlite_preserves_a_bound_execution_envelope(self) -> None:
        spec = json.loads(
            (Path(__file__).resolve().parents[1] / "examples/task-specs/AR-0070.json").read_text(
                encoding="utf-8"
            )
        )
        spec["spec_ref"] = "spec.json"
        (self.root / "spec.json").write_text(json.dumps(spec) + "\n", encoding="utf-8")
        active = task("AR-0001", status="in_progress")
        active[1].update(
            owner="worker-a",
            claim_expires="2099-01-01T00:00:00+00:00",
            spec_ref="spec.json",
            spec_revision=1,
            worktree_key="candidate-worker",
            branch="feature/candidate-worker",
        )
        other = task("AR-0002")
        backend = self.create([active, other])
        self.configure_core(backend="sqlite")
        envelope_path = self.root / "envelopes"
        envelope_path.mkdir()
        payload = {
            "schema_version": 1,
            "envelope_id": "AR-0001-e1",
            "envelope_revision": 1,
            "task": "AR-0001",
            "task_revision": 1,
            "spec_ref": "spec.json",
            "spec_revision": 1,
            "outputs": [{"id": "implementation", "description": "Implement the bounded change."}],
            "non_goals": ["No prompt-derived authorization."],
            "path_scope": {"read": ["src"], "write": ["src"]},
            "command_classes": {"test": {"allowed": True}},
            "evidence": [{"id": "tests", "class": "contract-test", "required": True}],
            "stop_conditions": [{"id": "scope", "kind": "deny"}],
        }
        (envelope_path / "AR-0001-e1.json").write_text(json.dumps(payload), encoding="utf-8")
        CORE.mutate(
            argparse.Namespace(
                task="AR-0001",
                owner="worker-a",
                expected_revision=1,
                envelope_ref="envelopes/AR-0001-e1.json",
                envelope_revision=1,
            ),
            "bind-envelope",
        )
        bound = backend.load_tasks()[0][1]
        self.assertEqual("envelopes/AR-0001-e1.json", bound["execution_envelope_ref"])
        self.assertEqual(1, bound["execution_envelope_revision"])
        self.assertEqual(1, bound["execution_envelope_task_revision"])
        self.assertRegex(str(bound["execution_envelope_digest"]), r"^sha256:[0-9a-f]{64}$")
        self.assertEqual("AR-0001-e1", bound["execution_envelope"]["envelope_id"])
        projects = self.root / "products"
        (projects / "candidate-worker" / "src").mkdir(parents=True)
        CORE.CONFIG.parent.mkdir(exist_ok=True)
        CORE.CONFIG.write_text(json.dumps({"projects_root": str(projects)}), encoding="utf-8")
        with patch.object(CORE, "sandboxed_envelope_command", return_value=["/bin/true"]):
            self.assertEqual(
                0,
                CORE.cmd_run(
                    argparse.Namespace(
                        task="AR-0001",
                        owner="worker-a",
                        timeout_seconds=5.0,
                        command_class="test",
                        scope_path=[],
                        command=["/bin/true"],
                    )
                ),
            )
        completed = backend.load_tasks()[0][1]
        self.assertNotIn("execution_reservation", completed)
        # Bound runs record the reservation-bound completion receipt before
        # clearing the reservation, so the terminal lifecycle consumes three
        # revisions after the binding mutation, including dispatch authorization.
        self.assertEqual(6, completed["task_revision"])

        def inject_unprojectable_task() -> None:
            connection = sqlite3.connect(self.database)
            connection.execute(
                "UPDATE tasks SET body=? WHERE id=?", ("# " + "x" * 200001, "AR-0002")
            )
            connection.commit()
            connection.close()

        command = [sys.executable, "-c", "pass"]
        argv_hash = hashlib.sha256("\0".join(command).encode()).hexdigest()
        real_run = CORE.subprocess.run

        def run_then_invalidate(*args: Any, **kwargs: Any) -> Any:
            result = real_run(*args, **kwargs)
            if args and args[0] == command:
                inject_unprojectable_task()
            return result

        with (
            patch.object(CORE, "sandboxed_envelope_command", return_value=command),
            patch.object(CORE.subprocess, "run", side_effect=run_then_invalidate),
            self.assertRaisesRegex(CORE.StorageCommittedError, "SQLITE_COMMITTED_EXPORT_FAILED"),
        ):
            CORE.cmd_run(
                argparse.Namespace(
                    task="AR-0001",
                    owner="worker-a",
                    timeout_seconds=5.0,
                    command_class="test",
                    scope_path=[],
                    command=command,
                )
            )
        completed = backend.load_tasks()[0][1]
        self.assertTrue(
            CORE.execution_result_matches(
                completed["execution_reservation"], completed["execution_result"]
            )
        )
        self.assertTrue(backend.has_command_result("AR-0001", "worker-a", argv_hash))
        connection = sqlite3.connect(self.database)
        connection.execute("UPDATE tasks SET body=? WHERE id=?", ("# Test\n", "AR-0002"))
        connection.commit()
        connection.close()
        CORE.mutate(
            argparse.Namespace(
                task="AR-0001",
                owner="worker-a",
                expected_revision=completed["task_revision"],
                execution_id=completed["execution_reservation"]["execution_id"],
                note="Recovered completion.",
            ),
            "execution-finish",
        )
        self.assertNotIn("execution_reservation", backend.load_tasks()[0][1])

    def test_every_write_route_enters_fence_before_sqlite_mutation(self) -> None:
        ordinary = self.create()

        class RejectScope:
            def __enter__(self) -> None:
                raise RuntimeError("mutation fence rejected")

            def __exit__(self, *_args: object) -> Literal[False]:
                return False

        def reject_scope() -> RejectScope:
            return RejectScope()

        fenced = SQLiteBackend(
            self.database,
            BINDING,
            self.tasks,
            mutation_scope=reject_scope,
        )

        def transition(meta: dict[str, Any], _tasks: list[Any]) -> tuple[str, str]:
            meta["summary"] = "must not commit"
            return "update", "must not commit"

        routes: tuple[Callable[[], None], ...] = (
            lambda: fenced.mutate("AR-0001", 1, "update", "2026-09-08T00:01:00+00:00", transition),
            lambda: fenced.update_observations(
                {"": {"branch": "main", "head": "a" * 40, "dirty": False}},
                "2026-09-08T00:01:00+00:00",
            ),
            lambda: fenced.append_command_result(
                "AR-0001", "worker", "a" * 64, 0, "EXIT", "2026-09-08T00:01:00+00:00"
            ),
            lambda: fenced.retire(lambda _tasks: None, lambda: None),
        )
        for route in routes:
            with self.assertRaisesRegex(RuntimeError, "mutation fence rejected"):
                route()
        self.assertEqual(1, ordinary.load_tasks()[0][1]["task_revision"])
        connection = sqlite3.connect(self.database)
        self.assertEqual(
            0, connection.execute("SELECT count(*) FROM command_results").fetchone()[0]
        )
        self.assertEqual(
            "active",
            connection.execute("SELECT value FROM metadata WHERE key='state'").fetchone()[0],
        )
        connection.close()

    def test_real_processes_cannot_double_claim(self) -> None:
        backend = self.create()
        context = multiprocessing.get_context("fork")
        start, outcomes = context.Event(), context.Queue()
        processes = [
            context.Process(
                target=claim_worker,
                args=(str(self.database), str(self.tasks), start, owner, outcomes),
            )
            for owner in ("worker-a", "worker-b")
        ]
        for process in processes:
            process.start()
        start.set()
        results = [outcomes.get(timeout=10) for _ in processes]
        for process in processes:
            process.join(10)
            self.assertEqual(0, process.exitcode)
        self.assertEqual(1, sum(result[0] == "accepted" for result in results))
        row = backend.load_tasks()[0][1]
        self.assertEqual("in_progress", row["status"])
        self.assertIn(row["owner"], ("worker-a", "worker-b"))

    def test_real_processes_cannot_double_reserve_bound_execution(self) -> None:
        """A SQLite CAS admits one subprocess reservation before either can run."""
        spec = json.loads(
            (Path(__file__).resolve().parents[1] / "examples/task-specs/AR-0070.json").read_text(
                encoding="utf-8"
            )
        )
        spec["spec_ref"] = "spec.json"
        (self.root / "spec.json").write_text(json.dumps(spec) + "\n", encoding="utf-8")
        envelope = {
            "schema_version": 1,
            "envelope_id": "AR-0001-e1",
            "envelope_revision": 1,
            "task": "AR-0001",
            "task_revision": 1,
            "spec_ref": "spec.json",
            "spec_revision": 1,
            "outputs": [{"id": "implementation", "description": "Implement the change."}],
            "non_goals": ["No prompt-derived authorization."],
            "path_scope": {"read": ["src"], "write": ["src"]},
            "command_classes": {"test": {"allowed": True}},
            "evidence": [{"id": "tests", "class": "contract-test", "required": True}],
            "stop_conditions": [{"id": "scope", "kind": "deny"}],
        }
        (self.root / "envelopes").mkdir()
        (self.root / "envelopes/AR-0001-e1.json").write_text(json.dumps(envelope), encoding="utf-8")
        active = task("AR-0001", status="in_progress")
        active[1].update(
            owner="worker-a",
            claim_expires="2099-01-01T00:00:00+00:00",
            spec_ref="spec.json",
            spec_revision=1,
        )
        backend = self.create([active])
        self.configure_core(backend="sqlite")
        CORE.mutate(
            argparse.Namespace(
                task="AR-0001",
                owner="worker-a",
                expected_revision=1,
                envelope_ref="envelopes/AR-0001-e1.json",
                envelope_revision=1,
            ),
            "bind-envelope",
        )
        context = multiprocessing.get_context("fork")
        start, outcomes = context.Event(), context.Queue()
        processes = [
            context.Process(
                target=execution_reservation_worker,
                args=(start, outcomes, execution_id, 2),
            )
            for execution_id in ("1" * 32, "2" * 32)
        ]
        for process in processes:
            process.start()
        start.set()
        results = [outcomes.get(timeout=10) for _ in processes]
        for process in processes:
            process.join(10)
            self.assertEqual(0, process.exitcode)
        self.assertEqual(1, sum(result[0] == "accepted" for result in results), results)
        self.assertEqual(1, sum(result[0] == "rejected" for result in results), results)
        reserved = backend.load_tasks()[0][1]
        self.assertEqual(3, reserved["task_revision"])
        self.assertIn(reserved["execution_reservation"]["execution_id"], {"1" * 32, "2" * 32})

    def predispatch_fixture(self) -> tuple[SQLiteBackend, argparse.Namespace]:
        active = task("AR-0001", status="in_progress")
        active[1].update(
            owner="worker-a", claim_expires="2099-01-01T00:00:00+00:00", **bound_envelope()
        )
        backend = self.create([active, task("AR-0002")])
        self.configure_core(backend="sqlite")
        args = argparse.Namespace(
            task="AR-0001",
            owner="worker-a",
            expected_revision=1,
            execution_id="a" * 32,
            execution_expires_at="2099-01-01T00:00:00+00:00",
            command_class="test",
            scope_digest="sha256:" + "b" * 64,
            argv_digest="c" * 64,
        )
        return backend, args

    def test_committed_start_export_failure_recovers_exact_prepared_reservation(self) -> None:
        backend, start = self.predispatch_fixture()
        with (
            patch.object(CORE, "export_sqlite_projections", side_effect=OSError("injected")),
            self.assertRaisesRegex(CORE.StorageCommittedError, "SQLITE_COMMITTED_EXPORT_FAILED"),
        ):
            CORE.mutate(start, "execution-start")
        prepared = backend.load_tasks()[0][1]
        self.assertEqual("prepared", prepared["execution_reservation"]["phase"])
        with closing(sqlite3.connect(self.database)) as connection:
            connection.execute(
                "UPDATE tasks SET body=? WHERE id=?", ("# " + "x" * 200001, "AR-0002")
            )
            connection.commit()
        recovery = argparse.Namespace(
            task="AR-0001", owner="worker-a", expected_revision=2, execution_id="a" * 32
        )
        with self.assertRaisesRegex(CORE.StorageCommittedError, "SQLITE_COMMITTED_EXPORT_FAILED"):
            CORE.mutate(recovery, "recover-pre-dispatch")
        recovered = SQLiteBackend(self.database, BINDING, self.tasks).load_tasks()[0][1]
        self.assertNotIn("execution_reservation", recovered)
        self.assertEqual("a" * 32, recovered["execution_abandonments"][0]["execution_id"])
        self.assertEqual("worker-a", recovered["owner"])
        with self.assertRaisesRegex(RuntimeError, "stale revision"):
            CORE.mutate(recovery, "recover-pre-dispatch")

    def test_dispatch_and_recovery_race_has_one_authority_winner(self) -> None:
        backend, start = self.predispatch_fixture()
        CORE.mutate(start, "execution-start")
        context = multiprocessing.get_context("fork")
        go, outcomes = context.Event(), context.Queue()
        processes = [
            context.Process(target=predispatch_race_worker, args=(go, outcomes, kind))
            for kind in ("execution-dispatch", "recover-pre-dispatch")
        ]
        for process in processes:
            process.start()
        go.set()
        results = [outcomes.get(timeout=15) for _ in processes]
        for process in processes:
            process.join(15)
            self.assertEqual(0, process.exitcode)
        self.assertEqual(1, sum(result[1] == "accepted" for result in results), results)
        current = backend.load_tasks()[0][1]
        if "execution_reservation" in current:
            self.assertEqual("dispatch-authorized", current["execution_reservation"]["phase"])
            self.assertNotIn("execution_abandonments", current)
        else:
            self.assertEqual("a" * 32, current["execution_abandonments"][0]["execution_id"])

    def test_pre_dispatch_rejects_stale_owner_revision_identity_and_legacy(self) -> None:
        backend, start = self.predispatch_fixture()
        CORE.mutate(start, "execution-start")
        values = {
            "task": "AR-0001",
            "owner": "worker-a",
            "expected_revision": 2,
            "execution_id": "a" * 32,
        }
        for changes, message in (
            ({"owner": "other"}, "owned by"),
            ({"expected_revision": 1}, "stale revision"),
            ({"execution_id": "b" * 32}, "identity does not match"),
        ):
            with self.subTest(changes=changes), self.assertRaisesRegex(RuntimeError, message):
                CORE.mutate(argparse.Namespace(**(values | changes)), "recover-pre-dispatch")
        with CORE.task_execution_locked("AR-0001", exclusive=True):
            CORE.mutate(argparse.Namespace(**values), "execution-dispatch")
        values["expected_revision"] = 3
        with self.assertRaisesRegex(RuntimeError, "requires proof"):
            CORE.mutate(argparse.Namespace(**values), "recover-pre-dispatch")
        self.assertEqual(
            "dispatch-authorized", backend.load_tasks()[0][1]["execution_reservation"]["phase"]
        )

    def test_pre_dispatch_rejects_legacy_expired_claim_and_matching_result(self) -> None:
        backend, start = self.predispatch_fixture()
        CORE.mutate(start, "execution-start")
        original = backend.load_tasks()[0][1]
        args = argparse.Namespace(
            task="AR-0001", owner="worker-a", expected_revision=2, execution_id="a" * 32
        )
        for variant in ("legacy", "expired", "result", "conflicting-result"):
            meta = json.loads(json.dumps(original))
            if variant == "legacy":
                del meta["execution_reservation"]["phase"]
            elif variant == "expired":
                meta["claim_expires"] = "2000-01-01T00:00:00+00:00"
            else:
                reservation = meta["execution_reservation"]
                meta["execution_result"] = {
                    "execution_id": reservation["execution_id"],
                    "owner": reservation["owner"],
                    "envelope_digest": reservation["envelope_digest"],
                    "argv_digest": reservation["argv_digest"],
                    "classification": "EXIT",
                    "returncode": 0,
                    "recorded_at": "2026-01-01T00:00:00+00:00",
                }
                if variant == "conflicting-result":
                    meta["execution_result"]["argv_digest"] = "f" * 64
            with self.subTest(variant=variant), self.assertRaises(RuntimeError):
                CORE.apply_recover_pre_dispatch(args, meta)
            self.assertIn("execution_reservation", meta)
            if variant in {"result", "conflicting-result"}:
                with self.subTest(dispatch=variant), self.assertRaises(RuntimeError):
                    CORE.apply_execution_dispatch(args, meta)

    def test_crash_after_prepared_commit_allows_exact_recovery_after_restart(self) -> None:
        backend, start = self.predispatch_fixture()
        context = multiprocessing.get_context("fork")
        process = context.Process(
            target=predispatch_crash_after_commit, args=(start, "execution-start")
        )
        process.start()
        process.join(15)
        self.assertEqual(-signal.SIGKILL, process.exitcode)
        reopened = SQLiteBackend(self.database, BINDING, self.tasks)
        self.assertEqual("prepared", reopened.load_tasks()[0][1]["execution_reservation"]["phase"])
        CORE.mutate(
            argparse.Namespace(
                task="AR-0001", owner="worker-a", expected_revision=2, execution_id="a" * 32
            ),
            "recover-pre-dispatch",
        )
        self.assertNotIn("execution_reservation", backend.load_tasks()[0][1])

    def test_crash_after_dispatch_authorization_stays_ambiguous(self) -> None:
        backend, start = self.predispatch_fixture()
        CORE.mutate(start, "execution-start")
        args = argparse.Namespace(
            task="AR-0001", owner="worker-a", expected_revision=2, execution_id="a" * 32
        )
        context = multiprocessing.get_context("fork")
        process = context.Process(
            target=predispatch_crash_after_commit, args=(args, "execution-dispatch")
        )
        process.start()
        process.join(15)
        self.assertEqual(-signal.SIGKILL, process.exitcode)
        self.assertEqual(
            "dispatch-authorized", backend.load_tasks()[0][1]["execution_reservation"]["phase"]
        )
        args.expected_revision = 3
        with self.assertRaisesRegex(RuntimeError, "requires proof"):
            CORE.mutate(args, "recover-pre-dispatch")

    def test_high_frequency_same_and_different_task_writers_have_no_lost_updates(self) -> None:
        backend = self.create([task("AR-0001"), task("AR-0002")])
        context = multiprocessing.get_context("fork")
        start, outcomes = context.Event(), context.Queue()
        task_ids = ("AR-0001", "AR-0001", "AR-0002", "AR-0002")
        processes = [
            context.Process(
                target=revision_stress_worker,
                args=(str(self.database), str(self.tasks), start, task_id, 20, outcomes),
            )
            for task_id in task_ids
        ]
        for process in processes:
            process.start()
        start.set()
        results = [outcomes.get(timeout=30) for _ in processes]
        for process in processes:
            process.join(30)
            self.assertEqual(0, process.exitcode)
        self.assertTrue(all(result[0] == "done" for result in results), results)
        tasks = backend.load_tasks()
        self.assertEqual([41, 41], [item[1]["task_revision"] for item in tasks])
        connection = sqlite3.connect(self.database)
        self.assertEqual(82, connection.execute("SELECT count(*) FROM events").fetchone()[0])
        connection.close()

    def test_database_constraints_reject_duplicate_active_owner(self) -> None:
        backend = self.create([task("AR-0001"), task("AR-0002")])

        def claim(meta: dict[str, Any], _tasks: list[Any]) -> tuple[str, str]:
            meta.update(
                status="in_progress", owner="one", claim_expires="2099-01-01T00:00:00+00:00"
            )
            return "claim", "body"

        backend.mutate("AR-0001", 1, "claim", "2026-09-08T00:01:00+00:00", claim)
        with self.assertRaisesRegex(RuntimeError, "UNIQUE constraint"):
            backend.mutate("AR-0002", 1, "claim", "2026-09-08T00:02:00+00:00", claim)
        self.assertEqual(1, backend.load_tasks()[1][1]["task_revision"])

    def test_command_result_is_an_independent_durable_transaction(self) -> None:
        backend = self.create()
        self.assertFalse(backend.has_command_result("AR-0001", "worker", "a" * 64))
        backend.append_command_result(
            "AR-0001", "worker", "a" * 64, 7, "EXIT", "2026-09-08T00:01:00+00:00"
        )
        self.assertTrue(backend.has_command_result("AR-0001", "worker", "a" * 64))
        self.assertFalse(backend.has_command_result("AR-0002", "worker", "a" * 64))
        self.assertFalse(backend.has_command_result("AR-0001", "other-worker", "a" * 64))
        self.assertFalse(backend.has_command_result("AR-0001", "worker", "b" * 64))
        connection = sqlite3.connect(self.database)
        self.assertEqual(
            (7, "EXIT"),
            connection.execute("SELECT returncode, classification FROM command_results").fetchone(),
        )
        connection.close()

    def test_identity_bound_completion_uses_current_transaction_revision(self) -> None:
        from tools import retry_circuit

        identity = retry_circuit.normalized_identity("a" * 64, None, [])
        active = task(
            "AR-0001",
            status="in_progress",
            owner="worker",
            claim_expires="2099-01-01T00:00:00+00:00",
        )
        for reservation in ("1" * 32, "2" * 32):
            retry_circuit.reserve(
                active[1],
                identity,
                3,
                reservation,
                "2026-09-08T00:00:00+00:00",
                "2098-01-01T00:00:00+00:00",
            )
            active[1]["task_revision"] += 1
        backend = self.create([active])
        for reservation, code in (("1" * 32, 0), ("2" * 32, 1)):
            args = argparse.Namespace(
                retry_circuit_reservation=reservation,
                retry_circuit_identity=identity,
                owner="worker",
                autonomy_returncode=code,
                retry_circuit_classification="EXIT",
                retry_circuit_failure="EXIT" if code else None,
            )

            def finish(
                meta: dict[str, Any], _tasks: list[Any], result: argparse.Namespace = args
            ) -> tuple[str, str]:
                return retry_circuit.completion(
                    result, meta, "2026-09-08T00:01:00+00:00"
                ), "# Test\n"

            backend.mutate(
                "AR-0001", None, "retry-circuit-complete", "2026-09-08T00:01:00+00:00", finish
            )
        result = backend.load_tasks()[0][1]
        self.assertEqual(5, result["task_revision"])
        self.assertEqual(2, len(result["retry_circuit"]["completions"]))
        self.assertEqual([], result["retry_circuit"]["reservations"])

        class AlreadyRecordedError(Exception):
            pass

        def replay(meta: dict[str, Any], _tasks: list[Any]) -> tuple[str, str]:
            if (
                retry_circuit.completion(args, meta, "2026-09-08T00:01:00+00:00")
                == "already recorded"
            ):
                raise AlreadyRecordedError
            raise AssertionError("completion replay was not recognized")

        with self.assertRaises(AlreadyRecordedError):
            backend.mutate(
                "AR-0001", None, "retry-circuit-complete", "2026-09-08T00:01:00+00:00", replay
            )
        self.assertEqual(5, backend.load_tasks()[0][1]["task_revision"])
        with self.assertRaisesRegex(RuntimeError, "identity-bound completion"):
            backend.mutate("AR-0001", None, "update", "2026-09-08T00:01:00+00:00", finish)

    def test_sqlite_overlapping_runs_record_both_results_once(self) -> None:
        import concurrent.futures
        import threading

        self.configure_core(backend="sqlite")
        backend = self.create(
            [
                task(
                    "AR-0001",
                    status="in_progress",
                    owner="worker",
                    claim_expires="2099-01-01T00:00:00+00:00",
                )
            ]
        )
        barrier = threading.Barrier(2)

        def child(command: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
            barrier.wait(timeout=10)
            return subprocess.CompletedProcess(command, 0 if command == ["one"] else 1)

        def execute(command: str) -> int:
            return int(
                CORE.cmd_run(argparse.Namespace(task="AR-0001", owner="worker", command=[command]))
            )

        with (
            patch.object(CORE.subprocess, "run", side_effect=child),
            patch.object(CORE.al, "policy", return_value=None),
            patch.object(CORE, "export_sqlite_projections"),
            patch.object(CORE, "reconcile", return_value=True),
            concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool,
        ):
            results = list(pool.map(execute, ("one", "two")))
        self.assertEqual([0, 1], results)
        meta = backend.load_tasks()[0][1]
        self.assertEqual(2, len(meta["retry_circuit"]["completions"]))
        self.assertEqual([], meta["retry_circuit"]["reservations"])
        with sqlite3.connect(self.database) as connection:
            values = connection.execute(
                "SELECT returncode FROM command_results ORDER BY returncode"
            ).fetchall()
            ids = {
                row[0]
                for row in connection.execute(
                    "SELECT reservation_id FROM command_result_reservations"
                )
            }
        self.assertEqual([(0,), (1,)], values)
        self.assertEqual({item["id"] for item in meta["retry_circuit"]["completions"]}, ids)

    def test_command_result_reservation_is_transactional_and_unique(self) -> None:
        from tools import upgrade_authority

        backend = self.create()
        result = ("AR-0001", "worker", "a" * 64, 0, "EXIT", "2026-09-08T00:01:00+00:00")
        backend.append_command_result(*result, reservation_id="a" * 32)
        with self.assertRaises(RuntimeError):
            backend.append_command_result(*result, reservation_id="a" * 32)
        with self.assertRaises(ValueError):
            backend.append_command_result(*result, reservation_id="invalid")
        with sqlite3.connect(self.database) as connection:
            self.assertEqual(
                1, connection.execute("SELECT count(*) FROM command_results").fetchone()[0]
            )
            snapshot = upgrade_authority._authority_rows(connection)
        self.assertEqual([[1, "a" * 32]], snapshot["command_result_reservations"])

    def test_import_command_result_reservations_preserves_sequence(self) -> None:
        records = [
            {
                "task": "AR-0001",
                "owner": "worker",
                "argv_sha256": "a" * 64,
                "returncode": index,
                "classification": "EXIT",
                "at": "2026-09-08",
                "reservation_id": digit * 32,
            }
            for index, digit in enumerate(("a", "b"))
        ]
        create_database(
            self.database,
            BINDING,
            [task("AR-0001")],
            imported_at="2026-09-08",
            source_backend="git",
            source_checkpoint="checkpoint",
            command_results=records,
        )
        with sqlite3.connect(self.database) as connection:
            rows = connection.execute(
                "SELECT r.returncode, s.reservation_id FROM command_results r "
                "JOIN command_result_reservations s ON s.result_sequence=r.sequence "
                "ORDER BY r.sequence"
            ).fetchall()
        self.assertEqual([(0, "a" * 32), (1, "b" * 32)], rows)

    def test_sqlite_completion_failure_retains_the_exact_reservation(self) -> None:
        from tools import retry_circuit

        identity = retry_circuit.normalized_identity("a" * 64, None, [])
        active = task(
            "AR-0001",
            status="in_progress",
            owner="worker",
            claim_expires="2099-01-01T00:00:00+00:00",
        )
        retry_circuit.reserve(
            active[1],
            identity,
            3,
            "1" * 32,
            "2026-09-08T00:00:00+00:00",
            "2098-01-01T00:00:00+00:00",
        )
        active[1]["task_revision"] += 1
        backend = self.create([active])
        args = argparse.Namespace(
            retry_circuit_reservation="1" * 32,
            retry_circuit_identity=identity,
            owner="worker",
            autonomy_returncode=0,
            retry_circuit_classification="EXIT",
            retry_circuit_failure=None,
        )

        def finish(meta: dict[str, Any], _tasks: list[Any]) -> tuple[str, str]:
            retry_circuit.completion(args, meta, "2026-09-08T00:01:00+00:00")
            raise RuntimeError("simulated precommit crash")

        with self.assertRaisesRegex(RuntimeError, "simulated precommit crash"):
            backend.mutate(
                "AR-0001", None, "retry-circuit-complete", "2026-09-08T00:01:00+00:00", finish
            )
        unchanged = backend.load_tasks()[0][1]
        self.assertEqual("1" * 32, unchanged["retry_circuit"]["reservations"][0]["id"])
        self.assertNotIn("completions", unchanged["retry_circuit"])

    def test_additive_issue_series_schema_stays_inside_legacy_transaction(self) -> None:
        backend = self.create()
        connection = sqlite3.connect(self.database, isolation_level=None)
        try:
            connection.execute("DROP TABLE issue_series_members")
            connection.execute("DROP TABLE issue_series")
            connection.execute("BEGIN IMMEDIATE")
            backend._ensure_issue_series_schema(connection)
            connection.rollback()
        finally:
            connection.close()
        check = sqlite3.connect(self.database)
        try:
            self.assertIsNone(
                check.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name='issue_series'"
                ).fetchone()
            )
            self.assertIsNone(
                check.execute(
                    """SELECT name FROM sqlite_master
                       WHERE type='table' AND name='issue_series_members'"""
                ).fetchone()
            )
        finally:
            check.close()

    def test_busy_timeout_corruption_network_fs_and_read_only_fail_closed(self) -> None:
        backend = self.create()
        connection = sqlite3.connect(self.database, isolation_level=None)
        connection.execute("BEGIN IMMEDIATE")
        with (
            patch("sqlite_storage.BUSY_TIMEOUT_MS", 25),
            self.assertRaises(StorageContentionError),
            backend.transaction(),
        ):
            pass
        connection.rollback()
        connection.close()
        with self.assertRaisesRegex(RuntimeError, "UNSUPPORTED_FILESYSTEM"):
            require_local_filesystem(self.database, "1 1 0:1 / / rw - nfs server rw\n")
        corrupt = self.root / "corrupt.sqlite3"
        corrupt.write_bytes(b"not a database")
        with self.assertRaisesRegex(RuntimeError, "SQLITE_(?:CORRUPT|ERROR)"):
            SQLiteBackend(corrupt, BINDING, self.tasks).load_tasks()

    def test_failed_atomic_install_does_not_select_partial_database(self) -> None:
        with (
            patch.object(Path, "replace", side_effect=OSError(28, "disk full")),
            self.assertRaisesRegex(OSError, "disk full"),
        ):
            self.create()
        self.assertFalse(self.database.exists())

    def test_legacy_backend_selection_and_cli_default(self) -> None:
        old = (CORE.ROOT, CORE.BACKEND_CONFIG)
        CORE.ROOT = self.root
        CORE.BACKEND_CONFIG = self.root / "coordinator.backend.json"
        try:
            self.assertEqual("git", CORE.backend_selection()["backend"])
            CORE.BACKEND_CONFIG.write_text(
                json.dumps(
                    {"schema_version": 1, "project_id": BINDING["project_id"], "backend": "sqlite"}
                )
            )
            self.assertEqual("sqlite", CORE.backend_selection()["backend"])
            with (
                patch.object(
                    sys,
                    "argv",
                    [
                        "handoffctl",
                        "init",
                        "--state-repository",
                        "o/s",
                        "--product-repository",
                        "o/p",
                        "--project-name",
                        "p",
                        "--project-title",
                        "P",
                    ],
                ),
                patch.object(CORE, "cmd_init") as initialize,
            ):
                CORE.main()
            self.assertEqual("sqlite", initialize.call_args.args[0].backend)
        finally:
            CORE.ROOT, CORE.BACKEND_CONFIG = old

    def test_explicit_migration_round_trip_preserves_records_and_projections(self) -> None:
        self.configure_core()
        concise = task("AR-0001")
        concise[1]["short_title"] = "Migration title test"
        self.write_git_tasks([concise, task("AR-0002")])
        CORE.RUNTIME.mkdir(exist_ok=True)
        (CORE.RUNTIME / "command-results.jsonl").write_text(
            json.dumps(
                {
                    "at": "2026-09-08T00:00:00+00:00",
                    "task": "AR-0001",
                    "owner": "worker",
                    "argv_sha256": "a" * 64,
                    "returncode": 0,
                    "classification": "EXIT",
                }
            )
            + "\n"
        )
        completed = subprocess.CompletedProcess([], 0, "b" * 40 + "\n", "")
        with (
            patch.object(CORE, "sync_replica_before_write"),
            patch.object(CORE, "run", return_value=completed),
            patch("builtins.print"),
        ):
            CORE.cmd_migrate(argparse.Namespace(to="sqlite"))
        self.assertEqual("sqlite", CORE.backend_selection()["backend"])
        self.assertEqual(["AR-0001", "AR-0002"], [item[1]["id"] for item in CORE.all_tasks()])
        self.assertEqual("Migration title test", CORE.all_tasks()[0][1]["short_title"])
        connection = sqlite3.connect(self.database)
        self.assertEqual(
            1, connection.execute("SELECT count(*) FROM command_results").fetchone()[0]
        )
        connection.close()
        self.assertEqual(
            CORE.render_current(CORE.all_tasks()), (self.root / "CURRENT.md").read_text()
        )
        with patch("builtins.print"):
            CORE.cmd_migrate(argparse.Namespace(to="git"))
        self.assertEqual("git", CORE.backend_selection()["backend"])
        self.assertEqual(2, len(CORE.git_tasks()))
        self.assertEqual("Migration title test", CORE.git_tasks()[0][1]["short_title"])
        with self.assertRaisesRegex(RuntimeError, "already uses"):
            CORE.cmd_migrate(argparse.Namespace(to="git"))

    def test_command_journal_waits_for_git_to_sqlite_selector_switch(self) -> None:
        import threading

        self.configure_core()
        self.write_git_tasks([task("AR-0001")])
        reached_snapshot = threading.Event()
        release_snapshot = threading.Event()
        journal_started = threading.Event()
        outcomes: list[BaseException] = []
        original = CORE.legacy_command_results

        def snapshot() -> list[dict[str, Any]]:
            records = cast(list[dict[str, Any]], original())
            reached_snapshot.set()
            if not release_snapshot.wait(15):
                raise RuntimeError("test timed out waiting for migration release")
            return records

        def migrate() -> None:
            try:
                CORE.cmd_migrate(argparse.Namespace(to="sqlite"))
            except BaseException as error:
                outcomes.append(error)

        def journal() -> None:
            journal_started.set()
            try:
                CORE.append_command_result("AR-0001", "worker", "a" * 64, 0, False, "b" * 32)
            except BaseException as error:
                outcomes.append(error)

        def fixture_sqlite_backend(guard: Any) -> SQLiteBackend:
            guard.assert_owned()
            return SQLiteBackend(self.database, BINDING, self.tasks)

        completed = subprocess.CompletedProcess([], 0, "b" * 40 + "\n", "")
        with (
            patch.object(CORE, "sync_replica_before_write"),
            patch.object(CORE, "run", return_value=completed),
            patch.object(CORE, "legacy_command_results", side_effect=snapshot),
            patch.object(CORE, "mutating_sqlite_backend", side_effect=fixture_sqlite_backend),
            patch("builtins.print"),
        ):
            migration = threading.Thread(target=migrate)
            writer = threading.Thread(target=journal)
            migration.start()
            try:
                self.assertTrue(reached_snapshot.wait(15))
                writer.start()
                self.assertTrue(journal_started.wait(15))
                writer.join(timeout=0.2)
                self.assertTrue(writer.is_alive(), "journal must wait for migration")
            finally:
                release_snapshot.set()
                migration.join(timeout=20)
                if writer.ident is not None:
                    writer.join(timeout=20)
        self.assertFalse(migration.is_alive())
        self.assertFalse(writer.is_alive())
        self.assertEqual([], outcomes)
        self.assertEqual("sqlite", CORE.backend_selection()["backend"])
        with sqlite3.connect(self.database) as connection:
            self.assertEqual(
                [("b" * 32,)],
                connection.execute(
                    "SELECT reservation_id FROM command_result_reservations"
                ).fetchall(),
            )
        self.assertEqual([], CORE.legacy_command_results())

    def test_journal_process_waits_for_git_to_sqlite_migration(self) -> None:
        self.configure_core()
        self.write_git_tasks([task("AR-0001")])
        context = multiprocessing.get_context("fork")
        started = context.Event()
        completed = context.Event()
        errors = context.Queue()
        original = CORE.legacy_command_results
        worker = context.Process(
            target=_migration_journal_process, args=(started, completed, errors)
        )

        def snapshot() -> list[dict[str, Any]]:
            records = cast(list[dict[str, Any]], original())
            worker.start()
            self.assertTrue(started.wait(10))
            self.assertFalse(completed.wait(0.3))
            return records

        def fixture_sqlite_backend(guard: Any) -> SQLiteBackend:
            guard.assert_owned()
            return SQLiteBackend(self.database, BINDING, self.tasks)

        completed_git = subprocess.CompletedProcess([], 0, "b" * 40 + "\n", "")
        with (
            patch.object(CORE, "sync_replica_before_write"),
            patch.object(CORE, "run", return_value=completed_git),
            patch.object(CORE, "legacy_command_results", side_effect=snapshot),
            patch.object(CORE, "mutating_sqlite_backend", side_effect=fixture_sqlite_backend),
            patch("builtins.print"),
        ):
            CORE.cmd_migrate(argparse.Namespace(to="sqlite"))
            self.assertTrue(completed.wait(20))
            worker.join(20)
        self.assertEqual(0, worker.exitcode)
        self.assertTrue(errors.empty())
        with sqlite3.connect(self.database) as connection:
            self.assertEqual(
                [("b" * 32,)],
                connection.execute(
                    "SELECT reservation_id FROM command_result_reservations"
                ).fetchall(),
            )

    def test_journal_process_waits_for_sqlite_to_git_migration(self) -> None:
        self.configure_core()
        self.write_git_tasks([task("AR-0001")])
        completed_git = subprocess.CompletedProcess([], 0, "b" * 40 + "\n", "")
        with (
            patch.object(CORE, "sync_replica_before_write"),
            patch.object(CORE, "run", return_value=completed_git),
            patch("builtins.print"),
        ):
            CORE.cmd_migrate(argparse.Namespace(to="sqlite"))
        context = multiprocessing.get_context("fork")
        started = context.Event()
        completed = context.Event()
        errors = context.Queue()
        worker = context.Process(
            target=_migration_journal_process, args=(started, completed, errors)
        )
        original_atomic = CORE.atomic

        def switch(path: Path, text: str) -> None:
            if path == CORE.BACKEND_CONFIG:
                worker.start()
                self.assertTrue(started.wait(10))
                self.assertFalse(completed.wait(0.3))
            original_atomic(path, text)

        sqlite_backend = SQLiteBackend(self.database, BINDING, self.tasks)
        sqlite_backend.mutation_scope = lambda: CORE.locked()
        with (
            patch.object(CORE, "atomic", side_effect=switch),
            patch.object(CORE, "mutating_sqlite_backend", return_value=sqlite_backend),
            patch("builtins.print"),
        ):
            CORE.cmd_migrate(argparse.Namespace(to="git"))
            self.assertTrue(completed.wait(20))
            worker.join(20)
        self.assertEqual(0, worker.exitcode)
        self.assertTrue(errors.empty())
        self.assertEqual("b" * 32, CORE.legacy_command_results()[0]["reservation_id"])

    def test_command_journal_follows_sqlite_to_git_selector_switch(self) -> None:
        import threading

        self.configure_core()
        self.write_git_tasks([task("AR-0001")])
        completed = subprocess.CompletedProcess([], 0, "b" * 40 + "\n", "")
        with (
            patch.object(CORE, "sync_replica_before_write"),
            patch.object(CORE, "run", return_value=completed),
            patch("builtins.print"),
        ):
            CORE.cmd_migrate(argparse.Namespace(to="sqlite"))
        reached_switch = threading.Event()
        release_switch = threading.Event()
        journal_started = threading.Event()
        outcomes: list[BaseException] = []
        original_atomic = CORE.atomic

        def delayed_atomic(path: Path, text: str) -> None:
            if path == CORE.BACKEND_CONFIG:
                reached_switch.set()
                if not release_switch.wait(15):
                    raise RuntimeError("test timed out waiting for selector release")
            original_atomic(path, text)

        def migrate() -> None:
            try:
                CORE.cmd_migrate(argparse.Namespace(to="git"))
            except BaseException as error:
                outcomes.append(error)

        def journal() -> None:
            journal_started.set()
            try:
                CORE.append_command_result("AR-0001", "worker", "a" * 64, 0, False, "b" * 32)
            except BaseException as error:
                outcomes.append(error)

        sqlite_backend = SQLiteBackend(self.database, BINDING, self.tasks)
        sqlite_backend.mutation_scope = lambda: CORE.locked()
        with (
            patch.object(CORE, "atomic", side_effect=delayed_atomic),
            patch.object(CORE, "mutating_sqlite_backend", return_value=sqlite_backend),
            patch("builtins.print"),
        ):
            migration = threading.Thread(target=migrate)
            writer = threading.Thread(target=journal)
            migration.start()
            try:
                self.assertTrue(reached_switch.wait(15))
                writer.start()
                self.assertTrue(journal_started.wait(15))
                writer.join(timeout=0.2)
                self.assertTrue(writer.is_alive(), "journal must wait for migration")
            finally:
                release_switch.set()
                migration.join(timeout=20)
                if writer.ident is not None:
                    writer.join(timeout=20)
        self.assertFalse(migration.is_alive())
        self.assertFalse(writer.is_alive())
        self.assertEqual([], outcomes)
        self.assertEqual("git", CORE.backend_selection()["backend"])
        self.assertEqual("b" * 32, CORE.legacy_command_results()[0]["reservation_id"])

    def test_additive_policy_migrates_and_policy_removal_or_race_is_atomic(self) -> None:
        self.configure_core()
        payload = self.enable_additive_policy()
        path, meta, body = task("AR-0001")
        spec = json.loads(
            (
                Path(__file__).resolve().parents[1] / "examples/task-specs/downstream-additive.json"
            ).read_text(encoding="utf-8")
        )
        spec["spec_ref"] = "spec.json"
        (self.root / "spec.json").write_text(json.dumps(spec) + "\n", encoding="utf-8")
        meta.update(spec_ref="spec.json", spec_revision=1)
        self.write_git_tasks([(path, meta, body)])
        completed = subprocess.CompletedProcess([], 0, "b" * 40 + "\n", "")
        with (
            patch.object(CORE, "sync_replica_before_write"),
            patch.object(CORE, "run", return_value=completed),
            patch("builtins.print"),
        ):
            CORE.cmd_migrate(argparse.Namespace(to="sqlite"))
        self.assertEqual("sqlite", CORE.backend_selection()["backend"])
        self.assertEqual([], CORE.validate())

        (self.root / "task-spec-policy.json").unlink()
        with self.assertRaisesRegex(RuntimeError, "tracked and unchanged"):
            CORE.cmd_migrate(argparse.Namespace(to="git"))
        self.assertEqual("sqlite", CORE.backend_selection()["backend"])
        (self.root / "task-spec-policy.json").write_bytes(payload)
        with patch("builtins.print"):
            CORE.cmd_migrate(argparse.Namespace(to="git"))
        self.assertEqual("git", CORE.backend_selection()["backend"])

        with (
            patch.object(CORE, "sync_replica_before_write"),
            patch.object(CORE, "run", return_value=completed),
            patch.object(
                CORE,
                "require_policy_unchanged",
                side_effect=[None, RuntimeError("task-spec policy changed during operation")],
            ),
            self.assertRaisesRegex(RuntimeError, "policy changed during operation"),
        ):
            CORE.cmd_migrate(argparse.Namespace(to="sqlite"))
        self.assertEqual("git", CORE.backend_selection()["backend"])
        self.assertFalse(CORE.DATABASE.exists())

    def test_git_to_sqlite_a_b_a_policy_swap_has_no_backend_effect(self) -> None:
        self.configure_core()
        original_payload = self.enable_additive_policy()
        self.write_git_tasks()
        policy_path = self.root / "task-spec-policy.json"
        original_check = CORE.require_policy_unchanged
        checks = 0

        def a_b_a_check(root: Path, expected: Any) -> None:
            nonlocal checks
            checks += 1
            if checks > 1:
                original_check(root, expected)
                return
            saved = self.root / "task-spec-policy.saved"
            policy_path.replace(saved)
            policy_path.write_bytes(original_payload.replace(b'"hosted"', b'"remote"', 1))
            try:
                original_check(root, expected)
            finally:
                policy_path.unlink()
                saved.replace(policy_path)

        with (
            patch.object(CORE, "sync_replica_before_write"),
            patch.object(CORE, "require_policy_unchanged", side_effect=a_b_a_check),
            self.assertRaisesRegex(RuntimeError, "changed during operation"),
        ):
            CORE.cmd_migrate(argparse.Namespace(to="sqlite"))
        self.assertEqual("git", CORE.backend_selection()["backend"])
        self.assertFalse(CORE.DATABASE.exists())
        self.assertEqual(original_payload, policy_path.read_bytes())

    def test_policy_migration_preflight_and_equivalence_failures_are_atomic(self) -> None:
        self.configure_core()
        self.enable_additive_policy()
        self.write_git_tasks()
        completed = subprocess.CompletedProcess([], 0, "b" * 40 + "\n", "")
        with (
            patch.object(CORE, "sync_replica_before_write"),
            patch.object(CORE, "validate", return_value=["injected invalid policy state"]),
            self.assertRaisesRegex(RuntimeError, "migration preflight failed"),
        ):
            CORE.cmd_migrate(argparse.Namespace(to="sqlite"))
        self.assertEqual("git", CORE.backend_selection()["backend"])
        self.assertFalse(CORE.DATABASE.exists())

        with (
            patch.object(CORE, "sync_replica_before_write"),
            patch.object(CORE, "run", return_value=completed),
            patch.object(CORE.SQLiteBackend, "load_tasks", return_value=[]),
            self.assertRaisesRegex(RuntimeError, "migration equivalence check failed"),
        ):
            CORE.cmd_migrate(argparse.Namespace(to="sqlite"))
        self.assertEqual("git", CORE.backend_selection()["backend"])
        self.assertFalse(CORE.DATABASE.exists())

        with (
            patch.object(CORE, "sync_replica_before_write"),
            patch.object(CORE, "run", return_value=completed),
            patch.object(CORE.SQLiteBackend, "load_session_records", return_value=[{}]),
            self.assertRaisesRegex(RuntimeError, "record migration equivalence check failed"),
        ):
            CORE.cmd_migrate(argparse.Namespace(to="sqlite"))
        self.assertEqual("git", CORE.backend_selection()["backend"])
        self.assertFalse(CORE.DATABASE.exists())

        with (
            patch.object(CORE, "sync_replica_before_write"),
            patch.object(CORE, "run", return_value=completed),
            patch("builtins.print"),
        ):
            CORE.cmd_migrate(argparse.Namespace(to="sqlite"))
        with (
            patch.object(CORE, "write_sqlite_projections"),
            patch.object(CORE, "validate", return_value=["injected rollback validation"]),
            self.assertRaisesRegex(RuntimeError, "rollback export failed"),
        ):
            CORE.cmd_migrate(argparse.Namespace(to="git"))
        self.assertEqual("sqlite", CORE.backend_selection()["backend"])

    def test_policy_sqlite_mutation_validation_and_unknown_task_are_atomic(self) -> None:
        self.configure_core(backend="sqlite")
        self.enable_additive_policy()
        active = task("AR-0001", status="in_progress")
        active[1].update(owner="worker-a", claim_expires="2099-01-01T00:00:00+00:00")
        self.create([active])
        with self.assertRaisesRegex(RuntimeError, "unknown task"):
            CORE.mutate_sqlite(argparse.Namespace(task="AR-9999", expected_revision=1), "update")
        before = SQLiteBackend(self.database, BINDING, self.tasks).load_tasks()[0][1]
        args = argparse.Namespace(
            task="AR-0001",
            owner="worker-a",
            expected_revision=1,
            status=None,
            priority=None,
            summary=None,
            next_action="changed",
            note="validation fault",
        )
        with (
            patch.object(CORE, "basic_task_errors", return_value=["injected spec error"]),
            self.assertRaisesRegex(RuntimeError, "transition validation failed"),
        ):
            CORE.mutate_sqlite(args, "update")
        self.assertEqual(
            before, SQLiteBackend(self.database, BINDING, self.tasks).load_tasks()[0][1]
        )

    def test_migration_preserves_hierarchy_session_and_checkpoint_records(self) -> None:
        self.configure_core()
        parent = task("AR-0001")
        child = task("AR-0002")
        parent[1]["children"] = ["AR-0002"]
        child[1]["parent_task_ref"] = "AR-0001"
        self.write_git_tasks([parent, child])
        CORE.append_session_record(
            self.root,
            CORE.build_session_record(parent[1], "update", "2026-09-08T00:02:00+00:00"),
        )
        CORE.append_checkpoint(
            self.root,
            CORE.build_checkpoint(parent[1], parent[2], "a" * 40, "2026-09-08T00:03:00+00:00"),
        )
        with (
            patch.object(CORE, "sync_replica_before_write"),
            patch.object(
                CORE,
                "run",
                return_value=subprocess.CompletedProcess([], 0, "b" * 40 + "\n", ""),
            ),
            patch("builtins.print"),
        ):
            CORE.cmd_migrate(argparse.Namespace(to="sqlite"))
        backend = SQLiteBackend(self.database, BINDING, self.tasks)
        self.assertEqual(["AR-0002"], backend.load_tasks()[0][1]["children"])
        self.assertEqual(1, len(backend.load_session_records()))
        self.assertEqual(1, len(backend.load_checkpoint_records()))
        with patch("builtins.print"):
            CORE.cmd_migrate(argparse.Namespace(to="git"))
        self.assertEqual(1, len(CORE.storage_backend().load_session_records()))
        self.assertEqual(1, len(CORE.storage_backend().load_checkpoint_records()))

    def test_external_blocked_provenance_survives_migration_round_trip(self) -> None:
        self.configure_core()
        external = task("AR-0001", status="in_progress")
        external[1].update(
            owner="worker-a",
            claim_expires="2099-01-01T00:00:00+00:00",
            next_action="Wait for external dependency.",
        )
        self.write_git_tasks([external])
        with (
            patch.object(CORE, "sync_replica_before_write"),
            patch.object(CORE, "commit", return_value=True),
        ):
            CORE.mutate(
                argparse.Namespace(
                    task="AR-0001", owner="worker-a", status="blocked", note="external wait"
                ),
                "release",
            )
        completed = subprocess.CompletedProcess([], 0, "b" * 40 + "\n", "")
        with (
            patch.object(CORE, "sync_replica_before_write"),
            patch.object(CORE, "run", return_value=completed),
            patch("builtins.print"),
        ):
            CORE.cmd_migrate(argparse.Namespace(to="sqlite"))
        CORE.mutate(
            argparse.Namespace(task="AR-0001", expected_revision=2, note="external clear"),
            "unblock",
        )
        with patch("builtins.print"):
            CORE.cmd_migrate(argparse.Namespace(to="git"))
        restored = CORE.git_tasks()[0][1]
        self.assertEqual(("open", 3), (restored["status"], restored["task_revision"]))
        self.assertEqual("Wait for external dependency.", restored["next_action"])
        self.assertEqual([], CORE.storage_backend().load_session_records("AR-0001"))

    def test_sqlite_cli_lifecycle_uses_same_transition_contract(self) -> None:
        self.configure_core(backend="sqlite")
        task_path, task_meta, task_body = task("AR-0001")
        task_meta.update(
            {
                "spec_ref": "spec.json",
                "spec_revision": 1,
            }
        )
        self.create([(task_path, task_meta, task_body)])
        (self.root / "spec.json").write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "spec_ref": "spec.json",
                    "spec_revision": 1,
                    "acceptance_predicates": [
                        {"id": "predicate-a", "description": "pass"},
                        {"id": "predicate-b", "description": "pass"},
                    ],
                    "definition_of_done": ["pass both predicates"],
                    "inputs": [{"id": "input", "description": "input"}],
                    "outputs": [{"id": "output", "description": "output"}],
                    "allowed_tools": ["source.read"],
                    "forbidden_tools": [],
                    "required_evidence_classes": ["contract-test"],
                    "gates": [{"id": "gate", "description": "pass"}],
                }
            )
        )
        (self.root / "candidate.txt").write_text("candidate a", encoding="utf-8")
        (self.root / "evidence.txt").write_text("evidence a", encoding="utf-8")

        def digest(name: str) -> str:
            return "sha256:" + hashlib.sha256((self.root / name).read_bytes()).hexdigest()

        CORE.export_sqlite_projections()
        with patch.object(CORE, "push_replica"):
            CORE.mutate(
                argparse.Namespace(task="AR-0001", owner="worker", lease_minutes=10), "claim"
            )
            claimed = CORE.all_tasks()[0][1]
            CORE.mutate(
                argparse.Namespace(
                    task="AR-0001",
                    owner="worker",
                    expected_revision=claimed["task_revision"],
                    status=None,
                    priority="P0",
                    summary=None,
                    next_action=None,
                    note="updated",
                ),
                "update",
            )
            with self.assertRaisesRegex(RuntimeError, "spec_acceptance is incomplete"):
                CORE.mutate(
                    argparse.Namespace(task="AR-0001", owner="worker", status="done", note="done"),
                    "release",
                )
            accept = argparse.Namespace(
                task="AR-0001",
                owner="worker",
                expected_revision=3,
                evidence_class="contract-test",
                evidence_ref="evidence.txt",
                evidence_digest=digest("evidence.txt"),
                predicate="predicate-a",
                candidate_ref="candidate.txt",
                candidate_digest=digest("candidate.txt"),
                reopen=False,
                note="accepted",
            )
            with self.assertRaisesRegex(RuntimeError, "stale revision"):
                CORE.mutate(
                    argparse.Namespace(**{**vars(accept), "expected_revision": 2}), "accept"
                )
            CORE.mutate(accept, "accept")
            (self.root / "candidate.txt").write_text("candidate b", encoding="utf-8")
            (self.root / "evidence.txt").write_text("evidence b", encoding="utf-8")
            reopened = argparse.Namespace(
                **{
                    **vars(accept),
                    "expected_revision": 4,
                    "predicate": "predicate-b",
                    "candidate_digest": digest("candidate.txt"),
                    "evidence_digest": digest("evidence.txt"),
                    "reopen": True,
                }
            )
            CORE.mutate(reopened, "accept")
            current = CORE.all_tasks()[0][1]
            self.assertEqual([], evidence_ledger_errors(self.root, current))
            (self.root / "candidate.txt").write_text("tampered", encoding="utf-8")
            self.assertIn(
                "evidence ledger candidate artifact digest is invalid",
                evidence_ledger_errors(self.root, current),
            )
            (self.root / "candidate.txt").write_text("candidate b", encoding="utf-8")
            CORE.mutate(
                argparse.Namespace(
                    **{
                        **vars(reopened),
                        "expected_revision": 5,
                        "predicate": "predicate-a",
                        "reopen": False,
                    }
                ),
                "accept",
            )
            CORE.mutate(
                argparse.Namespace(task="AR-0001", owner="worker", status="done", note="done"),
                "release",
            )
        final = CORE.all_tasks()[0][1]
        self.assertEqual(
            ("done", 7, "P0"), (final["status"], final["task_revision"], final["priority"])
        )
        self.assertEqual(
            ["stale", "pass", "pass"],
            [step["status"] for step in final["evidence_ledger"]["steps"]],
        )
        self.assertIn("updated", (self.tasks / "AR-0001-test.md").read_text())

    def test_predicate_reopen_rejects_malformed_sqlite_ledger_before_persisting(self) -> None:
        self.configure_core(backend="sqlite")
        task_path, task_meta, task_body = task("AR-0001", status="in_progress")
        task_meta.update(
            owner="worker",
            claim_expires="2099-01-01T00:00:00+00:00",
            spec_ref="spec.json",
            spec_revision=1,
        )
        (self.root / "spec.json").write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "spec_ref": "spec.json",
                    "spec_revision": 1,
                    "acceptance_predicates": [
                        {"id": "predicate-a", "description": "pass"},
                        {"id": "predicate-b", "description": "pass"},
                    ],
                    "definition_of_done": ["pass both predicates"],
                    "inputs": [{"id": "input", "description": "input"}],
                    "outputs": [{"id": "output", "description": "output"}],
                    "allowed_tools": ["source.read"],
                    "forbidden_tools": [],
                    "required_evidence_classes": ["contract-test"],
                    "gates": [{"id": "gate", "description": "pass"}],
                }
            ),
            encoding="utf-8",
        )
        (self.root / "candidate.txt").write_text("candidate a", encoding="utf-8")
        (self.root / "evidence.txt").write_text("evidence a", encoding="utf-8")

        def digest(name: str) -> str:
            return "sha256:" + hashlib.sha256((self.root / name).read_bytes()).hexdigest()

        old_candidate_digest = digest("candidate.txt")
        old_evidence_digest = digest("evidence.txt")
        task_meta["evidence_ledger"] = {
            "candidate_ref": "candidate.txt",
            "candidate_digest": old_candidate_digest,
            "steps": [
                {
                    "predicate_id": "predicate-a",
                    "status": "pass",
                    "candidate_ref": "candidate.txt",
                    "candidate_digest": old_candidate_digest,
                    "evidence_class": "contract-test",
                    "evidence_ref": "evidence.txt",
                    "evidence_digest": old_evidence_digest,
                    "recorded_task_revision": 1,
                },
                "malformed historical row",
            ],
        }
        backend = self.create([(task_path, task_meta, task_body)])
        (self.root / "candidate.txt").write_text("candidate b", encoding="utf-8")
        (self.root / "evidence.txt").write_text("evidence b", encoding="utf-8")
        reopen = argparse.Namespace(
            task="AR-0001",
            owner="worker",
            expected_revision=1,
            evidence_class="contract-test",
            evidence_ref="evidence.txt",
            evidence_digest=digest("evidence.txt"),
            predicate="predicate-b",
            candidate_ref="candidate.txt",
            candidate_digest=digest("candidate.txt"),
            reopen=True,
            note="candidate b",
        )
        with self.assertRaisesRegex(RuntimeError, "evidence ledger step is incomplete or unknown"):
            CORE.mutate(reopen, "accept")
        persisted = backend.load_tasks()[0][1]
        self.assertEqual(1, persisted["task_revision"])
        self.assertEqual("malformed historical row", persisted["evidence_ledger"]["steps"][1])

    def test_sqlite_gate_persists_and_exports_human_session_metadata(self) -> None:
        self.configure_core(backend="sqlite")
        task_path, task_meta, task_body = task("AR-0001")
        backend = self.create([(task_path, task_meta, task_body)])
        CORE.export_sqlite_projections()
        gate = argparse.Namespace(
            task="AR-0001",
            expected_revision=1,
            stage="intake",
            action="open",
            disposition="unresolved",
            before=["plan/before=sha256:" + "a" * 64],
            after=["plan/after=sha256:" + "b" * 64],
            public_ref="oracle/session-1",
            session_id="AWTUI-SESSION-1",
            request_ref="AWG-SESSION-1",
            activation="user-decision",
            tui_contract_version="1.0",
        )
        with patch.object(CORE, "push_replica"):
            CORE.mutate(gate, "gate")
        stored = backend.load_tasks()[0][1]["oracle_gate"]["human_session"]
        self.assertEqual(
            ("AWTUI-SESSION-1", 1, "presenting"),
            (stored["session_id"], stored["task_revision"], stored["status"]),
        )
        exported = json.loads((self.tasks / "AR-0001-test.md").read_text().split("---", 2)[1])
        self.assertEqual(stored, exported["oracle_gate"]["human_session"])

    def test_sqlite_release_blocked_unblock_and_claim_is_session_free(self) -> None:
        self.configure_core(backend="sqlite")
        task_path, task_meta, task_body = task("AR-0001", status="in_progress")
        task_meta.update(
            owner="worker-a",
            claim_expires="2099-01-01T00:00:00+00:00",
            next_action="Wait for external dependency.",
        )
        backend = self.create([(task_path, task_meta, task_body)])
        CORE.export_sqlite_projections()
        with patch.object(CORE, "push_replica"):
            CORE.mutate(
                argparse.Namespace(
                    task="AR-0001", owner="worker-a", status="blocked", note="external wait"
                ),
                "release",
            )
            CORE.mutate(
                argparse.Namespace(task="AR-0001", expected_revision=2, note="external clear"),
                "unblock",
            )
            CORE.mutate(
                argparse.Namespace(task="AR-0001", owner="worker-b", lease_minutes=10),
                "claim",
            )
        final = backend.load_tasks()[0][1]
        self.assertEqual(("in_progress", 4), (final["status"], final["task_revision"]))
        self.assertEqual("Wait for external dependency.", final["next_action"])
        self.assertEqual([], backend.load_session_records("AR-0001"))
        with closing(sqlite3.connect(self.database)) as connection:
            self.assertEqual(
                ["import", "release", "unblock", "claim"],
                [row[0] for row in connection.execute("SELECT kind FROM events ORDER BY revision")],
            )

    def test_sqlite_unique_pause_resume_restores_next_action(self) -> None:
        self.configure_core(backend="sqlite")
        task_path, task_meta, task_body = task("AR-0001", status="in_progress")
        task_meta.update(
            owner="worker-a",
            claim_expires="2099-01-01T00:00:00+00:00",
            next_action="Resume this exact step.",
        )
        backend = self.create([(task_path, task_meta, task_body)])
        CORE.export_sqlite_projections()
        with patch.object(CORE, "push_replica"):
            CORE.mutate(
                argparse.Namespace(
                    task="AR-0001", owner="worker-a", expected_revision=1, note="pause"
                ),
                "pause",
            )
            CORE.mutate(
                argparse.Namespace(
                    task="AR-0001",
                    expected_revision=2,
                    session="AR-0001@2",
                    note="resume",
                ),
                "resume",
            )
        final = backend.load_tasks()[0][1]
        self.assertEqual(("open", 3), (final["status"], final["task_revision"]))
        self.assertEqual("Resume this exact step.", final["next_action"])

    def test_sqlite_resume_projection_failure_keeps_committed_authority(self) -> None:
        self.configure_core(backend="sqlite")
        blocked = task("AR-0001", status="blocked")
        backend = self.create(
            [blocked],
            session_records=[
                CORE.build_session_record(blocked[1], "pause", "2026-10-08T00:00:00+00:00")
            ],
        )
        CORE.export_sqlite_projections()
        with (
            patch.object(CORE, "export_sqlite_projections", side_effect=OSError(28, "disk full")),
            self.assertRaisesRegex(CORE.StorageCommittedError, "SQLITE_COMMITTED_EXPORT_FAILED"),
        ):
            CORE.mutate(
                argparse.Namespace(
                    task="AR-0001",
                    expected_revision=1,
                    session="AR-0001@1",
                    note="resume",
                ),
                "resume",
            )
        committed = backend.load_tasks()[0][1]
        self.assertEqual(("open", 2), (committed["status"], committed["task_revision"]))
        self.assertIn('"status": "blocked"', (self.tasks / "AR-0001-test.md").read_text())

    def test_sqlite_unblock_projection_failure_keeps_committed_authority(self) -> None:
        self.configure_core(backend="sqlite")
        backend = self.create([task("AR-0001", status="blocked")])
        CORE.export_sqlite_projections()
        with (
            patch.object(CORE, "export_sqlite_projections", side_effect=OSError(28, "disk full")),
            self.assertRaisesRegex(CORE.StorageCommittedError, "SQLITE_COMMITTED_EXPORT_FAILED"),
        ):
            CORE.mutate(
                argparse.Namespace(task="AR-0001", expected_revision=1, note="external clear"),
                "unblock",
            )
        committed = backend.load_tasks()[0][1]
        self.assertEqual(("open", 2), (committed["status"], committed["task_revision"]))
        self.assertIn('"status": "blocked"', (self.tasks / "AR-0001-test.md").read_text())
        CORE.export_sqlite_projections()
        self.assertIn('"status": "open"', (self.tasks / "AR-0001-test.md").read_text())

    def test_parallel_sqlite_unblocks_have_one_exact_revision_winner(self) -> None:
        self.configure_core(backend="sqlite")
        backend = self.create([task("AR-0001", status="blocked")])
        CORE.export_sqlite_projections()
        context = multiprocessing.get_context("fork")
        start = context.Event()
        outcomes: Any = context.Queue()
        workers = [
            context.Process(target=sqlite_unblock_worker, args=(start, outcomes)) for _ in range(2)
        ]
        for process in workers:
            process.start()
        start.set()
        for process in workers:
            process.join(10)
            self.assertEqual(0, process.exitcode)
        self.assertEqual(
            ["accepted", "rejected"], sorted(outcomes.get(timeout=2)[0] for _ in workers)
        )
        final = backend.load_tasks()[0][1]
        self.assertEqual(("open", 2), (final["status"], final["task_revision"]))
        self.assertEqual([], backend.load_session_records("AR-0001"))

    def test_parallel_sqlite_resumes_have_one_exact_revision_winner(self) -> None:
        self.configure_core(backend="sqlite")
        blocked = task("AR-0001", status="blocked")
        backend = self.create(
            [blocked],
            session_records=[
                CORE.build_session_record(blocked[1], "pause", "2026-10-08T00:00:00+00:00")
            ],
        )
        CORE.export_sqlite_projections()
        context = multiprocessing.get_context("fork")
        start = context.Event()
        outcomes: Any = context.Queue()
        workers = [
            context.Process(target=sqlite_resume_worker, args=(start, outcomes)) for _ in range(2)
        ]
        for process in workers:
            process.start()
        start.set()
        for process in workers:
            process.join(10)
            self.assertEqual(0, process.exitcode)
        self.assertEqual(
            ["accepted", "rejected"], sorted(outcomes.get(timeout=2)[0] for _ in workers)
        )
        final = backend.load_tasks()[0][1]
        self.assertEqual(("open", 2), (final["status"], final["task_revision"]))

    def test_sqlite_projection_failure_does_not_rollback_committed_task(self) -> None:
        self.configure_core(backend="sqlite")
        self.create()
        with (
            patch.object(CORE, "export_sqlite_projections", side_effect=OSError(28, "disk full")),
            self.assertRaisesRegex(CORE.StorageCommittedError, "SQLITE_COMMITTED_EXPORT_FAILED"),
        ):
            CORE.mutate(
                argparse.Namespace(task="AR-0001", owner="worker", lease_minutes=10), "claim"
            )
        self.assertEqual(2, CORE.all_tasks()[0][1]["task_revision"])

    def test_process_death_after_commit_before_projection_reconciles_from_authority(self) -> None:
        self.configure_core(backend="sqlite")
        backend = self.create()
        CORE.export_sqlite_projections()
        process = multiprocessing.get_context("fork").Process(
            target=_commit_then_crash_before_projection,
            args=(str(self.database), str(self.tasks)),
        )
        process.start()
        process.join(timeout=10)
        self.assertEqual(-signal.SIGKILL, process.exitcode)
        self.assertFalse(process.is_alive())

        committed = next(item for item in backend.load_tasks() if item[1]["id"] == "AR-0001")
        self.assertEqual(
            ("in_progress", 2), (committed[1]["status"], committed[1]["task_revision"])
        )
        stale_projection = (self.tasks / "AR-0001-test.md").read_text()
        self.assertIn('"status": "open"', stale_projection)
        CORE.export_sqlite_projections()
        reconciled = (self.tasks / "AR-0001-test.md").read_text()
        self.assertIn('"status": "in_progress"', reconciled)

    def test_sqlite_command_journal_snapshot_doctor_and_offline_reconcile(self) -> None:
        self.configure_core(backend="sqlite")
        self.create()
        self.assertEqual([], CORE.storage_backend().load_session_records())
        tasks = CORE.all_tasks()
        CORE.write_sqlite_projections(tasks)
        CORE.export_sqlite_projections()
        CORE.append_command_result("AR-0001", "worker", "f" * 64, 0, False)
        with patch("builtins.print") as output:
            CORE.cmd_snapshot()
        self.assertTrue(
            any("STORAGE_BACKEND=sqlite" in str(call) for call in output.call_args_list)
        )
        with patch("builtins.print"):
            self.assertEqual(0, CORE.cmd_doctor(live=True))
        CORE.RUNTIME.mkdir(exist_ok=True)
        CORE.CONFIG.write_text("{}")
        with patch("builtins.print"):
            self.assertEqual(0, CORE.cmd_doctor(live=True))
        self.assertTrue(CORE.reconcile(do_commit=False))

    def test_sqlite_run_needs_no_runtime_or_network_publication(self) -> None:
        self.configure_core(backend="sqlite")
        self.create()
        stale = self.root / "sessions/AR-9999.jsonl"
        stale.parent.mkdir()
        stale.write_text("stale\n")
        CORE.export_sqlite_projections()
        CORE.mutate(argparse.Namespace(task="AR-0001", owner="worker", lease_minutes=10), "claim")
        with (
            patch.object(binding_recovery, "checkpoint_source", return_value="d" * 40),
            patch.dict("sys.modules", {CORE.__name__: CORE}),
        ):
            CORE.cmd_checkpoint(
                argparse.Namespace(task="AR-0001", owner="worker", expected_revision=2)
            )
        args = argparse.Namespace(
            task="AR-0001", owner="worker", timeout_seconds=5.0, command=["/bin/true"]
        )
        with patch.object(CORE, "reconcile", return_value=True) as reconcile:
            self.assertEqual(0, CORE.cmd_run(args))
        reconcile.assert_called_once_with(
            do_commit=False,
            push=False,
            policy=CORE.DEFAULT_EVIDENCE_POLICY,
        )
        connection = sqlite3.connect(self.database)
        self.assertEqual(
            1, connection.execute("SELECT count(*) FROM command_results").fetchone()[0]
        )
        self.assertEqual(
            (1, "run"),
            connection.execute(
                "SELECT count(*), json_extract(record_json, '$.trigger') FROM session_records"
            ).fetchone(),
        )
        self.assertEqual(
            (1, "d" * 40),
            connection.execute(
                "SELECT count(*), json_extract(record_json, '$.source_commit') "
                "FROM checkpoint_records"
            ).fetchone(),
        )
        self.assertTrue((self.root / "checkpoints/AR-0001.jsonl").exists())
        self.assertFalse(stale.exists())
        with patch("builtins.print"):
            CORE.cmd_snapshot("AR-0001")
        connection.close()

    def test_legacy_checkpoint_migration_persists_audit_and_product_anchor(self) -> None:
        for backend in ("git", "sqlite"):
            with self.subTest(backend=backend), TemporaryDirectory() as temporary:
                root = Path(temporary)
                self.root = root / "state"
                self.root.mkdir()
                self.tasks = self.root / "tasks"
                self.tasks.mkdir()
                self.database = self.root / ".runtime/coordinator.sqlite3"
                product = root / "product"
                product.mkdir()

                def git(directory: Path, *arguments: str) -> str:
                    return subprocess.run(  # noqa: S603
                        ["/usr/bin/git", "-C", str(directory), *arguments],
                        check=True,
                        capture_output=True,
                        text=True,
                    ).stdout.strip()

                for directory in (self.root, product):
                    git(directory, "init", "-q")
                    git(directory, "config", "user.name", "Test")
                    git(directory, "config", "user.email", "test@example.invalid")
                    git(directory, "config", "commit.gpgsign", "false")
                    git(
                        directory,
                        "-c",
                        "user.name=Test",
                        "-c",
                        "user.email=test@example.invalid",
                        "commit",
                        "--allow-empty",
                        "-qm",
                        directory.name,
                    )
                legacy = git(self.root, "rev-parse", "HEAD")
                product_head = git(product, "rev-parse", "HEAD")
                git(product, "worktree", "add", "-qb", "feature/worker", str(root / "worker"))
                self.configure_core(backend=backend)
                fixture = task(
                    "AR-0001",
                    status="in_progress",
                    owner="worker",
                    claim_expires="2099-01-01T00:00:00+00:00",
                    worktree_key="worker",
                    branch="feature/worker",
                    checkpoint_commit=legacy,
                )
                if backend == "sqlite":
                    self.create([fixture])
                else:
                    CORE.write_task(self.tasks / fixture[0], fixture[1], fixture[2])
                args = argparse.Namespace(
                    task="AR-0001",
                    owner="worker",
                    expected_revision=1,
                    migrate_legacy_state_checkpoint=legacy,
                )
                with (
                    patch.dict("sys.modules", {CORE.__name__: CORE}),
                    patch.object(CORE, "invocation_worktree", return_value=None),
                    patch.object(
                        CORE,
                        "config",
                        return_value={"projects_root": str(root), "product_worktree": "product"},
                    ),
                ):
                    CORE.cmd_checkpoint(args)
                _, saved, body = CORE.locate("AR-0001")
                self.assertEqual(product_head, saved["checkpoint_commit"])
                self.assertEqual(product_head, saved["product_history_anchor"])
                self.assertIn(f"Migrated legacy state checkpoint {legacy}.", body)
                self.assertEqual(
                    product_head, CORE.load_checkpoints(self.root, "AR-0001")[-1]["source_commit"]
                )
                if backend == "git":
                    committed_task = git(self.root, "show", "HEAD:tasks/AR-0001-test.md")
                    committed_checkpoint = git(self.root, "show", "HEAD:checkpoints/AR-0001.jsonl")
                    committed_meta = json.loads(committed_task.split("---\n", 2)[1])
                    self.assertEqual(product_head, committed_meta["checkpoint_commit"])
                    self.assertEqual(product_head, committed_meta["product_history_anchor"])
                    self.assertIn(f"Migrated legacy state checkpoint {legacy}.", committed_task)
                    self.assertEqual(
                        product_head, json.loads(committed_checkpoint)["source_commit"]
                    )
                    self.assertNotEqual(legacy, git(self.root, "rev-parse", "HEAD"))

    def test_sqlite_session_record_reader_rejects_corrupt_rows(self) -> None:
        self.configure_core(backend="sqlite")
        self.create()
        connection = sqlite3.connect(self.database)
        connection.execute(
            "CREATE TABLE session_records(sequence INTEGER PRIMARY KEY, task_id TEXT, "
            "task_revision INTEGER, record_json TEXT, recorded_at TEXT)"
        )
        connection.execute("INSERT INTO session_records VALUES (1, 'AR-0001', 2, '[]', 'now')")
        connection.commit()
        connection.close()
        with self.assertRaisesRegex(RuntimeError, "invalid session record"):
            CORE.storage_backend().load_session_records()
        connection = sqlite3.connect(self.database)
        connection.execute("UPDATE session_records SET record_json='not-json'")
        connection.commit()
        connection.close()
        with self.assertRaisesRegex(RuntimeError, "invalid session JSON"):
            CORE.storage_backend().load_session_records()

    def test_sqlite_session_reader_rejects_semantic_identity_corruption(self) -> None:
        self.configure_core(backend="sqlite")
        backend = self.create()
        blocked = task("AR-0001", status="blocked")[1]
        record = CORE.build_session_record(blocked, "pause", "2026-10-08T00:00:00+00:00")
        connection = sqlite3.connect(self.database)
        connection.execute(
            """CREATE TABLE session_records(
               sequence INTEGER PRIMARY KEY, task_id TEXT, task_revision INTEGER,
               record_json TEXT, recorded_at TEXT)"""
        )
        connection.execute(
            "INSERT INTO session_records VALUES (1, 'AR-0001', 1, ?, 'now')",
            (json.dumps(dict(record, task="AR-0002")),),
        )
        connection.commit()
        with self.assertRaisesRegex(RuntimeError, "identity mismatch"):
            backend.load_session_records()
        incoherent = dict(record, step_state={"status": "open", "task_revision": 1})
        connection.execute(
            "UPDATE session_records SET record_json=?",
            (json.dumps(incoherent),),
        )
        connection.commit()
        connection.close()
        with self.assertRaisesRegex(RuntimeError, "invalid session record"):
            backend.load_session_records()

    def test_sqlite_duplicate_pause_resume_stutters_before_projection(self) -> None:
        self.configure_core(backend="sqlite")
        blocked = task("AR-0001", status="blocked")
        backend = self.create([blocked])
        CORE.export_sqlite_projections()
        record = CORE.build_session_record(blocked[1], "pause", "2026-10-08T00:00:00+00:00")
        connection = sqlite3.connect(self.database)
        connection.execute(
            """CREATE TABLE session_records(
               sequence INTEGER PRIMARY KEY, task_id TEXT, task_revision INTEGER,
               record_json TEXT, recorded_at TEXT)"""
        )
        payload = json.dumps(record, sort_keys=True, separators=(",", ":"))
        connection.executemany(
            "INSERT INTO session_records VALUES (?, 'AR-0001', 1, ?, 'now')",
            [(1, payload), (2, payload)],
        )
        connection.commit()
        connection.close()
        task_before = backend.load_tasks()[0][1]
        projection_before = (self.tasks / "AR-0001-test.md").read_bytes()
        with (
            patch.object(CORE, "export_sqlite_projections") as export,
            self.assertRaisesRegex(RuntimeError, "ambiguous"),
        ):
            CORE.mutate(
                argparse.Namespace(
                    task="AR-0001",
                    expected_revision=1,
                    session="AR-0001@1",
                    note="resume",
                ),
                "resume",
            )
        self.assertEqual(task_before, backend.load_tasks()[0][1])
        self.assertEqual(projection_before, (self.tasks / "AR-0001-test.md").read_bytes())
        export.assert_not_called()

    def test_sqlite_boolean_pause_revision_stutters_before_projection(self) -> None:
        self.configure_core(backend="sqlite")
        blocked = task("AR-0001", status="blocked")
        backend = self.create([blocked])
        CORE.export_sqlite_projections()
        record = CORE.build_session_record(blocked[1], "pause", "2026-10-08T00:00:00+00:00")
        record.update(
            task_revision=True,
            step_state={"status": "blocked", "task_revision": True},
        )
        connection = sqlite3.connect(self.database)
        connection.execute(
            """CREATE TABLE session_records(
               sequence INTEGER PRIMARY KEY, task_id TEXT, task_revision INTEGER,
               record_json TEXT, recorded_at TEXT)"""
        )
        connection.execute(
            "INSERT INTO session_records VALUES (?, ?, ?, ?, ?)",
            (
                1,
                "AR-0001",
                1,
                json.dumps(record, sort_keys=True, separators=(",", ":")),
                "now",
            ),
        )
        connection.commit()
        connection.close()
        task_before = backend.load_tasks()[0][1]
        projection = self.tasks / "AR-0001-test.md"
        projection_before = projection.read_bytes()
        with (
            patch.object(CORE, "export_sqlite_projections") as export,
            self.assertRaisesRegex(RuntimeError, "invalid session record"),
        ):
            CORE.mutate(
                argparse.Namespace(
                    task="AR-0001",
                    expected_revision=1,
                    session="AR-0001@1",
                    note="resume",
                ),
                "resume",
            )
        self.assertEqual(task_before, backend.load_tasks()[0][1])
        self.assertEqual(projection_before, projection.read_bytes())
        export.assert_not_called()

    def test_sqlite_session_reader_translates_unexpected_database_errors(self) -> None:
        self.configure_core(backend="sqlite")
        self.create()

        class BrokenConnection:
            def execute(self, _query: str, _parameters: tuple[object, ...] = ()) -> Any:
                raise sqlite3.OperationalError("database unavailable")

            def close(self) -> None:
                return None

        backend = CORE.storage_backend()
        with (
            patch.object(backend, "_connect", return_value=BrokenConnection()),
            self.assertRaisesRegex(RuntimeError, "database unavailable"),
        ):
            backend.load_session_records()

    def test_selector_rejects_malformed_unknown_and_mismatched_values(self) -> None:
        self.configure_core()
        for value in (
            "not-json",
            "{}",
            json.dumps(
                {"schema_version": 1, "project_id": BINDING["project_id"], "backend": "remote"}
            ),
        ):
            CORE.BACKEND_CONFIG.write_text(value)
            with self.assertRaises(RuntimeError):
                CORE.backend_selection()
        CORE.BACKEND_CONFIG.write_text(
            json.dumps({"schema_version": 1, "project_id": "foreign", "backend": "git"})
        )
        with self.assertRaisesRegex(RuntimeError, "storage backend"):
            CORE._assert_storage_binding(BINDING)

    def test_migration_rejects_malformed_legacy_command_journal(self) -> None:
        self.configure_core()
        CORE.RUNTIME.mkdir(exist_ok=True)
        journal = CORE.RUNTIME / "command-results.jsonl"
        for value, message in (
            ("not-json\n", "line 1"),
            (json.dumps({"task": "AR-0001"}) + "\n", "line 1"),
        ):
            journal.write_text(value)
            with self.assertRaisesRegex(RuntimeError, message):
                CORE.legacy_command_results()

    def test_storage_binding_opens_bound_sqlite_database(self) -> None:
        self.configure_core(backend="sqlite")
        self.create()
        CORE._assert_storage_binding(BINDING)

    def test_sqlite_init_is_default_atomic_and_git_remains_opt_in(self) -> None:
        self.configure_core()
        CORE.PROJECT_CONFIG.unlink()
        CORE.BINDING.unlink()
        CORE.BACKEND_CONFIG.unlink()
        self.write_git_tasks()
        args = argparse.Namespace(
            state_repository="owner/state",
            product_repository="owner/product",
            project_name="test-project",
            project_title="Test Project",
            status_view=False,
            commit_signoff=False,
            backend="sqlite",
        )
        top = subprocess.CompletedProcess([], 0, str(self.root) + "\n", "")
        with (
            patch.object(CORE, "run", return_value=top),
            patch.object(CORE, "git_repository_slug", return_value="owner/state"),
            patch.object(CORE.Path, "cwd", return_value=self.root),
            patch.object(CORE.uuid, "uuid4", return_value=CORE.uuid.UUID(BINDING["project_id"])),
            patch("builtins.print"),
        ):
            CORE.cmd_init(args)
        self.assertEqual("sqlite", CORE.backend_selection()["backend"])
        self.assertTrue(self.database.is_file())

    def test_sqlite_init_failure_restores_all_binding_files(self) -> None:
        self.configure_core()
        CORE.PROJECT_CONFIG.unlink()
        CORE.BINDING.unlink()
        CORE.BACKEND_CONFIG.unlink()
        bad = task("AR-0001")
        bad[1]["title"] = ""
        self.write_git_tasks([bad])
        args = argparse.Namespace(
            state_repository="owner/state",
            product_repository="owner/product",
            project_name="test-project",
            project_title="Test Project",
            status_view=False,
            commit_signoff=False,
            backend="sqlite",
        )
        top = subprocess.CompletedProcess([], 0, str(self.root) + "\n", "")
        with (
            patch.object(CORE, "run", return_value=top),
            patch.object(CORE, "git_repository_slug", return_value="owner/state"),
            patch.object(CORE.Path, "cwd", return_value=self.root),
            self.assertRaisesRegex(RuntimeError, "initial task import"),
        ):
            CORE.cmd_init(args)
        self.assertFalse(CORE.PROJECT_CONFIG.exists())
        self.assertFalse(CORE.BINDING.exists())
        self.assertFalse(CORE.BACKEND_CONFIG.exists())
        self.assertFalse(self.database.exists())

    def test_reconcile_publication_is_optional_bounded_and_ordered(self) -> None:
        self.configure_core(backend="sqlite")
        tracked = task("AR-0001")
        tracked[1]["worktree_key"] = "worker-1"
        backend = self.create([tracked])
        CORE.RUNTIME.mkdir(exist_ok=True)
        CORE.CONFIG.write_text('{"github_repository": "owner/product"}')
        state: dict[str, Any] = {
            "remote_main": "a" * 40,
            "origin_main": "a" * 40,
            "primary_head": "b" * 40,
            "worktrees": [
                {
                    "key": "worker-1",
                    "branch": "feature/test",
                    "head": "c" * 40,
                    "dirty": True,
                    "paths": ["safe/path.py"],
                    "behind": 0,
                    "ahead": 1,
                }
            ],
            "prs": [],
            "runs": [],
        }
        with (
            patch.object(CORE, "project_scan", return_value=state),
            patch.object(CORE, "commit", return_value=True) as commit,
            patch.object(CORE, "push_replica") as push,
        ):
            self.assertTrue(CORE.reconcile(do_commit=True, push=True))
        commit.assert_called_once()
        push.assert_called_once()
        observed = backend.load_tasks()[0][1]
        self.assertEqual(observed["observed_branch"], "feature/test")
        self.assertEqual(observed["observed_head"], "c" * 40)
        self.assertTrue(observed["observed_dirty"])
        self.assertEqual(observed["task_revision"], 2)
        self.assertIn("feature/test", (self.tasks / tracked[0]).read_text())
        backend.update_observations(
            {"worker-1": state["worktrees"][0]}, "2026-09-08T00:02:00+00:00"
        )
        self.assertEqual(
            backend.load_tasks()[0][1]["task_revision"], 2, "identical scans must be idempotent"
        )
        with self.assertRaisesRegex(RuntimeError, "requires --commit"):
            CORE.reconcile(do_commit=False, push=True)

    def test_projection_removes_non_authoritative_task_and_reports_invalid_view(self) -> None:
        self.configure_core(backend="sqlite")
        self.create()
        stale = self.tasks / "AR-9999-stale.md"
        stale.write_text("stale")
        CORE.export_sqlite_projections()
        self.assertFalse(stale.exists())
        with (
            patch.object(CORE, "validate", return_value=["injected"]),
            self.assertRaisesRegex(RuntimeError, "projection validation"),
        ):
            CORE.export_sqlite_projections()

    def test_sqlite_negative_open_and_mountinfo_paths(self) -> None:
        missing = SQLiteBackend(self.root / "missing.sqlite3", BINDING, self.tasks)
        with self.assertRaisesRegex(RuntimeError, "SQLITE_MISSING"):
            missing.load_tasks()
        link = self.root / "link.sqlite3"
        link.symlink_to(self.database)
        with self.assertRaisesRegex(RuntimeError, "symlink"):
            SQLiteBackend(link, BINDING, self.tasks).load_tasks()
        require_local_filesystem(self.database, "malformed line")

    def test_disk_full_read_only_and_io_errors_have_stable_classifications(self) -> None:
        cases = (
            (sqlite3.SQLITE_FULL, "SQLITE_STORAGE_FULL"),
            (sqlite3.SQLITE_READONLY, "SQLITE_READ_ONLY"),
            (sqlite3.SQLITE_IOERR, "SQLITE_IO_ERROR"),
        )
        for code, classification in cases:
            error = sqlite3.OperationalError("injected")
            error.sqlite_errorcode = code
            self.assertIn(classification, str(_translate(error)))

    def test_retired_backend_rejects_stale_process_connections(self) -> None:
        backend = self.create()
        projected: list[str] = []
        backend.retire(
            lambda tasks: projected.extend(item[1]["id"] for item in tasks), lambda: None
        )
        self.assertEqual(["AR-0001"], projected)
        with self.assertRaisesRegex(RuntimeError, "BACKEND_INACTIVE"):
            backend.load_tasks()

    def test_retire_rejects_unexportable_identity_bound_command_results(self) -> None:
        backend = self.create()
        backend.append_command_result(
            "AR-0001", "worker", "a" * 64, 0, "EXIT", "2026-09-08", "b" * 32
        )
        with self.assertRaisesRegex(RuntimeError, "SQLITE_COMMAND_RESULTS_NOT_EXPORTED"):
            backend.retire(lambda _tasks: self.fail("must not project"), self.fail)
        self.assertEqual("open", backend.load_tasks()[0][1]["status"])

    def test_retire_selector_failure_rolls_back_database_state(self) -> None:
        backend = self.create()

        def fail_selector() -> None:
            raise RuntimeError("selector switch failed")

        with self.assertRaisesRegex(RuntimeError, "selector switch failed"):
            backend.retire(lambda _tasks: None, fail_selector)

        self.assertEqual("open", backend.load_tasks()[0][1]["status"])
        with closing(sqlite3.connect(self.database)) as connection, connection:
            self.assertEqual(
                "active",
                connection.execute("SELECT value FROM metadata WHERE key='state'").fetchone()[0],
            )

    def test_git_writer_waiting_across_backend_switch_is_fenced(self) -> None:
        self.configure_core(backend="git")
        self.write_git_tasks()
        with (
            patch.object(
                CORE, "backend_selection", side_effect=[{"backend": "git"}, {"backend": "sqlite"}]
            ),
            self.assertRaisesRegex(RuntimeError, "BACKEND_CHANGED"),
        ):
            CORE.mutate(
                argparse.Namespace(task="AR-0001", owner="worker", lease_minutes=10), "claim"
            )
        self.assertEqual("open", CORE.git_tasks()[0][1]["status"])


if __name__ == "__main__":
    unittest.main()
