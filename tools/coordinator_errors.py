# Copyright (C) Huawei Technologies Co., Ltd. 2026. All rights reserved.
# SPDX-License-Identifier: MIT
"""Coordinator error classes shared by the command implementation."""

from pathlib import Path

PRIVATE_HEX_DIGITS = frozenset("0123456789abcdefABCDEF")
UUID_PRIVACY_EXEMPT = frozenset(
    {
        Path(".handoffctl.json"),
        Path("coordinator.binding.json"),
        Path("coordinator.backend.json"),
        Path("tools/handoffctl.py"),
    }
)


class SubprocessTimeoutError(RuntimeError):
    pass


class RepairRequiredCoordinatorError(RuntimeError):
    pass


class ReplicaDivergedError(RepairRequiredCoordinatorError):
    pass


class ExternalObservationError(RuntimeError):
    pass


class PostCommandReconcileError(RuntimeError):
    pass


class StorageCommittedError(RuntimeError):
    pass
