# Copyright (C) Huawei Technologies Co., Ltd. 2026. All rights reserved.
# SPDX-License-Identifier: MIT
"""Audited correction of inactive legacy task acceptance."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import stat
from pathlib import Path
from typing import Any

from tools.task_spec import DEFAULT_EVIDENCE_POLICY, EVIDENCE_REF, done_admission_error

_DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
_ZERO = "sha256:" + "0" * 64


def short_title_errors(path: Path, task_id: str, value: object, privacy: Any) -> list[str]:
    if value is None:
        return []
    if (
        not isinstance(value, str)
        or not value.strip()
        or any(ord(char) < 32 or ord(char) == 127 for char in value)
    ):
        return [f"{task_id}: invalid short_title"]
    if len(value) > 120:
        return [f"{task_id}: short_title exceeds 120 characters"]
    if len(value.split()) > 4:
        return [f"{task_id}: short_title exceeds four words"]
    if privacy(path, value):
        return [f"{task_id}: privacy-unsafe short_title"]
    return []


def add_parser(commands: Any) -> None:
    item = commands.add_parser("repair-legacy-acceptance")
    item.add_argument("task")
    item.add_argument("--expected-revision", type=int, required=True)
    for field in (
        "old-acceptance-digest",
        "evidence-class",
        "evidence-ref",
        "evidence-digest",
        "reason",
    ):
        item.add_argument("--" + field, required=True)


def canonical_digest(value: Any) -> str:
    payload = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return "sha256:" + hashlib.sha256(payload.encode()).hexdigest()


def artifact_digest(root: Path, reference: str) -> str | None:
    """Read a bounded regular artifact through no-follow directory descriptors."""
    path = Path(reference)
    if (
        not EVIDENCE_REF.fullmatch(reference)
        or path.is_absolute()
        or any(part in {".", ".."} for part in path.parts)
    ):
        return None
    descriptors: list[int] = []
    try:
        current = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        descriptors.append(current)
        for part in path.parts[:-1]:
            current = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=current)
            descriptors.append(current)
        fd = os.open(path.parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=current)
        descriptors.append(fd)
        before = os.fstat(fd)
        if not stat.S_ISREG(before.st_mode) or before.st_size > 4 * 1024 * 1024:
            return None
        data = bytearray()
        while chunk := os.read(fd, 65536):
            data.extend(chunk)
            if len(data) > 4 * 1024 * 1024:
                return None
        after = os.fstat(fd)
        if (before.st_size, before.st_mtime_ns, before.st_ctime_ns) != (
            after.st_size,
            after.st_mtime_ns,
            after.st_ctime_ns,
        ):
            return None
        return "sha256:" + hashlib.sha256(data).hexdigest()
    except (OSError, ValueError, IndexError):
        return None
    finally:
        for fd in reversed(descriptors):
            os.close(fd)


def repair(  # noqa: C901
    core: dict[str, Any], args: argparse.Namespace, meta: dict[str, Any], policy: Any
) -> str:
    if args.expected_revision != meta.get("task_revision"):
        raise RuntimeError("stale task revision")
    if meta.get("status") != "done" or meta.get("owner") or meta.get("claim_expires"):
        raise RuntimeError("legacy acceptance repair requires a done, unowned task")
    core["require_no_execution_reservation"](meta)
    core["retry_circuit"].require_no_live_reservation(meta, core["now"]())
    if "evidence_ledger" in meta:
        raise RuntimeError("predicate-ledger acceptance requires its dedicated repair")
    old = meta.get("spec_acceptance")
    if not isinstance(old, dict) or canonical_digest(old) != args.old_acceptance_digest:
        raise RuntimeError("prior acceptance does not match supplied digest")
    if old.get("status") != "pass" or old.get("evidence_digest") != _ZERO:
        raise RuntimeError("legacy acceptance is not a placeholder pass")
    reason = str(args.reason)
    if not reason.strip() or len(reason) > 512 or any(ord(char) < 32 for char in reason):
        raise RuntimeError("repair reason must be bounded and single-line")
    digest = str(args.evidence_digest)
    if not _DIGEST.fullmatch(digest) or digest == _ZERO:
        raise RuntimeError("replacement evidence digest is invalid or a placeholder")
    if artifact_digest(core["ROOT"], args.evidence_ref) != digest:
        raise RuntimeError("replacement evidence is unavailable or digest does not match")
    if args.evidence_class not in (policy or DEFAULT_EVIDENCE_POLICY).classes:
        raise RuntimeError("replacement evidence class is unknown")
    replacement = dict(
        old,
        evidence_class=args.evidence_class,
        evidence_ref=args.evidence_ref,
        evidence_digest=digest,
    )
    candidate = dict(meta, spec_acceptance=replacement)
    if error := done_admission_error(core["ROOT"], candidate, policy):
        raise RuntimeError(error)
    history = meta.get("legacy_acceptance_repairs", [])
    if not isinstance(history, list) or len(history) >= 16:
        raise RuntimeError("legacy acceptance repair history is invalid or full")
    meta["legacy_acceptance_repairs"] = [
        *history,
        {"prior": old, "reason": reason, "prior_digest": args.old_acceptance_digest},
    ]
    meta["spec_acceptance"] = replacement
    return "Legacy acceptance repaired; previous acceptance retained. Reason: " + reason
