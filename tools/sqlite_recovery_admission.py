# Copyright (C) Huawei Technologies Co., Ltd. 2026. All rights reserved.
# SPDX-License-Identifier: MIT
"""Read-only admission of a quiescent SQLite recovery pair.

This module does not install a database or authorize replacement of a live
authority. Both inputs must already be immutable, independently verified
online-backup artifacts from the same quiescent checkpoint.
"""

from __future__ import annotations

import hashlib
import os
import sqlite3
import stat
from pathlib import Path
from typing import Any

from tools.rollback_control_store import SCHEMA_VERSION, SQLiteBarrierSessionStore
from tools.sqlite_backup import verify_backup


class RecoveryAdmissionError(RuntimeError):
    """The backup pair cannot safely be admitted for isolated recovery."""


def _identity(path: Path) -> tuple[int, int, int, int, int]:
    try:
        value = path.lstat()
    except OSError as error:
        raise RecoveryAdmissionError("backup artifact is unavailable") from error
    if not stat.S_ISREG(value.st_mode) or value.st_nlink != 1:
        raise RecoveryAdmissionError("backup artifact must be a singly linked regular file")
    return value.st_dev, value.st_ino, value.st_size, value.st_mtime_ns, value.st_ctime_ns


def _digest(path: Path) -> str:
    digest = hashlib.sha256()
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        with os.fdopen(descriptor, "rb") as source:
            for block in iter(lambda: source.read(1024 * 1024), b""):
                digest.update(block)
    except OSError as error:
        raise RecoveryAdmissionError("backup artifact cannot be hashed") from error
    return digest.hexdigest()


def _validate_control(connection: sqlite3.Connection, project_id: str) -> None:
    if connection.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
        raise RecoveryAdmissionError("control backup integrity check failed")
    if connection.execute("PRAGMA foreign_key_check").fetchall():
        raise RecoveryAdmissionError("control backup foreign-key check failed")
    metadata = dict(connection.execute("SELECT key,value FROM control_meta"))
    if metadata.get("project_id") != project_id:
        raise RecoveryAdmissionError("control backup project binding does not match")
    if metadata.get("schema_version") != str(SCHEMA_VERSION):
        raise RecoveryAdmissionError("control backup schema version does not match")
    session = SQLiteBarrierSessionStore.observe_connection(connection, project_id)
    if session is None or session.status != "released":
        raise RecoveryAdmissionError("control session is not uniquely released")
    if connection.execute(
        "SELECT 1 FROM barrier WHERE status != ? LIMIT 1", ("released",)
    ).fetchone():
        raise RecoveryAdmissionError("control backup has an unresolved barrier")
    queries = (
        "SELECT 1 FROM barrier_session_intent WHERE outcome IN (?, ?) LIMIT 1",
        "SELECT 1 FROM authority_effect_intent WHERE outcome IN (?, ?) LIMIT 1",
    )
    if any(connection.execute(query, ("prepared", "ambiguous")).fetchone() for query in queries):
        raise RecoveryAdmissionError("control backup has an unresolved intent")


def _read_control(path: Path, project_id: str) -> None:
    try:
        connection = sqlite3.connect(path.resolve().as_uri() + "?mode=ro&immutable=1", uri=True)
        try:
            _validate_control(connection, project_id)
        finally:
            connection.close()
    except (sqlite3.Error, ValueError, RuntimeError) as error:
        if isinstance(error, RecoveryAdmissionError):
            raise
        raise RecoveryAdmissionError("control backup schema is unavailable or invalid") from error


def admit_recovery_pair(
    authority: Path,
    authority_manifest: dict[str, Any],
    control: Path,
    control_sha256: str,
    binding: dict[str, Any],
) -> None:
    """Validate immutable artifacts without changing either backup or live state."""
    authority_before = _identity(authority)
    control_before = _identity(control)
    if authority_before[:2] == control_before[:2]:
        raise RecoveryAdmissionError("authority and control backups must be distinct")
    for path in (authority, control):
        if any(Path(str(path) + suffix).exists() for suffix in ("-wal", "-shm")):
            raise RecoveryAdmissionError("backup artifacts must not have SQLite sidecars")
    if len(control_sha256) != 64 or any(c not in "0123456789abcdef" for c in control_sha256):
        raise RecoveryAdmissionError("control backup digest must be lowercase SHA-256")
    verify_backup(authority, authority_manifest, binding)
    if _digest(control) != control_sha256:
        raise RecoveryAdmissionError("control backup digest does not match")
    _read_control(control, str(binding["project_id"]))
    if _identity(authority) != authority_before or _identity(control) != control_before:
        raise RecoveryAdmissionError("backup artifact changed during admission")


def backup_control(source: Path, destination: Path, project_id: str) -> str:
    """Copy a control database online while the caller holds its coordinator lock.

    The caller must additionally prove that authority writers and control-store
    transitions are quiescent for the entire paired backup operation.
    """
    if destination.exists() or destination.is_symlink():
        raise RecoveryAdmissionError("control backup destination already exists")
    source_identity = _identity(source)
    descriptor = os.open(destination, os.O_CREAT | os.O_EXCL | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    os.close(descriptor)
    try:
        with (
            sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True) as original,
            sqlite3.connect(destination) as copy,
        ):
            original.backup(copy, pages=64, sleep=0.05)
        _read_control(destination, project_id)
        if _identity(source) != source_identity:
            raise RecoveryAdmissionError("control source changed during backup")
        with destination.open("rb") as result:
            os.fsync(result.fileno())
        return _digest(destination)
    except Exception:
        destination.unlink(missing_ok=True)
        raise
