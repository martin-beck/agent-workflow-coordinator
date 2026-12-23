# Copyright (C) Huawei Technologies Co., Ltd. 2026. All rights reserved.
# SPDX-License-Identifier: MIT
"""Wrapped command completion and durable retry-circuit recording."""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import subprocess
import sys
import uuid
from typing import Any

if __package__:
    from . import linked_git_projection
else:  # pragma: no cover - direct handoffctl execution
    import linked_git_projection  # type: ignore[import-not-found,no-redef]


def cmd_run(runtime: Any, args: argparse.Namespace) -> int:  # noqa: C901
    """Execute one fenced command, then durably record its result and retry state."""
    if not args.command:
        raise RuntimeError("missing command")
    try:
        (
            policy,
            command_hash,
            timeout,
            timed_out,
            returncode,
            execution_id,
            execution_revision,
        ) = runtime._cmd_run_fenced(args)
    finally:
        release = getattr(runtime, "release_envelope_worktree", None)
        if callable(release):
            release(args)
    if execution_id is not None:
        result = argparse.Namespace(
            task=args.task,
            owner=args.owner,
            expected_revision=execution_revision,
            execution_id=execution_id,
            classification="SUBPROCESS_TIMEOUT" if timed_out else "EXIT",
            returncode=returncode,
            recorded_at=runtime.now(),
        )
        try:
            runtime.mutate(result, "execution-result", policy)
        except Exception:
            runtime.append_command_result(
                args.task, args.owner, command_hash, returncode, timed_out
            )
            raise
        _, recorded, _ = runtime.locate(args.task)
        execution_revision = int(recorded["task_revision"])
    if hasattr(args, "retry_circuit_reservation"):
        args.retry_circuit_failure = (
            ("SUBPROCESS_TIMEOUT" if timed_out else "RETRYABLE" if returncode == 75 else "EXIT")
            if returncode
            else None
        )
        args.retry_circuit_classification = "SUBPROCESS_TIMEOUT" if timed_out else "EXIT"
        args.autonomy_returncode = returncode
        try:
            runtime.append_command_result(
                args.task,
                args.owner,
                command_hash,
                returncode,
                timed_out,
                args.retry_circuit_reservation,
            )
        except Exception as error:
            raise RuntimeError(
                "COMMAND_RESULT_UNKNOWN: command ran but its result could not be durably "
                "journaled; retain the reservation and inspect side effects before any retry"
            ) from error
        if hasattr(args, "autonomy_limits_policy"):
            args.autonomy_diff_bytes = runtime.al.diff_bytes(runtime.ROOT)
        args.note = (
            f"Recorded command timeout; classification=SUBPROCESS_TIMEOUT; "
            f"deadline={timeout:.1f}s; command argv SHA-256 {command_hash}."
            if timed_out
            else f"Recorded command exit {returncode}; command argv SHA-256 {command_hash}."
        )
        args._session_trigger = "run"
        runtime.mutate(args, "retry-circuit-complete", policy)
        return reconcile_result(runtime, args, policy, command_hash, returncode)
    if hasattr(args, "autonomy_limits_policy"):
        try:
            _, current, _ = runtime.locate(args.task)
            args.expected_revision = int(current["task_revision"])
            args.autonomy_returncode = returncode
            args.autonomy_diff_bytes = runtime.al.diff_bytes(runtime.ROOT)
            args._autonomy_limits_phase = "record"
            runtime.mutate(args, "autonomy-limits-record", policy)
        except Exception:
            runtime.append_command_result(
                args.task, args.owner, command_hash, returncode, timed_out
            )
            raise
        _, current, _ = runtime.locate(args.task)
        execution_revision = int(current["task_revision"])
    try:
        runtime.append_command_result(args.task, args.owner, command_hash, returncode, timed_out)
    except Exception as error:
        if execution_id is not None:
            raise RuntimeError(
                "EXECUTION_RESULT_UNKNOWN: command result could not be journaled"
            ) from error
        raise
    note = (
        f"Recorded command timeout; classification=SUBPROCESS_TIMEOUT; "
        f"deadline={timeout:.1f}s; command argv SHA-256 {command_hash}."
        if timed_out
        else f"Recorded command exit {returncode}; command argv SHA-256 {command_hash}."
    )
    update = argparse.Namespace(
        task=args.task,
        owner=args.owner,
        expected_revision=execution_revision,
        status=None,
        priority=None,
        summary=None,
        next_action=None,
        note=note,
        _session_trigger="run",
    )
    if execution_id is not None:
        update.execution_id = execution_id
        runtime.mutate(update, "execution-finish", policy)
    else:
        runtime.mutate(update, "update", policy)
    return reconcile_result(runtime, args, policy, command_hash, returncode)


