# Copyright (C) Huawei Technologies Co., Ltd. 2026. All rights reserved.
# SPDX-License-Identifier: MIT
"""Shared path validation helpers for coordinator operations."""

import re
from pathlib import Path


def inside(candidate: Path, root: Path) -> bool:
    """Return whether the resolved candidate is within the resolved root."""
    candidate = candidate.resolve()
    root = root.resolve()
    return candidate == root or root in candidate.parents


def repository_slug(value: object) -> str:
    """Normalize and validate a GitHub repository identity."""
    text = str(value or "").strip().removesuffix(".git")
    if "://" in text:
        text = text.split("://", 1)[1].split("/", 1)[-1]
    elif text.startswith("git@") and ":" in text:
        text = text.split(":", 1)[1]
    text = text.strip("/")
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", text):
        raise RuntimeError(f"invalid GitHub repository identity: {value}")
    return text.lower()
