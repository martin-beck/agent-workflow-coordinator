# Copyright (C) Huawei Technologies Co., Ltd. 2026. All rights reserved.
# SPDX-License-Identifier: MIT
"""Privacy and malformed-input tests for linked-worktree projections."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import signal
import subprocess
import sys
import time
import unittest
from collections.abc import Iterator
from contextlib import suppress
from pathlib import Path
from tempfile import TemporaryDirectory, gettempdir
from typing import cast
from unittest.mock import patch

from tools.linked_git_projection import (
    _origin,
    _projection_command,
    _validate_config,
    build_projection,
    linked_metadata,
    publication_fence,
)


class OriginTests(unittest.TestCase):
    def setUp(self) -> None:
        old_int, old_term = signal.getsignal(signal.SIGINT), signal.getsignal(signal.SIGTERM)
        self.addCleanup(signal.signal, signal.SIGINT, old_int)
        self.addCleanup(signal.signal, signal.SIGTERM, old_term)

    def test_child_spawn_defers_termination_until_owned(self) -> None:
        from tools import linked_git_projection

        for interrupted_by in (signal.SIGINT, signal.SIGTERM):
            with self.subTest(signal=interrupted_by):
                child = unittest.mock.Mock()
                child.poll.return_value = None
                events: list[str] = []

                def spawn(
                    *_args: object,
                    recorded: list[str] = events,
                    signum: int = interrupted_by,
                    result: object = child,
                    **_kwargs: object,
                ) -> object:
                    recorded.append("spawn")
                    os.kill(os.getpid(), signum)
                    return result

                child.kill.side_effect = lambda recorded=events: recorded.append("kill")
                child.wait.side_effect = lambda recorded=events, **_kwargs: recorded.append("reap")
                with (
                    patch("tools.linked_git_projection.subprocess.Popen", side_effect=spawn),
                    self.assertRaises(SystemExit),
                    linked_git_projection.owned_child(["fixture"]),
                ):
                    self.fail("interrupted child must not execute")
                self.assertEqual(["spawn", "kill", "reap"], events)

    def test_child_reap_timeout_is_explicit(self) -> None:
        from tools import linked_git_projection

        child = unittest.mock.Mock()
        child.poll.return_value = None
        child.wait.side_effect = subprocess.TimeoutExpired("fixture", 5)
        old_int, old_term = signal.getsignal(signal.SIGINT), signal.getsignal(signal.SIGTERM)
        try:
            with (
                patch("tools.linked_git_projection.subprocess.Popen", return_value=child),
                self.assertRaisesRegex(linked_git_projection.ReapUnconfirmedError, "unconfirmed"),
                linked_git_projection.owned_child(["fixture"]),
            ):
                pass
        finally:
            signal.signal(signal.SIGINT, old_int)
            signal.signal(signal.SIGTERM, old_term)
        child.kill.assert_called_once()
        child.wait.assert_called_once_with(timeout=5)

    def test_repeated_signal_does_not_mask_unconfirmed_reap(self) -> None:
        from tools import linked_git_projection

        child = unittest.mock.Mock()
        child.poll.return_value = None
        armed = False
        real_signal = signal.signal
        original = signal.getsignal(signal.SIGTERM)
        original_int = signal.getsignal(signal.SIGINT)

        def terminate(signum: int, _frame: object) -> None:
            raise SystemExit(128 + signum)

        def failed_wait(**_kwargs: object) -> None:
            nonlocal armed
            armed = True
            raise subprocess.TimeoutExpired("fixture", 5)

        def restore(signum: int, handler: object) -> object:
            nonlocal armed
            if armed and signum == signal.SIGTERM and handler is terminate:
                armed = False
                os.kill(os.getpid(), signal.SIGTERM)
            return real_signal(signum, handler)  # type: ignore[arg-type]

        child.wait.side_effect = failed_wait
        real_signal(signal.SIGTERM, terminate)
        try:
            with (
                patch("tools.linked_git_projection.subprocess.Popen", return_value=child),
                patch("signal.signal", side_effect=restore),
                self.assertRaises(linked_git_projection.ReapUnconfirmedError),
                linked_git_projection.owned_child(["fixture"]),
            ):
                pass
        finally:
            real_signal(signal.SIGTERM, original)
            real_signal(signal.SIGINT, original_int)
        self.assertTrue(armed, "unsafe signal handlers must not be restored on uncertain cleanup")

    def test_signal_during_child_poll_does_not_skip_reaping(self) -> None:
        from tools import linked_git_projection

        child = unittest.mock.Mock()

        def poll() -> None:
            os.kill(os.getpid(), signal.SIGTERM)

        child.poll.side_effect = poll
        with (
            patch("tools.linked_git_projection.subprocess.Popen", return_value=child),
            self.assertRaises(SystemExit),
            linked_git_projection.owned_child(["fixture"]),
        ):
            pass
        child.kill.assert_called_once()
        child.wait.assert_called_once_with(timeout=5)

    def test_interrupted_sandbox_child_requires_descendant_recovery(self) -> None:
        from tools import linked_git_projection

        child = unittest.mock.Mock()
        child.poll.return_value = None
        old_int, old_term = signal.getsignal(signal.SIGINT), signal.getsignal(signal.SIGTERM)
        try:
            with (
                patch("tools.linked_git_projection.subprocess.Popen", return_value=child),
                self.assertRaisesRegex(linked_git_projection.ReapUnconfirmedError, "descendant"),
                linked_git_projection.owned_child(["fixture"], unconfirmed_descendants=True),
            ):
                raise SystemExit(143)
        finally:
            signal.signal(signal.SIGINT, old_int)
            signal.signal(signal.SIGTERM, old_term)
        child.kill.assert_called_once()
        child.wait.assert_called_once_with(timeout=5)

    def test_coordinator_binding_rejects_invalid_and_dead_parent(self) -> None:
        from tools import execution_envelope

        for invalid in (None, True, 0, 1, "123"):
            with self.subTest(value=invalid), self.assertRaisesRegex(RuntimeError, "identity"):
                execution_envelope._bind_coordinator_lifetime(invalid)
        libc = unittest.mock.Mock()
        libc.prctl.return_value = -1
        with (
            patch("tools.execution_envelope.signal.signal"),
            patch("tools.execution_envelope.ctypes.CDLL", return_value=libc),
            self.assertRaisesRegex(RuntimeError, "cannot bind"),
        ):
            execution_envelope._bind_coordinator_lifetime(123)
        libc.prctl.return_value = 0
        with (
            patch("tools.execution_envelope.signal.signal"),
            patch("tools.execution_envelope.ctypes.CDLL", return_value=libc),
            patch("tools.execution_envelope.os.getppid", return_value=456),
            self.assertRaisesRegex(RuntimeError, "coordinator exited"),
        ):
            execution_envelope._bind_coordinator_lifetime(123)

    def test_linked_launcher_reaps_on_timeout_and_interruption(self) -> None:
        from tools import credential_handoff, linked_git_projection

        with TemporaryDirectory() as temporary:
            base = Path(temporary)
            descriptor = os.open(base, os.O_RDONLY | os.O_DIRECTORY)
            args = argparse.Namespace(
                _envelope_worktree_fd=descriptor,
                _envelope_worktree=base,
                _envelope_linked_projection=True,
                _envelope_branch="selected",
                _envelope_expected_head="0" * 40,
            )
            command = ["python", "-c", "pass", "root", json.dumps({"specification": {}})]
            try:
                for failure in (subprocess.TimeoutExpired(command, 1), KeyboardInterrupt()):
                    with self.subTest(failure=type(failure).__name__):
                        child = unittest.mock.Mock(pid=1234)
                        child.returncode = None
                        child.wait.side_effect = [failure, -9]
                        with (
                            patch("tools.linked_git_projection.publication_fence"),
                            patch("tools.credential_handoff.subprocess.Popen", return_value=child),
                            patch("tools.credential_handoff.os.killpg") as kill,
                            patch("tools.credential_handoff.os.waitid", return_value=None),
                            patch("tools.credential_handoff.time.monotonic", side_effect=[0, 0, 2]),
                            self.assertRaises(linked_git_projection.ReapUnconfirmedError),
                        ):
                            credential_handoff.run_envelope_subprocess(command, 1, args)
                        kill.assert_called_once_with(1234, signal.SIGKILL)
                        self.assertEqual(2, child.wait.call_count)
                child = unittest.mock.Mock(pid=1234)
                child.wait.return_value = 0

                def complete(*_args: object, **kwargs: object) -> object:
                    os.write(cast(tuple[int, ...], kwargs["pass_fds"])[-1], b"C")
                    return child

                with (
                    patch("tools.linked_git_projection.publication_fence"),
                    patch("tools.credential_handoff.subprocess.Popen", side_effect=complete),
                ):
                    result = credential_handoff.run_envelope_subprocess(command, 1, args)
                self.assertEqual(0, result.returncode)
            finally:
                os.close(descriptor)

    def test_interruption_during_spawn_reaps_before_fence_release(self) -> None:
        from contextlib import contextmanager

        from tools import credential_handoff

        for interrupted_by in (signal.SIGINT, signal.SIGTERM):
            with self.subTest(signal=interrupted_by), TemporaryDirectory() as temporary:
                base = Path(temporary)
                descriptor = os.open(base, os.O_RDONLY | os.O_DIRECTORY)
                args = argparse.Namespace(
                    _envelope_worktree_fd=descriptor,
                    _envelope_worktree=base,
                    _envelope_linked_projection=True,
                    _envelope_branch="selected",
                    _envelope_expected_head="0" * 40,
                )
                command = ["python", "-c", "pass", "root", json.dumps({"specification": {}})]
                child = unittest.mock.Mock(pid=1234)
                events: list[str] = []
                child.returncode = None

                @contextmanager
                def fence(*_args: object, recorded: list[str] = events) -> Iterator[None]:
                    try:
                        yield
                    finally:
                        recorded.append("unlock")

                def spawn(
                    *_args: object,
                    recorded: list[str] = events,
                    signum: int = interrupted_by,
                    result: object = child,
                    **_kwargs: object,
                ) -> object:
                    recorded.append("spawn")
                    os.kill(os.getpid(), signum)
                    return result

                child.wait.side_effect = lambda **_kwargs: events.append("reap")  # noqa: B023
                try:
                    with (
                        patch("tools.linked_git_projection.publication_fence", fence),
                        patch("tools.credential_handoff.subprocess.Popen", side_effect=spawn),
                        patch("tools.credential_handoff.os.waitid", return_value=None),
                        patch(
                            "tools.credential_handoff.os.killpg",
                            side_effect=lambda *_, recorded=events: recorded.append("kill"),
                        ),
                        self.assertRaisesRegex(RuntimeError, "termination is unconfirmed"),
                    ):
                        credential_handoff.run_envelope_subprocess(command, 1, args)
                    self.assertEqual(["spawn", "kill", "reap", "unlock"], events)
                finally:
                    os.close(descriptor)

    def test_interruption_after_wait_never_signals_reused_process_group(self) -> None:
        from tools import credential_handoff, linked_git_projection

        child = unittest.mock.Mock(pid=1234)
        child.returncode = None

        def reaped(**_kwargs: object) -> int:
            child.returncode = 0
            os.kill(os.getpid(), signal.SIGTERM)
            return 0

        child.wait.side_effect = reaped
        old_int, old_term = signal.getsignal(signal.SIGINT), signal.getsignal(signal.SIGTERM)
        try:
            with (
                patch("tools.credential_handoff.subprocess.Popen", return_value=child),
                patch("tools.credential_handoff.os.killpg") as kill,
                patch("tools.credential_handoff.os.waitid") as observe,
                self.assertRaises(linked_git_projection.ReapUnconfirmedError),
            ):
                credential_handoff._run_linked_helper(
                    ["fixture"], 10, argparse.Namespace(_envelope_worktree="."), ()
                )
        finally:
            signal.signal(signal.SIGINT, old_int)
            signal.signal(signal.SIGTERM, old_term)
        kill.assert_not_called()
        observe.assert_not_called()

    @unittest.skipUnless(sys.platform == "linux", "requires Linux signals")
    def test_coordinator_interruptions_reap_helper_before_unlocking(self) -> None:
        from tools import credential_handoff

        for interrupted_by in (signal.SIGINT, signal.SIGTERM):
            with self.subTest(signal=interrupted_by), TemporaryDirectory() as temporary:
                base = Path(temporary)
                ready, late = base / "ready", base / "late"
                script = (
                    "import pathlib,sys,time; pathlib.Path(sys.argv[1]).touch(); "
                    "time.sleep(3); pathlib.Path(sys.argv[2]).touch()"
                )
                command = [
                    sys.executable,
                    "-c",
                    script,
                    str(ready),
                    json.dumps({"specification": {}}),
                    str(late),
                ]
                # The launcher contract keeps the payload in argv[4].
                script = script.replace("sys.argv[2]", "sys.argv[3]")
                command[2] = script
                descriptor = os.open(base, os.O_RDONLY | os.O_DIRECTORY)
                args = argparse.Namespace(
                    _envelope_worktree_fd=descriptor,
                    _envelope_worktree=base,
                    _envelope_linked_projection=True,
                    _envelope_branch="selected",
                    _envelope_expected_head="0" * 40,
                )
                try:
                    with patch("tools.linked_git_projection.publication_fence"):
                        child = os.fork()
                        if child == 0:
                            try:
                                credential_handoff.run_envelope_subprocess(command, 30, args)
                            except (KeyboardInterrupt, SystemExit, RuntimeError):
                                os._exit(0)
                            os._exit(1)
                        try:
                            deadline = time.monotonic() + 10
                            while not ready.exists() and time.monotonic() < deadline:
                                time.sleep(0.05)
                            self.assertTrue(ready.exists(), "publication helper did not start")
                            os.kill(child, interrupted_by)
                            _, status = os.waitpid(child, 0)
                            self.assertEqual(0, os.waitstatus_to_exitcode(status))
                            time.sleep(4)
                            self.assertFalse(late.exists())
                        finally:
                            with suppress(ProcessLookupError, ChildProcessError):
                                os.kill(child, signal.SIGKILL)
                                os.waitpid(child, 0)
                finally:
                    os.close(descriptor)

    def test_interrupted_projection_command_reaps_child(self) -> None:
        with TemporaryDirectory() as temporary:
            marker = Path(temporary) / "late"
            command = [
                sys.executable,
                "-c",
                "import pathlib,sys,time; time.sleep(2); pathlib.Path(sys.argv[1]).touch()",
                str(marker),
            ]
            with self.assertRaises(subprocess.TimeoutExpired):
                _projection_command(command, timeout=0.1)
            self.assertFalse(marker.exists())

    def test_failed_projection_command_reports_nonzero_status(self) -> None:
        with self.assertRaises(subprocess.CalledProcessError):
            _projection_command([sys.executable, "-c", "raise SystemExit(2)"], timeout=10)

    @unittest.skipUnless(sys.platform == "linux", "requires Linux parent-death signals")
    def test_coordinator_death_stops_projection_child_and_cleans_data(self) -> None:
        with TemporaryDirectory() as temporary:
            base = Path(temporary)
            projection = base / ".handoff-git-parent-fixture"
            projection.mkdir()
            ready = base / "ready"
            marker = base / "late"
            source = (
                "import os,subprocess,sys\n"
                "parent=os.getpid()\n"
                "code='\\n'.join([\n"
                " 'import pathlib,sys',\n"
                " 'from tools.execution_envelope import _bind_coordinator_lifetime',\n"
                " 'from tools.linked_git_projection import _projection_command',\n"
                " 'import shutil',\n"
                " '_bind_coordinator_lifetime(int(sys.argv[1]))',\n"
                " 'try:',\n"
                " ' child = \\\"import pathlib,sys,time;\\\"',\n"
                " ' child += \\\"pathlib.Path(sys.argv[1]).touch();\\\"',\n"
                " ' child += \\\"time.sleep(3); pathlib.Path(sys.argv[2]).touch()\\\"',\n"
                " ' args = [sys.executable, \\\"-c\\\", child, sys.argv[2], sys.argv[3]]',\n"
                " ' _projection_command(args, timeout=30)',\n"
                " 'finally:',\n"
                " ' shutil.rmtree(sys.argv[4])'])\n"
                "subprocess.Popen([sys.executable,'-c',code,str(parent),*sys.argv[1:]], "
                "start_new_session=True)\n"
                "import time; time.sleep(60)\n"
            )
            coordinator = subprocess.Popen(  # noqa: S603
                [sys.executable, "-c", source, str(ready), str(marker), str(projection)]
            )
            try:
                deadline = time.monotonic() + 10
                while not ready.exists() and time.monotonic() < deadline:
                    time.sleep(0.05)
                self.assertTrue(ready.exists(), "projection helper did not start")
                coordinator.kill()
                coordinator.wait(timeout=10)
                time.sleep(4)
                self.assertFalse(marker.exists())
                self.assertFalse(projection.exists())
            finally:
                if coordinator.poll() is None:
                    coordinator.kill()
                    coordinator.wait(timeout=10)

    @unittest.skipUnless(sys.platform == "linux", "requires Linux parent-death signals")
    def test_parent_death_during_child_spawn_reaps_before_cleanup(self) -> None:
        for operation in ("projection", "sandbox"):
            with self.subTest(operation=operation), TemporaryDirectory() as temporary:
                base = Path(temporary)
                spawned = base / "spawned"
                reaped = base / "reaped"
                late = base / "late"
                source = (
                    "import os,subprocess,sys,time\n"
                    "parent=os.getpid()\n"
                    "code='\\n'.join([\n"
                    " 'import os,pathlib,subprocess,sys,time',\n"
                    " 'from tools.execution_envelope import _bind_coordinator_lifetime',\n"
                    " 'from tools import linked_git_projection as module',\n"
                    " '_bind_coordinator_lifetime(int(sys.argv[1]))',\n"
                    " 'real=module.subprocess.Popen',\n"
                    " 'def spawn(*args, **kwargs):',\n"
                    " ' child=real(*args, **kwargs)',\n"
                    " ' pathlib.Path(sys.argv[2]).write_text(str(child.pid))',\n"
                    " ' time.sleep(2)',\n"
                    " ' return child',\n"
                    " 'module.subprocess.Popen=spawn',\n"
                    " 'code=\\\"import pathlib,sys,time; time.sleep(4); \\\"',\n"
                    " 'code+=\\\"pathlib.Path(sys.argv[1]).touch()\\\"',\n"
                    " 'args=[sys.executable, \\\"-c\\\", code, sys.argv[4]]',\n"
                    " 'try:',\n"
                    " ' if sys.argv[5] == \\\"projection\\\":',\n"
                    " '  module._projection_command(args, timeout=30)',\n"
                    " ' else:',\n"
                    " '  with module.owned_child(args) as child:',\n"
                    " '   child.wait()',\n"
                    " 'finally:',\n"
                    " ' pid=int(pathlib.Path(sys.argv[2]).read_text())',\n"
                    " ' try:',\n"
                    " '  os.kill(pid, 0)',\n"
                    " ' except ProcessLookupError:',\n"
                    " '  pathlib.Path(sys.argv[3]).touch()'])\n"
                    "subprocess.Popen([sys.executable,'-c',code,str(parent),*sys.argv[1:]], "
                    "start_new_session=True)\n"
                    "time.sleep(30)\n"
                )
                coordinator = subprocess.Popen(  # noqa: S603
                    [sys.executable, "-c", source, str(spawned), str(reaped), str(late), operation]
                )
                try:
                    deadline = time.monotonic() + 10
                    while not spawned.exists() and time.monotonic() < deadline:
                        time.sleep(0.05)
                    self.assertTrue(spawned.exists(), "child did not reach spawn window")
                    coordinator.kill()
                    coordinator.wait(timeout=10)
                    deadline = time.monotonic() + 10
                    while not reaped.exists() and time.monotonic() < deadline:
                        time.sleep(0.05)
                    self.assertTrue(reaped.exists(), "child was not reaped before cleanup")
                    self.assertFalse(late.exists())
                finally:
                    if coordinator.poll() is None:
                        coordinator.kill()
                        coordinator.wait(timeout=10)

    @unittest.skipUnless(sys.platform == "linux", "requires Linux parent-death signals")
    def test_dead_coordinator_before_helper_binding_never_starts_work(self) -> None:
        with TemporaryDirectory() as temporary:
            base = Path(temporary)
            ready = base / "ready"
            go = base / "go"
            late = base / "late"
            source = (
                "import os,subprocess,sys,time\n"
                "parent=os.getpid()\n"
                "code='\\n'.join([\n"
                " 'import pathlib,sys,time',\n"
                " 'from tools.execution_envelope import _bind_coordinator_lifetime',\n"
                " 'pathlib.Path(sys.argv[2]).touch()',\n"
                " 'while not pathlib.Path(sys.argv[3]).exists(): time.sleep(0.01)',\n"
                " '_bind_coordinator_lifetime(int(sys.argv[1]))',\n"
                " 'pathlib.Path(sys.argv[4]).touch()'])\n"
                "subprocess.Popen([sys.executable,'-c',code,str(parent),*sys.argv[1:]], "
                "start_new_session=True, stderr=subprocess.DEVNULL)\n"
                "time.sleep(30)\n"
            )
            coordinator = subprocess.Popen(  # noqa: S603
                [sys.executable, "-c", source, str(ready), str(go), str(late)]
            )
            try:
                deadline = time.monotonic() + 10
                while not ready.exists() and time.monotonic() < deadline:
                    time.sleep(0.05)
                self.assertTrue(ready.exists())
                coordinator.kill()
                coordinator.wait(timeout=10)
                go.touch()
                time.sleep(1)
                self.assertFalse(late.exists())
            finally:
                go.touch()
                if coordinator.poll() is None:
                    coordinator.kill()
                    coordinator.wait(timeout=10)

    def test_only_one_literal_credential_free_https_origin_is_accepted(self) -> None:
        self.assertEqual(
            "https://example.test/repo.git",
            _origin(b'[remote "origin"]\nurl = https://example.test/repo.git\n'),
        )
        for value in (
            b"https://name:secret@example.test/repo",
            b"file:///tmp/repo",
            b"https://example.test/repo?token=secret",
            b'"https://example.test/repo#fragment"',
            b"https://example.test:444/repo",
            b"https://example.test/",
            b"https://example.test/repo\nurl = https://example.test/other",
        ):
            with self.subTest(value=value), self.assertRaises(RuntimeError):
                _origin(b'[remote "origin"]\nurl = ' + value + b"\n")

    def test_missing_duplicate_and_malformed_repository_formats_are_rejected(self) -> None:
        invalid = (
            b"[core]\nbare = false\n",
            b"[core]\nrepositoryformatversion = 1\n",
            b"[core]\nrepositoryformatversion = 0\nrepositoryformatversion = 0\n",
            b"[core\nmalformed",
        )
        for config in invalid:
            with self.subTest(config=config), self.assertRaises(RuntimeError):
                _validate_config(config)

    def test_origin_requires_exactly_one_valid_value(self) -> None:
        for config in (
            b"[core]\nbare = false\n",
            b'[remote "origin"]\nurl = "https://example.test/one"\n'
            b'url = "https://example.test/two"\n',
            b'[remote "origin"]\nurl = https://example.test:invalid/repo\n',
        ):
            with self.subTest(config=config), self.assertRaises(RuntimeError):
                _origin(config)


class LinkedProjectionTests(unittest.TestCase):
    def setUp(self) -> None:
        old_int, old_term = signal.getsignal(signal.SIGINT), signal.getsignal(signal.SIGTERM)
        self.addCleanup(signal.signal, signal.SIGINT, old_int)
        self.addCleanup(signal.signal, signal.SIGTERM, old_term)
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.base.chmod(0o700)
        self.repo = self.base / "repo"
        self.worktree = self.base / "worktree"
        self.repo.mkdir()
        self.git("init", "-q")
        self.git("config", "user.name", "Fixture")
        self.git("config", "user.email", "fixture@example.invalid")
        self.git("config", "remote.origin.url", "https://example.test/repo.git")
        (self.repo / "file").write_text("public\n", encoding="utf-8")
        self.git("add", "file")
        self.git("commit", "-qm", "base")
        self.git("worktree", "add", "-qb", "selected", str(self.worktree))
        self.git("checkout", "-qb", "sibling")
        (self.repo / "private").write_text("sibling-secret\n", encoding="utf-8")
        self.git("add", "private")
        self.git("commit", "-qm", "sibling")
        self.repo.chmod(0o700)
        self.worktree.chmod(0o700)
        for root, _directories, files in os.walk(self.repo / ".git"):
            Path(root).chmod(0o700)
            for name in files:
                (Path(root) / name).chmod(0o600)
        (self.worktree / ".git").chmod(0o600)
        self.secret = self.git("rev-parse", "HEAD:private").strip()
        self.descriptor = os.open(self.worktree, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        self.addCleanup(os.close, self.descriptor)

    def git(self, *args: str, check: bool = True) -> str:
        result = subprocess.run(  # noqa: S603
            [shutil.which("git") or "", "-C", str(self.repo), *args],
            capture_output=True,
            text=True,
            check=check,
        )
        return result.stdout

    def test_unconfirmed_reap_retains_fence_and_projection(self) -> None:
        from tools import credential_handoff, linked_git_projection

        args = argparse.Namespace(
            _envelope_worktree_fd=self.descriptor,
            _envelope_worktree=str(self.worktree),
            _envelope_linked_projection=True,
            _envelope_branch="selected",
            _envelope_expected_head=self.git("rev-parse", "selected").strip(),
        )
        command = ["python", "-c", "pass", "root", json.dumps({"specification": {}})]
        parent = self.base / "projection-parent"

        def unfinished(*_args: object) -> subprocess.CompletedProcess[bytes]:
            (parent / "projected-data").touch()
            return subprocess.CompletedProcess(command, linked_git_projection.REAP_UNCONFIRMED_EXIT)

        parent.mkdir()
        with (
            patch("tools.credential_handoff.tempfile.mkdtemp", return_value=str(parent)),
            patch("tools.credential_handoff._run_linked_helper", side_effect=unfinished),
            self.assertRaisesRegex(linked_git_projection.ReapUnconfirmedError, "unconfirmed"),
        ):
            credential_handoff.run_envelope_subprocess(command, 30, args)
        self.assertTrue((parent / "projected-data").exists())
        self.assertTrue((self.repo / ".git/worktrees/worktree/HEAD.lock").exists())
        self.assertTrue((self.repo / ".git/refs/heads/selected.lock").exists())

    def test_missing_or_malformed_completion_acknowledgement_retains_fence(self) -> None:
        from tools import credential_handoff, linked_git_projection

        for acknowledgement in (b"", b"X", b"CC"):
            with (
                self.subTest(acknowledgement=acknowledgement),
                TemporaryDirectory(dir=self.base) as temporary,
            ):
                parent = Path(temporary)
                args = argparse.Namespace(
                    _envelope_worktree_fd=self.descriptor,
                    _envelope_worktree=str(self.worktree),
                    _envelope_linked_projection=True,
                    _envelope_branch="selected",
                    _envelope_expected_head=self.git("rev-parse", "selected").strip(),
                )
                command = ["python", "-c", "pass", "root", json.dumps({"specification": {}})]

                def helper(
                    *_args: object,
                    token: bytes = acknowledgement,
                    argv: list[str] = command,
                    **_kwargs: object,
                ) -> subprocess.CompletedProcess[bytes]:
                    descriptors = cast(tuple[int, ...], _args[-1])
                    if token:
                        os.write(descriptors[-1], token)
                    return subprocess.CompletedProcess(argv, 0)

                with (
                    patch("tools.credential_handoff.tempfile.mkdtemp", return_value=str(parent)),
                    patch("tools.credential_handoff._run_linked_helper", side_effect=helper),
                    self.assertRaises(linked_git_projection.ReapUnconfirmedError),
                ):
                    credential_handoff.run_envelope_subprocess(command, 30, args)
                head_lock = self.repo / ".git/worktrees/worktree/HEAD.lock"
                ref_lock = self.repo / ".git/refs/heads/selected.lock"
                self.assertTrue(head_lock.exists())
                self.assertTrue(ref_lock.exists())
                head_lock.unlink()
                ref_lock.unlink()

    def test_command_runner_retains_reservation_and_fence_on_unconfirmed_reap(self) -> None:
        from contextlib import nullcontext
        from types import SimpleNamespace

        from tools import credential_handoff, linked_git_projection, retry_circuit, run_command

        args = argparse.Namespace(
            task="AR-0001",
            owner="worker",
            command=["git", "push"],
            command_class="git",
            scope_path=[],
            timeout_seconds=30,
            _envelope_worktree_fd=self.descriptor,
            _envelope_worktree=str(self.worktree),
            _envelope_linked_projection=True,
            _envelope_branch="selected",
            _envelope_expected_head=self.git("rev-parse", "selected").strip(),
        )
        command = ["python", "-c", "pass", "root", json.dumps({"specification": {}})]
        parent = self.base / "projection-parent"
        parent.mkdir()
        state: dict[str, object] = {"task_revision": 1}
        events: list[str] = []

        def mutate(reservation: argparse.Namespace, kind: str, _policy: object) -> None:
            events.append(kind)
            state["execution_reservation"] = reservation.execution_id
            state["task_revision"] = 2

        def unfinished(*_args: object) -> subprocess.CompletedProcess[bytes]:
            (parent / "projected-data").touch()
            return subprocess.CompletedProcess(command, linked_git_projection.REAP_UNCONFIRMED_EXIT)

        runtime = SimpleNamespace(
            ROOT=self.base,
            retry_circuit=retry_circuit,
            COMMAND_TIMEOUT_SECONDS=30,
            _RUN_RUNTIME=object(),
            al=SimpleNamespace(prepare=lambda *_args: None),
            backend_selection=lambda: {"backend": "sqlite"},
            require_active_owner=lambda *_args: object(),
            task_execution_locked=lambda *_args, **_kwargs: nullcontext(),
            run_envelope_timeout=lambda *_args: None,
            require_policy_unchanged=lambda *_args: None,
            sandboxed_envelope_command=lambda *_args: command,
            locate=lambda *_args: (self.base, state, ""),
            mutate=mutate,
            _credential_handoff_runtime=credential_handoff,
            append_command_result=lambda *_args: events.append("journal"),
        )
        runtime._cmd_run_fenced = lambda value: run_command.cmd_run_fenced(runtime, value)
        with (
            patch("tools.credential_handoff.tempfile.mkdtemp", return_value=str(parent)),
            patch("tools.credential_handoff._run_linked_helper", side_effect=unfinished),
            self.assertRaises(linked_git_projection.ReapUnconfirmedError),
        ):
            run_command.cmd_run(runtime, args)
        self.assertEqual(["execution-start", "execution-dispatch"], events)
        self.assertIn("execution_reservation", state)
        self.assertNotIn("execution_result", state)
        self.assertTrue((parent / "projected-data").exists())
        self.assertTrue((self.repo / ".git/worktrees/worktree/HEAD.lock").exists())
        self.assertTrue((self.repo / ".git/refs/heads/selected.lock").exists())

    @unittest.skipUnless(shutil.which("bwrap"), "bubblewrap is required")
    def test_acknowledged_sandbox_result_releases_fence(self) -> None:
        from tools import credential_handoff
        from tools.execution_envelope import sandboxed_envelope_command

        for code in (0, 7):
            with self.subTest(code=code):
                args = argparse.Namespace(
                    command=["sh", "-c", f"exit {code}"],
                    _envelope_worktree=str(self.worktree),
                    _envelope_worktree_fd=self.descriptor,
                    _envelope_state_root=str(self.base),
                    _envelope_read_scope=[],
                    _envelope_write_scope=["state:started"],
                    _envelope_git_metadata=True,
                    _envelope_linked_projection=True,
                    _envelope_branch="selected",
                    _envelope_expected_head=self.git("rev-parse", "selected").strip(),
                )
                (self.base / "started").touch()
                result = credential_handoff.run_envelope_subprocess(
                    sandboxed_envelope_command(args), 30, args
                )
                self.assertEqual(code, result.returncode)
                self.assertFalse((self.repo / ".git/worktrees/worktree/HEAD.lock").exists())
                self.assertFalse((self.repo / ".git/refs/heads/selected.lock").exists())

    @unittest.skipUnless(shutil.which("bwrap"), "bubblewrap is required")
    def test_helper_death_retains_reservation_during_projection_and_sandbox(self) -> None:
        for phase in ("projection", "sandbox"):
            with self.subTest(phase=phase):
                self._assert_helper_death_retains_reservation(phase)

    def _assert_helper_death_retains_reservation(self, phase: str) -> None:
        from contextlib import nullcontext
        from types import SimpleNamespace

        from tools import credential_handoff, linked_git_projection, retry_circuit, run_command
        from tools.execution_envelope import sandboxed_envelope_command

        with TemporaryDirectory(dir=self.base) as temporary:
            parent = Path(temporary)
            ready = self.base / "started"
            ready.touch()
            initial = ready.stat().st_mtime_ns
            args = argparse.Namespace(
                task="AR-0001",
                owner="worker",
                command_class="git",
                scope_path=[],
                timeout_seconds=30,
                command=["sh", "-c", "touch /worktree/state/started; sleep 30"],
                _envelope_worktree_fd=self.descriptor,
                _envelope_worktree=str(self.worktree),
                _envelope_state_root=str(self.base),
                _envelope_read_scope=[],
                _envelope_write_scope=["state:started"],
                _envelope_git_metadata=True,
                _envelope_linked_projection=True,
                _envelope_branch="selected",
                _envelope_expected_head=self.git("rev-parse", "selected").strip(),
            )
            command = sandboxed_envelope_command(args)
            if phase == "projection":
                command[2] = (
                    "import sys,time; sys.path.insert(0,sys.argv[1]); "
                    "import tools.linked_git_projection as p; "
                    "original=p.build_projection; "
                    'exec("def pause(*a, **k):\\n original(*a, **k)\\n '
                    "open(a[1] / 'projection-ready', 'w').close()\\n "
                    'time.sleep(30)"); p.build_projection=pause; '
                    "from tools.execution_envelope import _run_sandbox_helper; "
                    "_run_sandbox_helper()"
                )
            state: dict[str, object] = {"task_revision": 1}
            events: list[str] = []

            def mutate(reservation: argparse.Namespace, kind: str, _policy: object) -> None:
                events.append(kind)
                state["execution_reservation"] = reservation.execution_id
                state["task_revision"] = 2

            runtime = SimpleNamespace(
                ROOT=self.base,
                retry_circuit=retry_circuit,
                COMMAND_TIMEOUT_SECONDS=30,
                _RUN_RUNTIME=object(),
                al=SimpleNamespace(prepare=lambda *_args: None),
                backend_selection=lambda: {"backend": "sqlite"},
                require_active_owner=lambda *_args: object(),
                task_execution_locked=lambda *_args, **_kwargs: nullcontext(),
                run_envelope_timeout=lambda *_args: None,
                require_policy_unchanged=lambda *_args: None,
                sandboxed_envelope_command=lambda *_args: command,
                locate=lambda *_args: (self.base, state, ""),
                mutate=mutate,
                _credential_handoff_runtime=credential_handoff,
                append_command_result=lambda *_args: events.append("journal"),
            )
            runtime._cmd_run_fenced = lambda value: run_command.cmd_run_fenced(runtime, value)
            real_popen = subprocess.Popen

            def spawn(*popen_args: object, **kwargs: object) -> subprocess.Popen[bytes]:
                child = cast(subprocess.Popen[bytes], real_popen(*popen_args, **kwargs))  # type: ignore[call-overload]
                if kwargs.get("start_new_session"):
                    deadline = time.monotonic() + 20
                    while time.monotonic() < deadline:
                        started = (
                            any(parent.glob("*/projection-ready"))
                            if phase == "projection"
                            else ready.stat().st_mtime_ns != initial
                        )
                        if started:
                            break
                        if child.poll() is not None:
                            self.fail(f"helper exited during {phase} before test")
                        time.sleep(0.05)
                    else:
                        child.kill()
                        child.wait(timeout=5)
                        self.fail(f"helper did not reach {phase}")
                    child.kill()
                return child

            with (
                patch("tools.credential_handoff.tempfile.mkdtemp", return_value=str(parent)),
                patch("tools.credential_handoff.subprocess.Popen", side_effect=spawn),
                self.assertRaises(linked_git_projection.ReapUnconfirmedError),
            ):
                run_command.cmd_run(runtime, args)
            self.assertEqual(["execution-start", "execution-dispatch"], events)
            self.assertIn("execution_reservation", state)
            self.assertTrue(any(parent.iterdir()))
            head_lock = self.repo / ".git/worktrees/worktree/HEAD.lock"
            ref_lock = self.repo / ".git/refs/heads/selected.lock"
            self.assertTrue(head_lock.exists())
            self.assertTrue(ref_lock.exists())
            head_lock.unlink()
            ref_lock.unlink()

    def test_unconfirmed_top_level_helper_reap_retains_fence(self) -> None:
        from tools import credential_handoff, linked_git_projection

        args = argparse.Namespace(
            _envelope_worktree_fd=self.descriptor,
            _envelope_worktree=str(self.worktree),
            _envelope_linked_projection=True,
            _envelope_branch="selected",
            _envelope_expected_head=self.git("rev-parse", "selected").strip(),
        )
        command = ["python", "-c", "pass", "root", json.dumps({"specification": {}})]
        child = unittest.mock.Mock(pid=1234)
        child.returncode = None
        child.wait.side_effect = [KeyboardInterrupt(), subprocess.TimeoutExpired(command, 5)]
        real_popen = subprocess.Popen

        def spawn(*popen_args: object, **kwargs: object) -> object:
            if kwargs.get("start_new_session"):
                return child
            return real_popen(*popen_args, **kwargs)  # type: ignore[call-overload]

        with (
            patch("tools.credential_handoff.subprocess.Popen", side_effect=spawn),
            patch("tools.credential_handoff.os.killpg"),
            patch("tools.credential_handoff.os.waitid", return_value=None),
            self.assertRaisesRegex(linked_git_projection.ReapUnconfirmedError, "unconfirmed"),
        ):
            credential_handoff.run_envelope_subprocess(command, 30, args)
        self.assertTrue((self.repo / ".git/worktrees/worktree/HEAD.lock").exists())
        self.assertTrue((self.repo / ".git/refs/heads/selected.lock").exists())

    def test_repeated_signal_during_top_level_restore_preserves_fence(self) -> None:
        from tools import credential_handoff, linked_git_projection

        args = argparse.Namespace(
            _envelope_worktree_fd=self.descriptor,
            _envelope_worktree=str(self.worktree),
            _envelope_linked_projection=True,
            _envelope_branch="selected",
            _envelope_expected_head=self.git("rev-parse", "selected").strip(),
        )
        command = ["python", "-c", "pass", "root", json.dumps({"specification": {}})]
        parent = self.base / "projection-parent"
        parent.mkdir()
        child = unittest.mock.Mock(pid=1234)
        child.returncode = None
        armed = False
        real_signal = signal.signal
        real_popen = subprocess.Popen
        old_int, old_term = signal.getsignal(signal.SIGINT), signal.getsignal(signal.SIGTERM)

        def terminate(signum: int, _frame: object) -> None:
            raise SystemExit(128 + signum)

        def wait(**_kwargs: object) -> int:
            nonlocal armed
            if not armed:
                armed = True
                (parent / "projected-data").touch()
                raise KeyboardInterrupt
            return -9

        def restore(signum: int, handler: object) -> object:
            nonlocal armed
            result = real_signal(signum, handler)  # type: ignore[arg-type]
            if armed and signum == signal.SIGTERM and handler is terminate:
                armed = False
                os.kill(os.getpid(), signal.SIGTERM)
            return result

        child.wait.side_effect = wait

        def spawn(*popen_args: object, **kwargs: object) -> object:
            if kwargs.get("start_new_session"):
                return child
            return real_popen(*popen_args, **kwargs)  # type: ignore[call-overload]

        real_signal(signal.SIGTERM, terminate)
        try:
            with (
                patch("tools.credential_handoff.tempfile.mkdtemp", return_value=str(parent)),
                patch("tools.credential_handoff.subprocess.Popen", side_effect=spawn),
                patch("tools.credential_handoff.os.killpg"),
                patch("tools.credential_handoff.os.waitid", return_value=None),
                patch("signal.signal", side_effect=restore),
                self.assertRaises(linked_git_projection.ReapUnconfirmedError),
            ):
                credential_handoff.run_envelope_subprocess(command, 30, args)
        finally:
            real_signal(signal.SIGINT, old_int)
            real_signal(signal.SIGTERM, old_term)
        self.assertTrue(armed, "unsafe signal handlers must not be restored on uncertain cleanup")
        self.assertTrue((parent / "projected-data").exists())
        self.assertTrue((self.repo / ".git/worktrees/worktree/HEAD.lock").exists())
        self.assertTrue((self.repo / ".git/refs/heads/selected.lock").exists())

    @unittest.skipUnless(shutil.which("bwrap"), "bubblewrap is required")
    def test_spawn_interruption_retains_fence_until_descendants_stop(self) -> None:
        from tools import credential_handoff
        from tools.execution_envelope import sandboxed_envelope_command

        ready = self.base / "started"
        late = self.base / "late"
        ready.touch()
        late.touch()
        initial = ready.stat().st_mtime_ns
        late_initial = late.stat().st_mtime_ns
        args = argparse.Namespace(
            command=[
                "sh",
                "-c",
                "setsid sh -c 'sleep 3; touch /worktree/state/late' & "
                "touch /worktree/state/started; wait",
            ],
            _envelope_worktree=str(self.worktree),
            _envelope_worktree_fd=self.descriptor,
            _envelope_state_root=str(self.base),
            _envelope_read_scope=[],
            _envelope_write_scope=["state:started", "state:late"],
            _envelope_git_metadata=True,
            _envelope_branch="selected",
            _envelope_expected_head=self.git("rev-parse", "selected").strip(),
        )
        command = sandboxed_envelope_command(args)
        real_popen = subprocess.Popen
        helper: subprocess.Popen[bytes] | None = None
        head_lock = self.repo / ".git/worktrees/worktree/HEAD.lock"
        ref_lock = self.repo / ".git/refs/heads/selected.lock"

        def spawn(*popen_args: object, **kwargs: object) -> subprocess.Popen[bytes]:
            nonlocal helper
            child = cast(
                subprocess.Popen[bytes],
                real_popen(*popen_args, **kwargs),  # type: ignore[call-overload]
            )
            if kwargs.get("start_new_session"):
                helper = child
                deadline = time.monotonic() + 20
                while ready.stat().st_mtime_ns == initial and time.monotonic() < deadline:
                    if child.poll() is not None:
                        self.fail("publication helper exited before its sandbox started")
                    time.sleep(0.05)
                self.assertNotEqual(initial, ready.stat().st_mtime_ns)
                self.assertTrue(head_lock.exists())
                self.assertTrue(ref_lock.exists())
                os.kill(os.getpid(), signal.SIGINT)
            return child

        with (
            patch("tools.credential_handoff.subprocess.Popen", side_effect=spawn),
            self.assertRaisesRegex(RuntimeError, "termination is unconfirmed"),
        ):
            credential_handoff.run_envelope_subprocess(command, 30, args)
        self.assertIsNotNone(helper)
        assert helper is not None
        self.assertIsNotNone(helper.poll())
        self.assertTrue(head_lock.exists())
        self.assertTrue(ref_lock.exists())
        time.sleep(4)
        self.assertEqual(
            late_initial, late.stat().st_mtime_ns, "sandbox descendant survived fence release"
        )

    @unittest.skipUnless(shutil.which("bwrap"), "bubblewrap is required")
    def test_projection_contains_selected_history_but_not_sibling_objects_or_config(self) -> None:
        self.git("config", "credential.helper", "!malicious-helper")
        destination = self.base / "projection"
        destination.mkdir()
        build_projection(self.descriptor, destination)
        isolated = destination / "git"
        result = subprocess.run(  # noqa: S603
            [shutil.which("git") or "", f"--git-dir={isolated}", "cat-file", "-e", self.secret],
            capture_output=True,
            check=False,
        )
        self.assertNotEqual(0, result.returncode)
        self.assertNotIn("malicious-helper", (isolated / "config").read_text())
        self.assertEqual("ref: refs/heads/selected\n", (isolated / "HEAD").read_text())
        self.assertFalse((isolated / "refs/heads/sibling").exists())

    def test_alternate_object_store_is_rejected(self) -> None:
        (self.repo / ".git/objects/info/alternates").write_text(str(self.base / "other") + "\n")
        (self.repo / ".git/objects/info/alternates").chmod(0o600)
        with self.assertRaisesRegex(RuntimeError, "alternate objects"):
            linked_metadata(self.descriptor)

    def test_object_store_symlink_is_rejected(self) -> None:
        (self.repo / ".git/objects/info/escape").symlink_to(self.base)
        with self.assertRaisesRegex(RuntimeError, "object store contains a symlink"):
            linked_metadata(self.descriptor)

    def test_object_store_writable_by_others_is_rejected(self) -> None:
        (self.repo / ".git/objects").chmod(0o770)
        with self.assertRaisesRegex(
            RuntimeError, "writable by others.*independently reviewed private clone"
        ):
            linked_metadata(self.descriptor)

    def test_repository_extensions_are_rejected(self) -> None:
        self.git("config", "extensions.worktreeConfig", "true")
        with self.assertRaisesRegex(RuntimeError, "format is unsupported"):
            linked_metadata(self.descriptor)

    def test_object_store_hardlinks_and_partial_clone_are_rejected(self) -> None:
        info = self.repo / ".git/objects/info"
        original = info / "object"
        original.write_text("fixture", encoding="utf-8")
        original.chmod(0o600)
        hardlink = info / "second"
        os.link(original, hardlink)
        with self.assertRaisesRegex(RuntimeError, "hard-linked"):
            linked_metadata(self.descriptor)
        hardlink.unlink()
        original.rename(info / "fixture.promisor")
        with self.assertRaisesRegex(RuntimeError, "partial clone"):
            linked_metadata(self.descriptor)

    def test_object_store_special_file_is_rejected(self) -> None:
        os.mkfifo(self.repo / ".git/objects/info/special", 0o600)
        with self.assertRaisesRegex(RuntimeError, "special file"):
            linked_metadata(self.descriptor)

    def test_fifo_metadata_is_rejected_without_waiting_for_a_writer(self) -> None:
        head = self.repo / ".git/worktrees/worktree/HEAD"
        head.unlink()
        os.mkfifo(head, 0o600)
        with self.assertRaisesRegex(RuntimeError, "not a regular file"):
            linked_metadata(self.descriptor)

    def test_invalid_worktree_pointer_and_head_are_rejected(self) -> None:
        pointer = self.worktree / ".git"
        original = pointer.read_text(encoding="utf-8")
        for invalid in ("invalid\n", "gitdir: relative/worktrees/name\n"):
            with self.subTest(pointer=invalid):
                pointer.write_text(invalid, encoding="utf-8")
                with self.assertRaises(RuntimeError):
                    linked_metadata(self.descriptor)
        pointer.write_text(original, encoding="utf-8")
        head = self.repo / ".git/worktrees/worktree/HEAD"
        for invalid in ("0123456789abcdef\n", "ref: refs/heads/../other\n"):
            with self.subTest(head=invalid):
                head.write_text(invalid, encoding="utf-8")
                with self.assertRaisesRegex(RuntimeError, "HEAD"):
                    linked_metadata(self.descriptor)

    def test_malformed_reference_and_unsafe_common_directory_are_rejected(self) -> None:
        reference = self.repo / ".git/refs/heads/selected"
        original = reference.read_text(encoding="utf-8")
        reference.write_text("not-an-object-id\n", encoding="utf-8")
        with self.assertRaisesRegex(RuntimeError, "SHA-1 commit"):
            linked_metadata(self.descriptor)
        reference.write_text(original, encoding="utf-8")
        common = self.repo / ".git/worktrees/worktree/commondir"
        common.write_text("../../elsewhere\n", encoding="utf-8")
        with self.assertRaisesRegex(RuntimeError, "common directory is not canonical"):
            linked_metadata(self.descriptor)

    def test_metadata_hardlinks_are_rejected(self) -> None:
        head = self.repo / ".git/worktrees/worktree/HEAD"
        os.link(head, self.base / "shared-head")
        with self.assertRaisesRegex(RuntimeError, "unsafe links"):
            linked_metadata(self.descriptor)

    def test_large_and_nul_metadata_are_rejected(self) -> None:
        head = self.repo / ".git/worktrees/worktree/HEAD"
        for payload in (b"x" * 65537, b"ref: refs/heads/selected\x00"):
            with self.subTest(length=len(payload)):
                head.write_bytes(payload)
                with self.assertRaisesRegex(RuntimeError, "exceeds its bound or is malformed"):
                    linked_metadata(self.descriptor)

    def test_object_store_depth_and_writable_entries_are_rejected(self) -> None:
        info = self.repo / ".git/objects/info"
        directory = info / "nested"
        directory.mkdir(mode=0o700)
        directory.chmod(0o770)
        with self.assertRaisesRegex(RuntimeError, "writable-by-others directory"):
            linked_metadata(self.descriptor)
        directory.chmod(0o700)
        item = directory / "object"
        item.write_text("fixture", encoding="utf-8")
        item.chmod(0o660)
        with self.assertRaisesRegex(RuntimeError, "writable-by-others file"):
            linked_metadata(self.descriptor)
        item.unlink()
        (directory / "another" / "too-deep").mkdir(parents=True, mode=0o700)
        (directory / "another").chmod(0o700)
        with self.assertRaisesRegex(RuntimeError, "nesting is unsupported"):
            linked_metadata(self.descriptor)

    def test_relative_backlink_and_unsafe_branch_are_rejected(self) -> None:
        worktree_git = self.repo / ".git/worktrees/worktree"
        backlink = worktree_git / "gitdir"
        original = backlink.read_text(encoding="utf-8")
        backlink.write_text("relative/.git\n", encoding="utf-8")
        with self.assertRaisesRegex(RuntimeError, "backlink is invalid"):
            linked_metadata(self.descriptor)
        backlink.write_text(original, encoding="utf-8")
        (worktree_git / "HEAD").write_text("ref: refs/heads/foo..bar\n", encoding="utf-8")
        with self.assertRaisesRegex(RuntimeError, "HEAD names an unsafe branch"):
            linked_metadata(self.descriptor)

    def test_selected_branch_metadata_writable_by_others_is_rejected(self) -> None:
        (self.repo / ".git/refs/heads/selected").chmod(0o660)
        with self.assertRaisesRegex(RuntimeError, "metadata is writable by other users"):
            linked_metadata(self.descriptor)

    def test_checkout_writable_by_others_is_rejected(self) -> None:
        self.worktree.chmod(0o770)
        with self.assertRaisesRegex(RuntimeError, "metadata directory is writable by others"):
            linked_metadata(self.descriptor)

    def test_selected_branch_must_match_durable_binding(self) -> None:
        with self.assertRaisesRegex(RuntimeError, "does not match the authorized branch"):
            linked_metadata(self.descriptor, "other")

    def test_shallow_repository_is_rejected(self) -> None:
        (self.repo / ".git/shallow").write_text("\n")
        with self.assertRaisesRegex(RuntimeError, "shallow object history"):
            linked_metadata(self.descriptor)

    def test_pointer_to_sibling_worktree_is_rejected(self) -> None:
        sibling = self.base / "other"
        self.git("worktree", "add", "-qb", "other", str(sibling))
        for root, _directories, files in os.walk(self.repo / ".git/worktrees/other"):
            Path(root).chmod(0o700)
            for name in files:
                (Path(root) / name).chmod(0o600)
        (self.worktree / ".git").write_bytes((sibling / ".git").read_bytes())
        with self.assertRaisesRegex(RuntimeError, "another checkout"):
            linked_metadata(self.descriptor)

    def test_publication_fence_blocks_git_ref_update_and_checkout(self) -> None:
        head = self.git("rev-parse", "selected").strip()
        sibling = self.git("rev-parse", "sibling").strip()
        with publication_fence(self.descriptor, "selected", head):
            update = subprocess.run(  # noqa: S603
                [
                    "/usr/bin/git",
                    "-C",
                    str(self.worktree),
                    "update-ref",
                    "refs/heads/selected",
                    sibling,
                ],
                capture_output=True,
                check=False,
            )
            checkout = subprocess.run(  # noqa: S603
                ["/usr/bin/git", "-C", str(self.worktree), "checkout", "--detach"],
                capture_output=True,
                check=False,
            )
            self.assertNotEqual(0, update.returncode)
            self.assertNotEqual(0, checkout.returncode)
            self.assertEqual(head, self.git("rev-parse", "selected").strip())
        self.assertFalse((self.repo / ".git/refs/heads/selected.lock").exists())
        self.assertFalse((self.repo / ".git/worktrees/worktree/HEAD.lock").exists())

    def test_publication_fence_rejects_moved_head_during_acquisition(self) -> None:
        from tools import linked_git_projection

        head = self.git("rev-parse", "selected").strip()
        sibling = self.git("rev-parse", "sibling").strip()
        original = linked_git_projection.linked_metadata
        calls = 0

        def move_after_first_read(fd: int, branch: str | None = None) -> tuple[str, str, str, int]:
            nonlocal calls
            result = original(fd, branch)
            calls += 1
            if calls == 1:
                self.git("update-ref", "refs/heads/selected", sibling)
                (self.repo / ".git/refs/heads/selected").chmod(0o600)
            return result

        with (
            patch.object(
                linked_git_projection, "linked_metadata", side_effect=move_after_first_read
            ),
            self.assertRaisesRegex(RuntimeError, "changed while acquiring"),
            publication_fence(self.descriptor, "selected", head),
        ):
            self.fail("moved commit must not be published")
        self.assertFalse((self.repo / ".git/refs/heads/selected.lock").exists())

    def test_publication_fence_rejects_existing_lock_and_mismatched_checkpoint(self) -> None:
        head = self.git("rev-parse", "selected").strip()
        with (
            self.assertRaisesRegex(RuntimeError, "differs from the checkpointed commit"),
            publication_fence(self.descriptor, "selected", "0" * 40),
        ):
            self.fail("wrong checkpoint must not be published")
        lock = self.repo / ".git/refs/heads/selected.lock"
        lock.write_text("other owner", encoding="utf-8")
        with (
            self.assertRaisesRegex(RuntimeError, "verify the owner"),
            publication_fence(self.descriptor, "selected", head),
        ):
            self.fail("another owner must retain the lock")
        self.assertEqual("other owner", lock.read_text(encoding="utf-8"))

    def test_linked_publication_requires_a_valid_task_checkpoint(self) -> None:
        from tools.linked_git_projection import prepare_checkpoint

        args = argparse.Namespace(_envelope_git_metadata=True)
        for checkpoint in (None, "", "bad", "0" * 39):
            with (
                self.subTest(checkpoint=checkpoint),
                self.assertRaisesRegex(RuntimeError, "requires a reviewed task checkpoint"),
            ):
                prepare_checkpoint(
                    args, {"branch": "selected", "checkpoint_commit": checkpoint}, self.worktree
                )
        head = self.git("rev-parse", "selected").strip()
        prepare_checkpoint(args, {"branch": "selected", "checkpoint_commit": head}, self.worktree)
        self.assertEqual(head, args._envelope_expected_head)

    @unittest.skipUnless(shutil.which("bwrap"), "bubblewrap is required")
    def test_sandboxed_projection_can_push_selected_branch(self) -> None:
        import argparse

        from tools.execution_envelope import sandboxed_envelope_command

        remote = self.base / "remote.git"
        subprocess.run([shutil.which("git") or "", "init", "--bare", "-q", str(remote)], check=True)  # noqa: S603
        args = argparse.Namespace(
            command=[
                "git",
                "-C",
                "/worktree/product",
                "push",
                "/worktree/state/remote.git",
                "HEAD:refs/heads/published",
            ],
            _envelope_worktree=str(self.worktree),
            _envelope_worktree_fd=self.descriptor,
            _envelope_state_root=str(self.base),
            _envelope_read_scope=[],
            _envelope_write_scope=["state:remote.git"],
            _envelope_git_metadata=True,
        )
        result = subprocess.run(  # noqa: S603
            sandboxed_envelope_command(args),
            pass_fds=(self.descriptor,),
            capture_output=True,
            check=False,
            timeout=30,
        )
        self.assertEqual(0, result.returncode, result.stderr.decode())
        self.assertEqual(
            self.git("rev-parse", "selected"),
            subprocess.check_output(  # noqa: S603
                [shutil.which("git") or "", f"--git-dir={remote}", "rev-parse", "published"],
                text=True,
            ),
        )

    @unittest.skipUnless(shutil.which("bwrap"), "bubblewrap is required")
    def test_sandboxed_credential_descriptor_reaches_publication_command(self) -> None:
        import argparse

        from tools.execution_envelope import sandboxed_envelope_command

        state = self.base / "state"
        (state / "tools").mkdir(parents=True)
        shutil.copy2(
            Path(__file__).resolve().parents[1] / "tools/credential_exec.py",
            state / "tools/credential_exec.py",
        )
        (state / "tools/gh").write_text(
            '#!/bin/sh\nif [ "$1 $2 $3" = "auth login --with-token" ]; then '
            'read token; [ "$token" = fixture-token ]; exit; fi\n'
            '[ "$1" = test-command ] && git -C /worktree/product rev-parse --abbrev-ref HEAD\n',
            encoding="utf-8",
        )
        (state / "tools/gh").chmod(0o755)
        read_fd, write_fd = os.pipe()
        try:
            os.write(write_fd, b"fixture-token\n")
            os.close(write_fd)
            write_fd = -1
            args = argparse.Namespace(
                command=[
                    "/worktree/state/tools/credential_exec.py",
                    "--credential-fd",
                    str(read_fd),
                    "gh",
                    "test-command",
                ],
                command_class="git-publication",
                credential_fd=read_fd,
                _envelope_network=True,
                _envelope_worktree=str(self.worktree),
                _envelope_worktree_fd=self.descriptor,
                _envelope_state_root=str(state),
                _envelope_read_scope=["state:tools/gh"],
                _envelope_write_scope=[],
                _envelope_git_metadata=True,
            )
            command = sandboxed_envelope_command(args)
            import json

            payload = json.loads(command[4])
            payload["command"].extend(["--setenv", "PATH", "/worktree/state/tools:/usr/bin"])
            command[4] = json.dumps(payload)
            result = subprocess.run(  # noqa: S603
                command,
                pass_fds=(self.descriptor, read_fd),
                capture_output=True,
                check=False,
                timeout=30,
            )
            self.assertEqual(0, result.returncode, result.stderr.decode())
            self.assertEqual(b"selected\n", result.stdout)
        finally:
            os.close(read_fd)
            if write_fd >= 0:
                os.close(write_fd)

    @unittest.skipUnless(shutil.which("bwrap"), "bubblewrap is required")
    def test_temporary_projection_retained_when_command_is_interrupted(self) -> None:
        import argparse
        import time

        from tools.execution_envelope import sandboxed_envelope_command

        marker = self.base / "started"
        args = argparse.Namespace(
            command=["sh", "-c", "touch /worktree/state/started; sleep 30"],
            _envelope_worktree=str(self.worktree),
            _envelope_worktree_fd=self.descriptor,
            _envelope_state_root=str(self.base),
            _envelope_read_scope=[],
            _envelope_write_scope=["state:started"],
            _envelope_git_metadata=True,
        )
        marker.touch()
        initial = marker.stat().st_mtime_ns
        before = set(Path(gettempdir()).glob(".handoff-git-*"))
        process = subprocess.Popen(  # noqa: S603
            sandboxed_envelope_command(args),
            pass_fds=(self.descriptor,),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )
        retained: set[Path] = set()
        try:
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                if marker.stat().st_mtime_ns != initial:
                    break
                if process.poll() is not None:
                    detail = process.stderr.read() if process.stderr is not None else b""
                    self.fail(f"sandbox exited before startup: {detail!r}")
                time.sleep(0.05)
            else:
                self.fail("sandbox did not start")
            process.terminate()
            process.wait(timeout=10)
            self.assertEqual(125, process.returncode)
            retained = set(Path(gettempdir()).glob(".handoff-git-*")) - before
            self.assertEqual(1, len(retained))
        finally:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=10)
            if process.stderr is not None:
                process.stderr.close()
            for directory in retained:
                shutil.rmtree(directory)

    def test_temporary_projection_removed_when_preparation_is_interrupted(self) -> None:
        import time
        from unittest.mock import patch

        from tools.linked_git_projection import open_projection

        before = set(Path(gettempdir()).glob(".handoff-git-*"))
        child = os.fork()
        if child == 0:
            try:
                with patch(
                    "tools.linked_git_projection.build_projection",
                    side_effect=lambda *_: time.sleep(30),
                ):
                    open_projection(self.descriptor)
            except SystemExit as error:
                os._exit(error.code if isinstance(error.code, int) else 1)
            except BaseException:
                os._exit(1)
            os._exit(0)
        try:
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                if set(Path(gettempdir()).glob(".handoff-git-*")) - before:
                    break
                time.sleep(0.05)
            else:
                self.fail("projection preparation did not start")
            os.kill(child, signal.SIGTERM)
            _, status = os.waitpid(child, 0)
            child = 0
            self.assertEqual(143, os.waitstatus_to_exitcode(status))
            self.assertEqual(before, set(Path(gettempdir()).glob(".handoff-git-*")))
        finally:
            if child:
                os.kill(child, signal.SIGKILL)
                os.waitpid(child, 0)

    def test_temporary_projection_removed_after_pack_failure(self) -> None:
        import resource

        from tools.linked_git_projection import open_projection

        before = set(Path(gettempdir()).glob(".handoff-git-*"))
        prior = resource.getrlimit(resource.RLIMIT_FSIZE)
        prior_signal = signal.signal(signal.SIGXFSZ, signal.SIG_IGN)
        try:
            resource.setrlimit(resource.RLIMIT_FSIZE, (64, prior[1]))
            with self.assertRaisesRegex(RuntimeError, "could not build isolated"):
                open_projection(self.descriptor)
        finally:
            resource.setrlimit(resource.RLIMIT_FSIZE, prior)
            signal.signal(signal.SIGXFSZ, prior_signal)
        self.assertEqual(before, set(Path(gettempdir()).glob(".handoff-git-*")))
