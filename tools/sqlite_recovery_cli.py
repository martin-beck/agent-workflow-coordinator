# Copyright (C) Huawei Technologies Co., Ltd. 2026. All rights reserved.
# SPDX-License-Identifier: MIT
"""Command integration for isolated, operator-controlled SQLite recovery."""

from __future__ import annotations

import argparse
from pathlib import Path
from types import ModuleType
from typing import Any


def require_complete(runtime: Path) -> None:
    marker = runtime / ".recovery-incomplete"
    if marker.exists() or marker.is_symlink():
        raise RuntimeError("SQLite recovery is incomplete; preserve staging and recover explicitly")


def add_parsers(commands: Any) -> None:
    commands.add_parser("backup-sqlite").add_argument("destination", type=Path)
    commands.add_parser("restore-sqlite").add_argument("bundle", type=Path)


def backup(core: ModuleType, args: argparse.Namespace) -> None:
    from tools.sqlite_recovery_admission import backup_pair

    if core.backend_selection()["backend"] != "sqlite":
        raise RuntimeError("paired backup requires the SQLite backend")
    backup_pair(core.ROOT, args.destination.absolute())
    print("Paired SQLite backup created; preserve it as trusted private data")


def restore(core: ModuleType, args: argparse.Namespace) -> None:
    from tools.sqlite_recovery_admission import restore_pair

    if Path.cwd().resolve() != core.ROOT.resolve():
        raise RuntimeError("restore must run from the isolated state repository root")
    binding = core.project_binding()
    selection = core.backend_selection()
    if selection["backend"] != "sqlite" or selection.get("project_id") != binding["project_id"]:
        raise RuntimeError("restore requires the matching SQLite backend selector")
    if core.project_settings()["project_id"] != binding["project_id"]:
        raise RuntimeError("restore project profile does not match the binding")
    top = Path(
        core.run(["git", "-C", str(core.ROOT), "rev-parse", "--show-toplevel"]).stdout.strip()
    )
    dot_git = core.ROOT / ".git"
    if top.resolve() != core.ROOT.resolve() or dot_git.is_symlink() or not dot_git.is_dir():
        raise RuntimeError("restore requires a standalone state checkout")
    if core.git_repository_slug(core.ROOT) != core.repository_slug(binding["state_repository"]):
        raise RuntimeError("restore state origin does not match the project binding")
    restore_pair(args.bundle.absolute(), core.RUNTIME, binding)
    print("SQLite restored into the isolated checkout; run doctor before further use")
