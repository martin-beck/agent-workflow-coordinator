# Copyright (C) Huawei Technologies Co., Ltd. 2026. All rights reserved.
# SPDX-License-Identifier: MIT
"""Revision-fenced edits to the dependency graph."""

from __future__ import annotations

import argparse
from collections.abc import Callable
from typing import Any

from tools.status_renderer import graph_errors


def add_parser(commands: Any) -> None:
    item = commands.add_parser("edit-dependencies")
    item.add_argument("task")
    item.add_argument("--expected-revision", type=int, required=True)
    item.add_argument("--dependency", dest="dependencies", action="append", default=[])
    item.add_argument("--note", required=True)


def handlers(core: dict[str, Any], args: argparse.Namespace, meta: Any, tasks: Any) -> Any:
    return lambda: apply(
        args,
        meta,
        tasks,
        core["require_no_execution_reservation"],
        core["retry_circuit"].require_no_live_reservation,
        core["now"](),
    )


def apply(
    args: argparse.Namespace,
    meta: Any,
    tasks: Any,
    require_no_execution: Callable[..., None],
    require_no_retry: Callable[..., None],
    current_time: object,
) -> str:
    """Change one inactive task graph node under the shared mutation fence."""
    current_revision = meta["task_revision"]
    if args.expected_revision != current_revision:
        raise RuntimeError(
            f"stale revision: expected {args.expected_revision}, current {current_revision}"
        )
    if meta.get("status") not in {"planned", "open", "blocked", "future"}:
        raise RuntimeError("dependency editing requires an inactive nonterminal task")
    if meta.get("owner") or meta.get("claim_expires"):
        raise RuntimeError("dependency editing requires an unowned task without a lease")
    require_no_execution(meta)
    require_no_retry(meta, current_time)
    reason = str(args.note)
    if not reason.strip() or len(reason) > 512 or any(ord(char) < 32 for char in reason):
        raise RuntimeError("dependency editing requires a bounded single-line reason")
    before = meta.get("depends_on", [])
    after = sorted(args.dependencies)
    if sorted(before) == after:
        raise RuntimeError("dependency edit does not change the graph")
    candidate = [
        (path, {**item, "depends_on": after} if item["id"] == meta["id"] else item, body)
        for path, item, body in tasks
    ]
    if errors := graph_errors(candidate):
        raise RuntimeError("invalid dependency graph: " + "; ".join(errors))
    meta["depends_on"] = after
    return f"Dependencies changed from {before} to {after}. Reason: {reason}"
