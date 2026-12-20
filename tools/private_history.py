# Copyright (C) Huawei Technologies Co., Ltd. 2026. All rights reserved.
# SPDX-License-Identifier: MIT
"""Bounded private-history admission and recovery dispatch."""

from __future__ import annotations

import argparse
import json
import re
from collections import Counter
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from tools.sqlite_storage import (
    private_history_candidates,
    private_history_offsets,
    redact_private_history_entry,
    validate_history_boundary,
    validate_private_history_target,
)


def introduced_text_errors(core: Any, relative: Path, previous: str, current: str) -> list[str]:
    errors = []
    for regex, label in core.PRIVATE:
        if core.privacy_pattern_applies(relative, label):
            old = Counter(match.group(0) for match in regex.finditer(previous))
            new = Counter(match.group(0) for match in regex.finditer(current))
            if new - old:
                errors.append(f"{relative}: newly introduced {label}")
    if len(current.encode()) > 200000 >= len(previous.encode()):
        errors.append(f"{relative}: state file exceeds 200 KiB")
    return errors


def introduced_content_errors(core: Any, before: dict[Path, str | None]) -> list[str]:
    core = SimpleNamespace(**core)
    errors = []
    for path, previous in before.items():
        if path.exists():
            relative = path.relative_to(core.ROOT)
            current = path.read_text()
            old = previous or ""
            if path.stat().st_size > 200000 >= len(old.encode()):
                errors.append(f"{relative}: state file exceeds 200 KiB")
            if current != old:
                errors.extend(introduced_text_errors(core, relative, old, current))
    return errors


def privacy_metadata_text(value: object) -> str:
    if isinstance(value, str):
        return value + "\n"
    if isinstance(value, dict):
        return "".join(
            privacy_metadata_text(key) + privacy_metadata_text(item) for key, item in value.items()
        )
    if isinstance(value, (list, tuple)):
        return "".join(privacy_metadata_text(item) for item in value)
    return ""


def metadata_strings(value: object) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        return [
            part
            for key, item in value.items()
            for part in (*metadata_strings(key), *metadata_strings(item))
        ]
    if isinstance(value, (list, tuple)):
        return [part for item in value for part in metadata_strings(item)]
    return []


def note_errors(core: Any, relative: Path, previous: str, current: str, note: str) -> list[str]:
    core = SimpleNamespace(**core)
    result = introduced_text_errors(core, relative, previous, current)
    result.extend(core.private_text_errors(relative, note))
    if result:
        raise RuntimeError("transition validation failed:\n" + "\n".join(result))
    return result


def sqlite_candidate(
    core: Any, relative: Path, meta: Any, validated: Any, body: str, note: str, at: str
) -> str:
    core = SimpleNamespace(**core)
    candidate: str = core._transition_note(body, note, at)
    previous = privacy_metadata_text(meta) + body
    current = privacy_metadata_text(validated) + candidate
    note_errors(vars(core), relative, previous, current, note)
    new_values = Counter(metadata_strings(validated)) - Counter(metadata_strings(meta))
    for value in new_values:
        errors = core.private_text_errors(relative, value)
        if errors:
            raise RuntimeError("transition validation failed:\n" + "\n".join(errors))
    return candidate


def inspect(core: Any, args: argparse.Namespace) -> None:
    core = SimpleNamespace(**core)
    path, meta, body = core.locate(args.task)
    print(
        json.dumps(
            {
                "task": args.task,
                "revision": meta["task_revision"],
                "entries": private_history_candidates(
                    body,
                    lambda value: bool(
                        core.private_text_errors(path.relative_to(core.ROOT), value)
                    ),
                ),
                "candidate_offsets": private_history_offsets(
                    body,
                    lambda value: bool(
                        core.private_text_errors(path.relative_to(core.ROOT), value)
                    ),
                ),
            },
            sort_keys=True,
        )
    )


def add_parsers(commands: Any) -> None:
    item = commands.add_parser("repair-private-history")
    item.add_argument("task")
    item.add_argument("--expected-revision", type=int, required=True)
    item.add_argument("--entry-sha256", required=True)
    item.add_argument("--history-start", type=int, required=True)
    commands.add_parser("inspect-private-history").add_argument("task")


def dispatch(core: Any, args: argparse.Namespace) -> bool:
    if args.cmd == "repair-private-history":
        repair(core, args)
    elif args.cmd == "inspect-private-history":
        inspect(core, args)
    else:
        return False
    return True


def repair(core: Any, args: argparse.Namespace) -> None:
    core = SimpleNamespace(**core)
    if not re.fullmatch(r"[0-9a-f]{64}", args.entry_sha256):
        raise RuntimeError("entry digest must be a lowercase SHA-256 digest")
    with core.task_execution_locked(args.task, exclusive=True, phase="private_history_repair"):
        if core.backend_selection()["backend"] == "sqlite":
            backend = core.mutating_sqlite_backend()
            policy = core.policy_snapshot(None)
            backend.repair_private_history(
                args.task,
                args.expected_revision,
                args.entry_sha256,
                core.now(),
                lambda path, text: bool(
                    core.private_text_errors(path.relative_to(core.ROOT), text)
                ),
                args.history_start,
            )
            try:
                core.export_sqlite_projections(policy)
            except Exception as error:
                raise core.StorageCommittedError(
                    f"SQLITE_COMMITTED_EXPORT_FAILED: task={args.task}; "
                    f"revision={args.expected_revision + 1}; {error}"
                ) from error
            return
        with core.locked(phase="private_history_repair"):
            if core.backend_selection()["backend"] != "git":
                raise RuntimeError("BACKEND_CHANGED: retry using the selected backend")
            core.sync_replica_before_write()
            path, meta, body = core.locate(args.task)
            validate_private_history_target(meta, args.expected_revision)
            validate_history_boundary(body, args.entry_sha256, args.history_start)
            replacement, _original = redact_private_history_entry(
                body,
                args.entry_sha256,
                lambda text: bool(core.private_text_errors(path.relative_to(core.ROOT), text)),
            )
            before: dict[Path, str | None] = {path: path.read_text()}
            before.update(
                {p: p.read_text() if p.exists() else None for p in core.generated_paths()}
            )
            meta["task_revision"] += 1
            meta["updated_at"] = core.now()
            replacement = core._transition_note(
                replacement,
                f"Private history entry redacted; sha256={args.entry_sha256}.",
                str(meta["updated_at"]),
            )
            core.persist_git_mutation(
                args,
                "repair-private-history",
                None,
                path,
                meta,
                replacement,
                before,
                core.policy_snapshot(None),
                None,
                None,
            )
