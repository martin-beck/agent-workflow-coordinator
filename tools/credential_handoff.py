# Copyright (C) Huawei Technologies Co., Ltd. 2026. All rights reserved.
# SPDX-License-Identifier: MIT
"""Process launch support for the ephemeral publication credential descriptor."""

from __future__ import annotations

import argparse
import json
import os
import signal
import subprocess
import tempfile
import threading
from contextlib import suppress

if __package__:
    from . import linked_git_projection
else:  # pragma: no cover - direct handoffctl execution
    import linked_git_projection  # type: ignore[import-not-found,no-redef]


def run_envelope_subprocess(
    command: list[str], timeout: float, args: argparse.Namespace
) -> subprocess.CompletedProcess[bytes]:
    """Launch a sandboxed command while preserving only explicitly admitted FDs."""
    credential_fd = getattr(args, "credential_fd", None)
    if credential_fd is not None and not hasattr(args, "_envelope_worktree_fd"):
        raise RuntimeError("credential handoff requires a bound worktree descriptor")
    if hasattr(args, "_envelope_worktree_fd"):
        pass_fds = [int(args._envelope_worktree_fd)]
        if credential_fd is not None:
            pass_fds.append(int(credential_fd))
        if getattr(args, "_envelope_linked_projection", False):
            with (
                linked_git_projection.publication_fence(
                    int(args._envelope_worktree_fd),
                    args._envelope_branch,
                    args._envelope_expected_head,
                ),
                tempfile.TemporaryDirectory(prefix=".handoff-git-parent-") as temporary,
            ):
                payload = json.loads(command[4])
                payload["specification"]["projection_parent"] = temporary
                payload["specification"]["coordinator_pid"] = os.getpid()
                scoped_command = list(command)
                scoped_command[4] = json.dumps(payload)
                process = subprocess.Popen(  # noqa: S603
                    scoped_command,
                    cwd=str(args._envelope_worktree),
                    stdin=subprocess.DEVNULL,
                    pass_fds=tuple(pass_fds),
                    start_new_session=True,
                )
                previous_term = None
                if threading.current_thread() is threading.main_thread():
                    previous_term = signal.getsignal(signal.SIGTERM)

                    def terminate(signum: int, _frame: object) -> None:
                        raise SystemExit(128 + signum)

                    signal.signal(signal.SIGTERM, terminate)
                try:
                    returncode = process.wait(timeout=timeout)
                except BaseException:
                    with suppress(ProcessLookupError):
                        os.killpg(process.pid, signal.SIGKILL)
                    process.wait()
                    raise
                finally:
                    if previous_term is not None:
                        signal.signal(signal.SIGTERM, previous_term)
                return subprocess.CompletedProcess(scoped_command, returncode)
        return subprocess.run(  # noqa: S603
            command,
            cwd=str(args._envelope_worktree),
            check=False,
            stdin=subprocess.DEVNULL,
            timeout=timeout,
            pass_fds=tuple(pass_fds),
        )
    return subprocess.run(  # noqa: S603
        command, check=False, stdin=subprocess.DEVNULL, timeout=timeout
    )