def reconcile_result(
    runtime: Any, args: argparse.Namespace, policy: Any, command_hash: str, returncode: int
) -> int:
    sqlite = runtime.backend_selection()["backend"] == "sqlite"
    try:
        runtime.require_policy_unchanged(runtime.ROOT, policy)
        runtime.reconcile(do_commit=not sqlite, push=not sqlite, policy=policy)
    except Exception as error:
        raise runtime.PostCommandReconcileError(
            "COMMAND_RECORDED_POST_RECONCILE_FAILED: "
            f"task={args.task}; argv_sha256={command_hash}; {error}"
        ) from error
    return int(returncode)


def cmd_run_fenced(  # noqa: C901
    runtime: Any, args: argparse.Namespace
) -> tuple[Any, str, float, bool, int, str | None, int | None]:
    if runtime.backend_selection()["backend"] == "git":
        runtime.config()
    timeout = float(getattr(args, "timeout_seconds", runtime.COMMAND_TIMEOUT_SECONDS))
    if timeout <= 0:
        raise RuntimeError("command timeout must be positive")
    try:
        runtime.retry_circuit._window(
            getattr(args, "retry_window", runtime.retry_circuit.DEFAULT_WINDOW)
        )
    except ValueError as error:
        raise RuntimeError(str(error)) from error
    command_hash = hashlib.sha256("\0".join(args.command).encode()).hexdigest()
    execution_id: str | None = None
    execution_revision: int | None = None
    with runtime.task_execution_locked(args.task, exclusive=True, phase="retry_circuit_launch"):
        policy = runtime.require_active_owner(args.task, args.owner)
        timeout_cap = runtime.run_envelope_timeout(args)
        if timeout_cap is not None and timeout > timeout_cap:
            raise RuntimeError(f"command timeout exceeds envelope limit of {timeout_cap}s")
        runtime.require_policy_unchanged(runtime.ROOT, policy)
        runtime.al.prepare(runtime._RUN_RUNTIME, args, policy)
        command = runtime.sandboxed_envelope_command(args)
        if hasattr(args, "_envelope_worktree"):
            execution_id = uuid.uuid4().hex
            expires_at = (
                (dt.datetime.now(dt.UTC) + dt.timedelta(seconds=timeout + 60))
                .replace(microsecond=0)
                .isoformat()
            )
            _, current, _ = runtime.locate(args.task)
            reserve = argparse.Namespace(
                task=args.task,
                owner=args.owner,
                expected_revision=current["task_revision"],
                execution_id=execution_id,
                execution_expires_at=expires_at,
                command_class=args.command_class,
                scope_digest="sha256:"
                + hashlib.sha256(
                    json.dumps(list(args.scope_path), separators=(",", ":")).encode()
                ).hexdigest(),
                argv_digest=command_hash,
                expected_checkpoint=getattr(args, "_envelope_expected_head", None),
            )
            runtime.mutate(reserve, "execution-start", policy)
            _, reserved, _ = runtime.locate(args.task)
            dispatch = argparse.Namespace(
                task=args.task,
                owner=args.owner,
                expected_revision=reserved["task_revision"],
                execution_id=execution_id,
            )
            runtime.mutate(dispatch, "execution-dispatch", policy)
            _, authorized, _ = runtime.locate(args.task)
            execution_revision = int(authorized["task_revision"])
        else:
            identity = runtime.retry_circuit.normalized_identity(
                command_hash,
                getattr(args, "command_class", None),
                list(getattr(args, "scope_path", [])),
            )
            _, current, _ = runtime.locate(args.task)
            args.expected_revision = int(current["task_revision"])
            args.retry_circuit_identity = identity
            args.retry_circuit_reservation = uuid.uuid4().hex
            args.retry_window = getattr(args, "retry_window", runtime.retry_circuit.DEFAULT_WINDOW)
            args.retry_circuit_expires_at = (
                (dt.datetime.now(dt.UTC) + dt.timedelta(seconds=timeout + 60))
                .replace(microsecond=0)
                .isoformat()
            )
            runtime.mutate(args, "retry-circuit-reserve", policy)
            args.retry_circuit_resolution_revision = int(args.expected_revision) + 1
    timed_out = False
    try:
        if not runtime._credential_handoff_runtime:
            if getattr(args, "credential_fd", None) is not None:
                raise RuntimeError("credential helper unavailable")
            proc = subprocess.run(command, stdin=subprocess.DEVNULL, timeout=timeout)  # noqa: S603
        else:
            proc = runtime._credential_handoff_runtime.run_envelope_subprocess(
                command, timeout, args
            )
    except subprocess.TimeoutExpired:
        timed_out = True
        returncode = 124
    except linked_git_projection.ReapUnconfirmedError:
        raise
    except (RuntimeError, OSError) as error:
        if not getattr(args, "_envelope_linked_projection", False):
            raise
        print(f"linked publication stopped: {error}", file=sys.stderr)
        returncode = 1
    else:
        returncode = proc.returncode
    return policy, command_hash, timeout, timed_out, returncode, execution_id, execution_revision
