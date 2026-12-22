# Copyright (C) Huawei Technologies Co., Ltd. 2026. All rights reserved.
# SPDX-License-Identifier: MIT
"""Process launch support for the ephemeral publication credential descriptor."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import signal
import subprocess
import tempfile
import threading
import time
from contextlib import suppress
from types import FrameType

if __package__:
    from . import linked_git_projection
else:  # pragma: no cover - direct handoffctl execution
    import linked_git_projection  # type: ignore[import-not-found,no-redef]


def run_envelope_subprocess(  # noqa: C901 -- fence ownership spans cleanup.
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
            with linked_git_projection.publication_fence(
                int(args._envelope_worktree_fd),
                args._envelope_branch,
                args._envelope_expected_head,
            ):
                temporary = tempfile.mkdtemp(prefix=".handoff-git-parent-")
                completion_read = completion_write = -1
                try:
                    completion_read, completion_write = os.pipe()
                    payload = json.loads(command[4])
                    payload["specification"]["projection_parent"] = temporary
                    payload["specification"]["coordinator_pid"] = os.getpid()
                    payload["specification"]["completion_fd"] = completion_write
                    scoped_command = list(command)
                    scoped_command[4] = json.dumps(payload)
                    result = _run_linked_helper(
                        scoped_command, timeout, args, (*pass_fds, completion_write)
                    )
                    os.close(completion_write)
                    completion_write = -1
                    os.set_blocking(completion_read, False)
                    try:
                        acknowledged = os.read(completion_read, 2) == b"C"
                    except BlockingIOError:
                        acknowledged = False
                    if (
                        not acknowledged
                        or result.returncode == linked_git_projection.REAP_UNCONFIRMED_EXIT
                    ):
                        raise linked_git_projection.ReapUnconfirmedError(
                            "linked publication child termination is unconfirmed; "
                            "preserve locks and projection and inspect running processes"
                        )
                except linked_git_projection.ReapUnconfirmedError:
                    raise
                except BaseException:
                    with suppress(FileNotFoundError):
                        shutil.rmtree(temporary)
                    raise
                finally:
                    if completion_read >= 0:
                        os.close(completion_read)
                    if completion_write >= 0:
                        os.close(completion_write)
                with suppress(FileNotFoundError):
                    shutil.rmtree(temporary)
                return result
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


def _run_linked_helper(  # noqa: C901 -- signal ownership must surround the entire spawn.
    command: list[str], timeout: float, args: argparse.Namespace, pass_fds: tuple[int, ...]
) -> subprocess.CompletedProcess[bytes]:
    """Own the helper before delivering a pending catchable interruption."""
    if threading.current_thread() is not threading.main_thread():
        raise RuntimeError("linked publication must run on the coordinator main thread")
    interrupted: int | None = None
    process: subprocess.Popen[bytes] | None = None

    def defer(signum: int, _frame: FrameType | None) -> None:
        nonlocal interrupted
        interrupted = signum

    previous_int = signal.getsignal(signal.SIGINT)
    previous_term = signal.getsignal(signal.SIGTERM)
    original_timeout = timeout
    completed = False
    retain_fence = False
    signal.signal(signal.SIGINT, defer)
    try:
        signal.signal(signal.SIGTERM, defer)
        try:
            deadline = time.monotonic() + timeout
            process = subprocess.Popen(  # noqa: S603
                command,
                cwd=str(args._envelope_worktree),
                stdin=subprocess.DEVNULL,
                pass_fds=pass_fds,
                start_new_session=True,
            )
            if interrupted is not None:
                raise RuntimeError(f"linked publication interrupted by signal {interrupted}")
            while True:
                try:
                    returncode = process.wait(timeout=max(0, min(deadline - time.monotonic(), 0.1)))
                    break
                except subprocess.TimeoutExpired:
                    if interrupted is not None:
                        raise RuntimeError(
                            f"linked publication interrupted by signal {interrupted}"
                        ) from None
                    if time.monotonic() >= deadline:
                        raise subprocess.TimeoutExpired(command, original_timeout) from None
            if interrupted is not None:
                raise RuntimeError(f"linked publication interrupted by signal {interrupted}")
            completed = True
            return subprocess.CompletedProcess(command, returncode)
        except BaseException:
            if process is not None and not completed:
                retain_fence = True
                # wait() and signaling the numeric process group must not race.
                # Observe without reaping: an exited helper keeps its PID pinned
                # until wait(), while a live child pins it until killpg().
                try:
                    if process.returncode is None:
                        observed = os.waitid(
                            os.P_PID, process.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT
                        )
                        if observed is None:
                            with suppress(ProcessLookupError):
                                os.killpg(process.pid, signal.SIGKILL)
                        process.wait(timeout=5)
                except (OSError, subprocess.TimeoutExpired) as error:
                    raise linked_git_projection.ReapUnconfirmedError(
                        "linked publication helper termination is unconfirmed; "
                        "preserve locks and projection and inspect running processes"
                    ) from error
                raise linked_git_projection.ReapUnconfirmedError(
                    "linked publication interrupted; sandbox descendant termination "
                    "is unconfirmed; preserve locks and projection and inspect running processes"
                ) from None
            raise
        finally:
            if not retain_fence:
                signal.signal(signal.SIGTERM, previous_term)
    finally:
        if not retain_fence:
            signal.signal(signal.SIGINT, previous_int)
