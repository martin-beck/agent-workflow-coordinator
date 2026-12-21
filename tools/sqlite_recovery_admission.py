# Copyright (C) Huawei Technologies Co., Ltd. 2026. All rights reserved.
# SPDX-License-Identifier: MIT
"""Read-only admission of a quiescent SQLite recovery pair.

This module does not install a database or authorize replacement of a live
authority. Both inputs must already be immutable, independently verified
online-backup artifacts from the same quiescent checkpoint.
"""

from __future__ import annotations

import ctypes
import errno
import hashlib
import json
import os
import shutil
import sqlite3
import stat
import tempfile
from pathlib import Path
from typing import Any

from tools.mutation_fence import MutationFence, provision, provision_control_binding
from tools.rollback_control_store import SCHEMA_VERSION, SQLiteBarrierSessionStore
from tools.sqlite_backup import backup_database, verify_backup
from tools.sqlite_wal_lifecycle import WALLifecycleStore


class RecoveryAdmissionError(RuntimeError):
    """The backup pair cannot safely be admitted for isolated recovery."""


def _publish_directory(parent: int, staging: str, destination: str) -> None:
    """Atomically publish a directory without replacing an existing target."""
    libc = ctypes.CDLL(None, use_errno=True)
    rename = getattr(libc, "renameat2", None)
    if rename is None:
        raise RecoveryAdmissionError("atomic no-replacement rename is unavailable")
    rename.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    rename.restype = ctypes.c_int
    result = rename(parent, os.fsencode(staging), parent, os.fsencode(destination), 1)
    if result:
        error = ctypes.get_errno()
        if error == errno.EEXIST:
            raise RecoveryAdmissionError("restore destination already exists")
        raise RecoveryAdmissionError(f"atomic recovery publication failed: errno {error}")
    os.fsync(parent)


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
        sidecars = (Path(str(path) + suffix) for suffix in ("-wal", "-shm"))
        if any(sidecar.exists() or sidecar.is_symlink() for sidecar in sidecars):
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
        original = sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True)
        try:
            copy = sqlite3.connect(destination)
            try:
                original.backup(copy, pages=64, sleep=0.05)
                copy.commit()
            finally:
                copy.close()
        finally:
            original.close()
        _read_control(destination, project_id)
        if _identity(source) != source_identity:
            raise RecoveryAdmissionError("control source changed during backup")
        with destination.open("rb") as result:
            os.fsync(result.fileno())
        return _digest(destination)
    except Exception:
        destination.unlink(missing_ok=True)
        raise


def backup_pair(root: Path, destination: Path) -> None:
    """Create a paired backup while holding common, control and authority locks.

    The private destination must not exist. An interrupted or failed operation
    leaves its directory in place without a manifest and cannot be reused.
    """
    from tools import handoffctl as core
    from tools.rollback_control_store import SQLiteRollbackControlStore

    if root.resolve() != core.ROOT.resolve() or Path.cwd().resolve() != root.resolve():
        raise RecoveryAdmissionError("paired backup must run from its bound state root")
    from tools.sqlite_backup import _safe_parent

    _safe_parent(destination, "paired backup")
    if destination.resolve().is_relative_to((root / ".runtime").resolve()):
        raise RecoveryAdmissionError("backup destination must be outside the live runtime")
    if destination.exists() or destination.is_symlink():
        raise RecoveryAdmissionError("backup destination already exists")
    destination.mkdir(mode=0o700)
    binding = core.project_binding()
    project_id = str(binding["project_id"])
    control = SQLiteRollbackControlStore(core.CONTROL_DATABASE, project_id, core.DATABASE)
    session = SQLiteBarrierSessionStore(control)
    fence = MutationFence(
        core.DATABASE,
        core.AUTHORITY_MARKER,
        core.AUTHORITY_LIFECYCLE,
        core.AUTHORITY_LOCK,
        core.CONTROL_DATABASE,
        core.CONTROL_BINDING,
        core.CONTROL_LOCK,
    )
    with core.locked() as guard, session.lock_owned_by_caller(guard), fence.locked():
        before = session.snapshot_owned_by_caller()
        if before.status != "released":
            raise RecoveryAdmissionError("paired backup requires a released control session")
        authority = backup_database(core.DATABASE, destination / "authority.sqlite3", binding)
        control_hash = backup_control(
            core.CONTROL_DATABASE, destination / "control.sqlite3", project_id
        )
        if session.snapshot_owned_by_caller() != before:
            raise RecoveryAdmissionError("control session changed during paired backup")
        admit_recovery_pair(
            destination / "authority.sqlite3",
            authority,
            destination / "control.sqlite3",
            control_hash,
            binding,
        )
        manifest = {
            "schema_version": 1,
            "project_id": project_id,
            "authority": authority,
            "control_sha256": control_hash,
        }
        descriptor = os.open(
            destination / "manifest.json", os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600
        )
        with os.fdopen(descriptor, "w", encoding="utf-8") as output:
            json.dump(manifest, output, sort_keys=True, separators=(",", ":"))
            output.write("\n")
            output.flush()
            os.fsync(output.fileno())
        directory = os.open(destination, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)


