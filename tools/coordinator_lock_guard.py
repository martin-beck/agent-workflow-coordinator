# Copyright (C) Huawei Technologies Co., Ltd. 2026. All rights reserved.
# SPDX-License-Identifier: MIT
"""Ownership and inode validation for an acquired coordinator lock."""

import os
import threading
from collections.abc import Callable
from pathlib import Path


class CoordinatorLockGuard:
    """Retain the exact process, thread, descriptor, and lock-path identity."""

    def __init__(
        self,
        path: Path,
        fd: int,
        *,
        exclusive: bool,
        permit: object,
        expected_permit: object,
        lock_path: Callable[[], Path],
        error: type[RuntimeError],
    ) -> None:
        if permit is not expected_permit:
            raise TypeError("CoordinatorLockGuard construction is private")
        status = path.stat()
        self._fd = fd
        self._identity = (status.st_dev, status.st_ino)
        self._exclusive = exclusive
        self._owner_pid = os.getpid()
        self._owner_thread = threading.get_ident()
        self._path = path.resolve()
        self._active = True
        self._lock_path = lock_path
        self._error = error

    @property
    def path(self) -> Path:
        return self._path

    def assert_owned(self) -> None:
        if not self._active:
            raise self._error("coordinator lock guard is inactive")
        if not self._exclusive:
            raise self._error("coordinator lock guard is not exclusive")
        if self._owner_pid != os.getpid() or self._owner_thread != threading.get_ident():
            raise self._error("coordinator lock guard has a different owner")
        try:
            status = os.fstat(self._fd)
        except OSError as error:
            raise self._error("coordinator lock guard descriptor is unavailable") from error
        if (status.st_dev, status.st_ino) != self._identity:
            raise self._error("coordinator lock guard descriptor identity changed")
        current_path = self._lock_path().resolve()
        if self._path != current_path:
            raise self._error("coordinator lock guard path changed")
        try:
            path_status = current_path.stat()
        except OSError as error:
            raise self._error("coordinator lock guard path is unavailable") from error
        if (path_status.st_dev, path_status.st_ino) != self._identity:
            raise self._error("coordinator lock guard path identity changed")

    def _invalidate(self) -> None:
        self._active = False
