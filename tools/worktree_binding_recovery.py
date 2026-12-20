# Copyright (C) Huawei Technologies Co., Ltd. 2026. All rights reserved.
# SPDX-License-Identifier: MIT
"""Audited recovery of inactive task worktree identities."""

from pathlib import Path
from types import SimpleNamespace
from typing import Any


def add_parser(commands: Any) -> None:
    item = commands.add_parser("recover-worktree-binding")
    item.add_argument("task")
    item.add_argument("--expected-revision", type=int, required=True)
    item.add_argument("--old-branch", required=True)
    item.add_argument("--old-worktree-key", required=True)
    item.add_argument("--branch", default="")
    item.add_argument("--worktree-key", default="")
    item.add_argument("--note", required=True)


def require_recoverable(runtime: Any, args: Any, meta: dict[str, Any]) -> None:
    if args.expected_revision != meta["task_revision"]:
        raise RuntimeError("stale revision for worktree binding recovery")
    if meta.get("status") != "open" or meta.get("owner") or meta.get("claim_expires"):
        raise RuntimeError("binding recovery requires an open, unowned task without a lease")
    if meta.get("claim_process") is not None:
        raise RuntimeError("binding recovery requires a cleared worker identity")
    runtime.require_no_execution_reservation(meta)
    if not runtime.valid_binding_branch(args.old_branch) or not runtime.valid_binding_worktree(
        args.old_worktree_key
    ):
        raise RuntimeError("invalid retained worktree identity")
    if (meta.get("branch"), meta.get("worktree_key")) != (
        args.old_branch,
        args.old_worktree_key,
    ):
        raise RuntimeError("retained worktree identity does not match")


def require_product_worktree(runtime: Any, args: Any) -> None:
    """Require the exact direct child to be a registered product worktree on the branch."""
    settings = runtime.config()
    projects_root = Path(str(settings["projects_root"]))
    product = projects_root / str(settings["product_worktree"])
    target = projects_root / args.worktree_key
    with runtime.change_drift.bound_worktree(
        {"worktree_key": args.worktree_key}, projects_root, str(settings["product_worktree"])
    ) as descriptor:
        listed = runtime.run(["git", "-C", str(product), "worktree", "list", "--porcelain"])
        matches = [
            (path, branch)
            for path, _head, branch in runtime.parse_worktree_listing(listed.stdout)
            if path.resolve() == target.resolve()
        ]
        if len(matches) != 1 or matches[0][1] != args.branch:
            raise RuntimeError(
                "replacement must be the configured product worktree on the requested branch"
            )
        actual = runtime.run(
            ["git", "-C", str(descriptor), "symbolic-ref", "--short", "-q", "HEAD"],
            check=False,
        )
        if actual.returncode != 0 or actual.stdout.strip() != args.branch:
            raise RuntimeError("replacement worktree branch does not match the requested branch")


def recover(namespace: dict[str, Any], args: Any, meta: dict[str, Any], tasks: list[Any]) -> str:
    """Recover one exact inactive binding while retaining its audit trail."""
    runtime = SimpleNamespace(**namespace)
    require_recoverable(runtime, args, meta)
    if bool(args.branch) != bool(args.worktree_key):
        raise RuntimeError("replacement branch and worktree key must be supplied together")
    if args.branch and (
        not runtime.valid_binding_branch(args.branch)
        or not runtime.valid_binding_worktree(args.worktree_key)
    ):
        raise RuntimeError("invalid replacement worktree identity")
    if args.branch and runtime.binding_identity_conflicts(args, meta, tasks):
        raise RuntimeError("replacement worktree identity conflicts with an active task")
    if (args.branch, args.worktree_key) == (args.old_branch, args.old_worktree_key):
        raise RuntimeError("replacement worktree identity must differ")
    if args.branch:
        require_product_worktree(runtime, args)
    if not isinstance(args.note, str) or not args.note.strip() or len(args.note) > 500:
        raise RuntimeError("binding recovery requires a bounded nonempty note")
    if (
        "\n" in args.note
        or "\r" in args.note
        or runtime.private_text_errors(Path("tasks/recovery.md"), args.note)
    ):
        raise RuntimeError("binding recovery note must be a single privacy-safe line")
    runtime.retry_circuit.require_no_live_reservation(meta, runtime.now())
    candidate = dict(meta)
    retired = retire_envelope(runtime, candidate)
    new_key = args.worktree_key or "none"
    new_branch = args.branch or "none"
    note = (
        f"Recovered worktree binding {args.old_worktree_key} on {args.old_branch} to "
        f"{new_key} on {new_branch}: {args.note.strip()}{retired}"
    )
    if runtime.private_text_errors(Path("tasks/recovery.md"), note):
        raise RuntimeError("binding recovery audit must be privacy-safe")
    candidate.update(branch=args.branch, worktree_key=args.worktree_key)
    meta.clear()
    meta.update(candidate)
    return note


def retire_envelope(runtime: Any, meta: dict[str, Any]) -> str:
    """Record the old immutable authority and require a freshly bound envelope."""
    fields = (
        "execution_envelope_ref",
        "execution_envelope_revision",
        "execution_envelope_task_revision",
        "execution_envelope_digest",
        "execution_envelope",
    )
    if not any(meta.get(field) is not None for field in fields):
        return ""
    envelope = meta.get("execution_envelope")
    if (
        not runtime.execution_envelope.valid_binding(meta)
        or not isinstance(envelope, dict)
        or runtime.execution_envelope.errors(envelope)
        or runtime.execution_envelope.canonical_digest(envelope)
        != meta.get("execution_envelope_digest")
        or envelope.get("task") != meta.get("id")
        or envelope.get("envelope_revision") != meta.get("execution_envelope_revision")
        or envelope.get("task_revision") != meta.get("execution_envelope_task_revision")
    ):
        raise RuntimeError("cannot retire an incoherent execution envelope")
    reference = meta["execution_envelope_ref"]
    digest = meta["execution_envelope_digest"]
    revision = meta["execution_envelope_revision"]
    task_revision = meta["execution_envelope_task_revision"]
    meta["execution_envelope_retired"] = {field: meta[field] for field in fields}
    for field in fields:
        meta.pop(field, None)
    meta["execution_envelope_rebind_required"] = True
    return (
        f"; retired envelope {reference} revision {revision} task revision {task_revision}"
        f" digest {digest}; fresh envelope binding required"
    )