def restore_pair(bundle: Path, destination: Path, binding: dict[str, Any]) -> None:  # noqa: C901
    """Restore only into a new private directory; never replace an existing target.

    The returned directory is an offline runtime staging area, not an active
    coordinator checkout. Activation and recovery of claims require a separate
    operator-controlled process.
    """
    from tools.sqlite_backup import _safe_parent

    _safe_parent(destination, "recovery destination")
    _safe_parent(bundle / "manifest.json", "recovery bundle")
    if destination.exists() or destination.is_symlink():
        raise RecoveryAdmissionError("restore destination already exists")
    manifest_path = bundle / "manifest.json"
    if manifest_path.is_symlink() or not manifest_path.is_file():
        raise RecoveryAdmissionError("paired backup manifest is unavailable")
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise RecoveryAdmissionError("paired backup manifest is invalid") from error
    if (
        not isinstance(manifest, dict)
        or set(manifest) != {"schema_version", "project_id", "authority", "control_sha256"}
        or manifest["schema_version"] != 1
        or manifest["project_id"] != binding.get("project_id")
        or not isinstance(manifest["authority"], dict)
        or not isinstance(manifest["control_sha256"], str)
    ):
        raise RecoveryAdmissionError("paired backup manifest does not match project binding")
    authority_source = bundle / "authority.sqlite3"
    control_source = bundle / "control.sqlite3"
    admit_recovery_pair(
        authority_source, manifest["authority"], control_source, manifest["control_sha256"], binding
    )
    parent_status = destination.parent.stat(follow_symlinks=False)
    if not stat.S_ISDIR(parent_status.st_mode):
        raise RecoveryAdmissionError("restore destination parent must be a directory")
    staging = Path(tempfile.mkdtemp(prefix=".recovery-", dir=destination.parent))
    staging_status = staging.stat(follow_symlinks=False)
    incomplete = staging / ".recovery-incomplete"
    marker = os.open(incomplete, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
    os.fsync(marker)
    os.close(marker)
    directory = os.open(staging, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    os.fsync(directory)
    os.close(directory)
    authority = staging / "coordinator.sqlite3"
    control = staging / "coordinator.control.sqlite3"
    for source, target in ((authority_source, authority), (control_source, control)):
        descriptor = os.open(target, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
        with source.open("rb") as incoming, os.fdopen(descriptor, "wb") as outgoing:
            shutil.copyfileobj(incoming, outgoing, 1024 * 1024)
            outgoing.flush()
            os.fsync(outgoing.fileno())
    admit_recovery_pair(
        authority, manifest["authority"], control, manifest["control_sha256"], binding
    )
    project_id = str(binding["project_id"])
    authority_lock = staging / "coordinator.authority.lock"
    control_lock = staging / ".coordinator.control.sqlite3.lock"
    provision(
        authority,
        staging / "coordinator.authority-marker.json",
        staging / "coordinator.authority-lifecycle.json",
        authority_lock,
        project_id,
    )
    WALLifecycleStore(
        staging / ".coordinator.control.sqlite3.lifecycle.json",
        project_id,
        (control.stat().st_dev, control.stat().st_ino),
        (authority.stat().st_dev, authority.stat().st_ino),
    ).initialize()
    provision_control_binding(
        control, staging / "coordinator.control-binding.json", control_lock, project_id
    )
    directory = os.open(staging, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)
    parent = os.open(destination.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    directory = os.open(staging, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        current_parent = os.fstat(parent)
        if (parent_status.st_dev, parent_status.st_ino) != (
            current_parent.st_dev,
            current_parent.st_ino,
        ):
            raise RecoveryAdmissionError("restore destination parent changed during staging")
        descriptor_status = os.fstat(directory)
        if (staging_status.st_dev, staging_status.st_ino) != (
            descriptor_status.st_dev,
            descriptor_status.st_ino,
        ):
            raise RecoveryAdmissionError("restore staging directory changed during provisioning")
        entry_status = os.stat(staging.name, dir_fd=parent, follow_symlinks=False)
        if (entry_status.st_dev, entry_status.st_ino) != (
            descriptor_status.st_dev,
            descriptor_status.st_ino,
        ):
            raise RecoveryAdmissionError("restore staging directory changed before publication")
        # Completion is persisted before publication: an absent marker after a
        # crash can only name a fully synced staging directory.
        os.unlink(".recovery-incomplete", dir_fd=directory)
        os.fsync(directory)
        _publish_directory(parent, staging.name, destination.name)
    finally:
        os.close(directory)
        os.close(parent)
