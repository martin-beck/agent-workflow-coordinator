# Copyright (C) Huawei Technologies Co., Ltd. 2026. All rights reserved.
# SPDX-License-Identifier: MIT
"""Process-level confinement tests for execution-envelope commands."""

from __future__ import annotations

import argparse
import base64
import http.server
import json
import os
import shutil
import signal
import ssl
import subprocess
import sys
import threading
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from tools.execution_envelope import _open_scope_path
from tools.handoffctl import (
    envelope_sandbox_mounts,
    envelope_scope_path,
    sandbox_base_command,
    sandboxed_envelope_command,
)


class ExecutionSandboxFailureTests(unittest.TestCase):
    """Verify a bound command never silently falls back to host execution."""

    def test_missing_bubblewrap_fails_closed(self) -> None:
        args = argparse.Namespace(
            command=["true"],
            _envelope_worktree="/worktree",
            _envelope_write_scope=[],
            _envelope_read_scope=[],
        )
        with (
            patch("tools.execution_envelope.shutil.which", return_value=None),
            self.assertRaisesRegex(RuntimeError, "requires bubblewrap"),
        ):
            sandboxed_envelope_command(args)

    def test_unbound_command_is_not_rewritten(self) -> None:
        self.assertEqual(["true"], sandboxed_envelope_command(argparse.Namespace(command=["true"])))

    def test_private_root_includes_only_expected_runtime_mounts(self) -> None:
        command = sandbox_base_command()
        self.assertIn("--tmpfs", command)
        self.assertIn("/proc", command)
        self.assertNotIn("--ro-bind / /", " ".join(command))
        self.assertIn("--unshare-net", command)
        self.assertIn("--clearenv", command)
        self.assertNotIn("--share-net", command)

    def test_network_is_opt_in_and_git_metadata_mount_is_read_only(self) -> None:
        isolated = sandbox_base_command()
        shared = sandbox_base_command(network=True)
        self.assertIn("--unshare-net", isolated)
        self.assertNotIn("--unshare-net", shared)
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / ".git").mkdir()
            mounts = envelope_sandbox_mounts(root, [], [], git_metadata=True)
            self.assertEqual((".git", root / ".git", "--ro-bind"), mounts[0])

    def test_publication_scope_roots_preserve_explicit_selectors(self) -> None:
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            for name in ("tools", "state", "source"):
                (root / name).mkdir()
            (root / "state" / "tasks").mkdir()
            (root / "source" / "vendor").mkdir()
            scopes: list[object] = ["tools", "state:tasks", "source:vendor"]
            regular = envelope_sandbox_mounts(
                root, scopes, [], state_root=root / "state", source_root=root / "source"
            )
            publication = envelope_sandbox_mounts(
                root,
                scopes,
                [],
                state_root=root / "state",
                source_root=root / "source",
                product_rooted=True,
            )
            self.assertEqual(["tools", "state/tasks", "source/vendor"], [m[0] for m in regular])
            self.assertEqual(
                ["product/tools", "state/tasks", "source/vendor"], [m[0] for m in publication]
            )
            self.assertEqual([m[1:] for m in regular], [m[1:] for m in publication])

    def test_credential_fd_is_preserved_only_for_publication_helper(self) -> None:
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "tools").mkdir()
            (root / "tools" / "credential_exec.py").write_text("", encoding="utf-8")
            (root / "tasks").mkdir()
            (root / ".git").mkdir()
            args = argparse.Namespace(
                command=["/worktree/state/tools/credential_exec.py", "--credential-fd", "9", "gh"],
                command_class="git-publication",
                credential_fd=9,
                _envelope_worktree=str(root),
                _envelope_write_scope=["tasks"],
                _envelope_read_scope=["tools/credential_exec.py"],
                _envelope_git_metadata=True,
                _envelope_network=True,
                _envelope_state_root=str(root),
            )
            with patch("tools.execution_envelope.shutil.which", return_value="bwrap"):
                command = sandboxed_envelope_command(args)
            payload = json.loads(command[4])
            self.assertNotIn("--preserve-fd", payload["command"])
            self.assertNotIn("9", payload["command"])

    def test_credential_fd_rejects_non_publication_commands(self) -> None:
        args = argparse.Namespace(
            command=["/worktree/state/tools/credential_exec.py", "--credential-fd", "9", "true"],
            command_class="test",
            credential_fd=9,
            _envelope_worktree="/worktree",
            _envelope_write_scope=[],
            _envelope_read_scope=["tools/credential_exec.py"],
            _envelope_git_metadata=False,
            _envelope_network=False,
        )
        with self.assertRaisesRegex(RuntimeError, "authorized network command"):
            sandboxed_envelope_command(args)

    def test_network_only_accepts_credential_without_git_metadata(self) -> None:
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "tools").mkdir()
            (root / "tools" / "credential_exec.py").write_text("", encoding="utf-8")
            (root / "src").mkdir()
            args = argparse.Namespace(
                command=["/worktree/state/tools/credential_exec.py", "--credential-fd", "9", "gh"],
                command_class="network-only",
                credential_fd=9,
                _envelope_worktree=str(root),
                _envelope_write_scope=[],
                _envelope_read_scope=[],
                _envelope_git_metadata=False,
                _envelope_network=True,
                _envelope_state_root=str(root),
            )
            with patch("tools.execution_envelope.shutil.which", return_value="bwrap"):
                payload = json.loads(sandboxed_envelope_command(args)[4])
            self.assertFalse(payload["specification"]["linked_projection"])
            mounts = [item["relative"] for item in payload["specification"]["mounts"]]
            self.assertNotIn(".git", mounts)
            self.assertNotIn("product/.git", mounts)

    def test_network_only_rejects_all_explicit_mounts(self) -> None:
        args = argparse.Namespace(
            command=["true"],
            command_class="network-only",
            credential_fd=None,
            _envelope_worktree="/fixture",
            _envelope_read_scope=[],
            _envelope_write_scope=[],
            _envelope_git_metadata=False,
        )
        for field, value in (
            ("_envelope_read_scope", ["product:src"]),
            ("_envelope_write_scope", ["product:src"]),
            ("_envelope_git_metadata", True),
        ):
            with self.subTest(field=field):
                previous = getattr(args, field)
                setattr(args, field, value)
                with self.assertRaisesRegex(RuntimeError, "may not mount project paths"):
                    sandboxed_envelope_command(args)
                setattr(args, field, previous)

    def test_credential_requires_bound_envelope_and_matching_helper_arguments(self) -> None:
        with self.assertRaisesRegex(RuntimeError, "authorized execution envelope"):
            sandboxed_envelope_command(argparse.Namespace(command=["true"], credential_fd=9))
        args = argparse.Namespace(
            command=["/worktree/state/tools/credential_exec.py", "--credential-fd", "10", "true"],
            command_class="git-publication",
            credential_fd=9,
            _envelope_worktree="/worktree",
            _envelope_write_scope=[],
            _envelope_read_scope=[],
            _envelope_network=True,
        )
        with self.assertRaisesRegex(RuntimeError, "descriptor must match"):
            sandboxed_envelope_command(args)
        args.command[0] = "elsewhere/credential_exec.py"
        with self.assertRaisesRegex(RuntimeError, "command entrypoint"):
            sandboxed_envelope_command(args)

    def test_descriptor_mount_builder_keeps_git_metadata_capability(self) -> None:
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / ".git").mkdir()
            (root / "src").mkdir()
            descriptor = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                args = argparse.Namespace(
                    command=["true"],
                    _envelope_worktree=str(root),
                    _envelope_worktree_fd=descriptor,
                    _envelope_write_scope=["src"],
                    _envelope_read_scope=[],
                    _envelope_git_metadata=True,
                    _envelope_network=False,
                )
                with patch("tools.execution_envelope.shutil.which", return_value="bwrap"):
                    command = sandboxed_envelope_command(args)
                self.assertIn('"relative": ".git"', " ".join(command))
            finally:
                os.close(descriptor)


@unittest.skipUnless(shutil.which("bwrap"), "bubblewrap is required for sandbox verification")
class ExecutionSandboxTests(unittest.TestCase):
    """Verify shell commands cannot escape the declared writable paths."""

    def test_network_only_linked_worktree_ignores_shared_git_metadata(self) -> None:
        with TemporaryDirectory() as temporary:
            base = Path(temporary)
            repo, worktree, state = base / "repo", base / "linked", base / "state"
            repo.mkdir()
            state.mkdir()
            for arguments in (
                ["init", "-q"],
                ["config", "user.name", "Fixture"],
                ["config", "user.email", "fixture@example.invalid"],
                ["commit", "--allow-empty", "-qm", "fixture"],
                ["worktree", "add", "-q", "-b", "fixture", str(worktree)],
            ):
                subprocess.run(["git", "-C", str(repo), *arguments], check=True)  # noqa: S603, S607
            (repo / ".git").chmod(0o770)
            (worktree / "src").mkdir()
            (worktree / "src" / "item").write_text("visible", encoding="utf-8")
            descriptor = os.open(worktree, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                args = argparse.Namespace(
                    command=["sh", "-c", "test ! -e product/src/item && test ! -e product/.git"],
                    command_class="network-only",
                    _envelope_worktree=str(worktree),
                    _envelope_worktree_fd=descriptor,
                    _envelope_state_root=str(state),
                    _envelope_read_scope=[],
                    _envelope_write_scope=[],
                    _envelope_git_metadata=False,
                    _envelope_network=True,
                )
                result = subprocess.run(  # noqa: S603
                    sandboxed_envelope_command(args),
                    pass_fds=(descriptor,),
                    capture_output=True,
                    check=False,
                    timeout=30,
                )
                self.assertEqual(0, result.returncode, result.stderr.decode())
            finally:
                os.close(descriptor)

    def test_linked_worktree_metadata_does_not_expose_siblings(self) -> None:
        with TemporaryDirectory() as temporary:
            base = Path(temporary)
            base.chmod(0o700)
            repo, worktree, state = base / "repo", base / "linked", base / "state"
            repo.mkdir()
            state.mkdir()
            for arguments in (
                ["init", "-q"],
                ["config", "user.name", "Fixture"],
                ["config", "user.email", "fixture@example.invalid"],
                ["commit", "--allow-empty", "-qm", "fixture"],
                ["remote", "add", "origin", "https://example.test/repo.git"],
                ["worktree", "add", "-q", "-b", "fixture", str(worktree)],
            ):
                subprocess.run(["git", "-C", str(repo), *arguments], check=True)  # noqa: S603, S607
            sibling = base / "sibling"
            subprocess.run(  # noqa: S603
                [
                    shutil.which("git") or "",
                    "-C",
                    str(repo),
                    "worktree",
                    "add",
                    "-q",
                    "-b",
                    "sibling",
                    str(sibling),
                ],
                check=True,
            )
            repo.chmod(0o700)
            worktree.chmod(0o700)
            for directory, _directories, files in os.walk(repo / ".git"):
                Path(directory).chmod(0o700)
                for name in files:
                    (Path(directory) / name).chmod(0o600)
            (worktree / ".git").chmod(0o600)
            descriptor = os.open(worktree, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                args = argparse.Namespace(
                    command=[
                        "git",
                        "-C",
                        "/worktree/product",
                        "rev-parse",
                        "--is-inside-work-tree",
                    ],
                    _envelope_worktree=str(worktree),
                    _envelope_worktree_fd=descriptor,
                    _envelope_state_root=str(state),
                    _envelope_read_scope=[],
                    _envelope_write_scope=[],
                    _envelope_git_metadata=True,
                )
                result = subprocess.run(  # noqa: S603
                    sandboxed_envelope_command(args),
                    pass_fds=(descriptor,),
                    capture_output=True,
                    check=False,
                    timeout=30,
                )
                self.assertEqual(0, result.returncode, result.stderr.decode())
                self.assertEqual(b"true\n", result.stdout)
            finally:
                os.close(descriptor)

    def test_root_qualified_mounts_use_their_own_roots(self) -> None:
        with TemporaryDirectory() as temporary:
            base = Path(temporary)
            product, state, source = (base / name for name in ("product", "state", "source"))
            for root in (product, state, source):
                root.mkdir()
                (root / "marker").write_text(root.name, encoding="utf-8")
            (product / ".git").mkdir()
            descriptor = os.open(product, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                args = argparse.Namespace(
                    command=["sh", "-c", "cat product/marker state/marker source/marker"],
                    _envelope_worktree=str(product),
                    _envelope_worktree_fd=descriptor,
                    _envelope_state_root=str(state),
                    _envelope_source_root=str(source),
                    _envelope_read_scope=["product:marker", "state:marker", "source:marker"],
                    _envelope_write_scope=[],
                    _envelope_git_metadata=True,
                )
                result = subprocess.run(  # noqa: S603
                    sandboxed_envelope_command(args),
                    pass_fds=(descriptor,),
                    capture_output=True,
                    check=False,
                    timeout=15,
                )
                self.assertEqual(0, result.returncode, result.stderr.decode())
                self.assertEqual(b"productstatesource", result.stdout)
            finally:
                os.close(descriptor)

    def test_sandbox_helper_cleans_projection_when_command_finishes(self) -> None:
        from tools.execution_envelope import _run_sandbox_helper

        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / ".git").touch()
            descriptor = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
            projection = unittest.mock.Mock()
            process = unittest.mock.Mock()
            process.wait.return_value = 0
            process.poll.return_value = 0
            payload = {
                "command": ["bwrap"],
                "specification": {
                    "root": str(root),
                    "root_fd": descriptor,
                    "mounts": [
                        {
                            "relative": ".git",
                            "source": str(root / ".git"),
                            "destination": "/worktree/.git",
                            "mode": "--ro-bind",
                        }
                    ],
                    "linked_projection": True,
                    "branch": "selected",
                },
            }
            argv = ["helper", str(root), json.dumps(payload), "--", "true"]
            try:
                with (
                    patch.object(sys, "argv", argv),
                    patch(
                        "tools.execution_envelope.linked_git_projection.open_projection"
                    ) as open_git,
                    patch("tools.linked_git_projection.subprocess.Popen", return_value=process),
                    self.assertRaises(SystemExit) as result,
                ):
                    open_git.return_value = projection, root / ".git"
                    _run_sandbox_helper()
                self.assertEqual(0, result.exception.code)
                open_git.assert_called_once_with(descriptor, "selected")
                projection.cleanup.assert_called_once()
            finally:
                os.close(descriptor)

    def test_sandbox_helper_retains_projection_after_failed_child(self) -> None:
        from tools.execution_envelope import _run_sandbox_helper

        old_int, old_term = signal.getsignal(signal.SIGINT), signal.getsignal(signal.SIGTERM)
        self.addCleanup(signal.signal, signal.SIGINT, old_int)
        self.addCleanup(signal.signal, signal.SIGTERM, old_term)
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / ".git").touch()
            descriptor = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
            projection = unittest.mock.Mock()
            process = unittest.mock.Mock()
            process.wait.side_effect = [RuntimeError("fixture failure"), 0]
            process.poll.return_value = None
            read_fd, write_fd = os.pipe()
            payload = {
                "command": ["bwrap"],
                "specification": {
                    "root": str(root),
                    "root_fd": descriptor,
                    "mounts": [
                        {
                            "relative": ".git",
                            "source": str(root / ".git"),
                            "destination": "/worktree/.git",
                            "mode": "--ro-bind",
                        }
                    ],
                    "linked_projection": True,
                    "credential_fd": read_fd,
                    "branch": "selected",
                },
            }
            argv = ["helper", str(root), json.dumps(payload), "--", "true"]
            try:
                with (
                    patch.object(sys, "argv", argv),
                    patch(
                        "tools.execution_envelope.linked_git_projection.open_projection"
                    ) as open_git,
                    patch(
                        "tools.linked_git_projection.subprocess.Popen", return_value=process
                    ) as popen,
                    self.assertRaises(SystemExit) as stopped,
                ):
                    open_git.return_value = projection, root / ".git"
                    _run_sandbox_helper()
                self.assertIn(read_fd, popen.call_args.kwargs["pass_fds"])
                process.kill.assert_called_once()
                self.assertEqual(125, stopped.exception.code)
                projection.cleanup.assert_not_called()
            finally:
                os.close(descriptor)
                os.close(read_fd)
                os.close(write_fd)

    def test_sandbox_helper_reports_unconfirmed_child_and_retains_projection(self) -> None:
        from tools.execution_envelope import _run_sandbox_helper
        from tools.linked_git_projection import REAP_UNCONFIRMED_EXIT

        old_int, old_term = signal.getsignal(signal.SIGINT), signal.getsignal(signal.SIGTERM)
        self.addCleanup(signal.signal, signal.SIGINT, old_int)
        self.addCleanup(signal.signal, signal.SIGTERM, old_term)
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / ".git").touch()
            descriptor = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
            projection = unittest.mock.Mock()
            process = unittest.mock.Mock()
            process.poll.return_value = None
            process.wait.side_effect = [RuntimeError("fixture"), subprocess.TimeoutExpired("x", 5)]
            payload = {
                "command": ["bwrap"],
                "specification": {
                    "root": str(root),
                    "root_fd": descriptor,
                    "mounts": [],
                    "linked_projection": True,
                },
            }
            try:
                with (
                    patch.object(sys, "argv", ["helper", str(root), json.dumps(payload), "--"]),
                    patch(
                        "tools.execution_envelope.linked_git_projection.open_projection",
                        return_value=(projection, root / ".git"),
                    ),
                    patch("tools.linked_git_projection.subprocess.Popen", return_value=process),
                    self.assertRaises(SystemExit) as result,
                ):
                    _run_sandbox_helper()
                self.assertEqual(REAP_UNCONFIRMED_EXIT, result.exception.code)
                projection.cleanup.assert_not_called()
            finally:
                os.close(descriptor)

    def test_sandbox_helper_validates_arguments_and_required_checkout_descriptor(self) -> None:
        from tools.execution_envelope import _run_sandbox_helper

        with (
            patch.object(sys, "argv", ["helper"]),
            self.assertRaisesRegex(RuntimeError, "arguments are invalid"),
        ):
            _run_sandbox_helper()
        payload = {
            "command": ["bwrap"],
            "specification": {
                "root": "/unused",
                "root_fd": None,
                "mounts": [],
                "linked_projection": True,
            },
        }
        with (
            patch.object(sys, "argv", ["helper", "/unused", json.dumps(payload), "--"]),
            self.assertRaisesRegex(RuntimeError, "inherited checkout descriptor"),
        ):
            _run_sandbox_helper()

    def test_sandbox_helper_rejects_linked_full_root_and_cleans_projection(self) -> None:
        from tools.execution_envelope import _run_sandbox_helper

        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            descriptor = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
            projection = unittest.mock.Mock()
            payload = {
                "command": ["bwrap"],
                "specification": {
                    "root": str(root),
                    "root_fd": descriptor,
                    "linked_projection": True,
                    "mounts": [{"relative": "product/."}],
                },
            }
            try:
                with (
                    patch.object(sys, "argv", ["helper", str(root), json.dumps(payload), "--"]),
                    patch(
                        "tools.execution_envelope.linked_git_projection.open_projection"
                    ) as open_git,
                    self.assertRaisesRegex(RuntimeError, "cannot mount the full checkout root"),
                ):
                    open_git.return_value = projection, root / ".git"
                    _run_sandbox_helper()
                projection.cleanup.assert_called_once()
            finally:
                os.close(descriptor)

    def test_sandbox_helper_continues_if_runtime_sources_are_missing(self) -> None:
        from tools.execution_envelope import _open_path, _run_sandbox_helper

        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / ".git").touch()
            descriptor = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
            projection = unittest.mock.Mock()
            process = unittest.mock.Mock()
            process.wait.return_value = 0
            process.poll.return_value = 0
            payload = {
                "command": ["bwrap"],
                "specification": {
                    "root": str(root),
                    "root_fd": descriptor,
                    "mounts": [],
                    "network": True,
                    "linked_projection": True,
                },
            }

            def open_optional(path: Path, *, directory: bool = False) -> int:
                if path == Path("/usr/lib64") or str(path).startswith("/etc/"):
                    raise FileNotFoundError(path)
                return _open_path(path, directory=directory)

            try:
                with (
                    patch.object(sys, "argv", ["helper", str(root), json.dumps(payload), "--"]),
                    patch("tools.execution_envelope._open_path", side_effect=open_optional),
                    patch(
                        "tools.execution_envelope.linked_git_projection.open_projection"
                    ) as open_git,
                    patch("tools.linked_git_projection.subprocess.Popen", return_value=process),
                    self.assertRaises(SystemExit) as result,
                ):
                    open_git.return_value = projection, root / ".git"
                    _run_sandbox_helper()
                self.assertEqual(0, result.exception.code)
                projection.cleanup.assert_called_once()
            finally:
                os.close(descriptor)

    def test_existing_unqualified_scopes_keep_worktree_cwd_across_classes(self) -> None:
        with TemporaryDirectory() as temporary:
            base = Path(temporary)
            root, state = base / "product", base / "state"
            root.mkdir()
            state.mkdir()
            (root / "tools").mkdir()
            (root / "tools" / "item").write_text("visible", encoding="utf-8")
            (root / "out").mkdir()
            (root / ".git").mkdir()
            for command_class in ("read", "test", "source-write", "git-publication"):
                with self.subTest(command_class=command_class):
                    writable = command_class in {"source-write", "git-publication"}
                    command = "test -r tools/item"
                    if writable:
                        command += "; echo ok > out/result"
                    args = argparse.Namespace(
                        command=["sh", "-c", command],
                        command_class=command_class,
                        _envelope_worktree=str(root),
                        _envelope_state_root=str(state),
                        _envelope_read_scope=["tools"],
                        _envelope_write_scope=["out"] if writable else [],
                        _envelope_git_metadata=command_class == "git-publication",
                    )
                    result = subprocess.run(  # noqa: S603
                        sandboxed_envelope_command(args),
                        capture_output=True,
                        check=False,
                        timeout=15,
                    )
                    self.assertEqual(0, result.returncode, result.stderr.decode())
                    if writable:
                        self.assertEqual("ok\n", (root / "out" / "result").read_text())

    @unittest.skipUnless(shutil.which("openssl"), "openssl is required for local TLS")
    def test_publication_git_https_uses_fd_credentials_in_real_sandbox(self) -> None:  # noqa: C901
        fixture_value = b"fixture-token"
        observed: list[str] = []
        expected = "Basic " + base64.b64encode(b"fixture:" + fixture_value).decode()
        posted: list[bytes] = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                authorization = self.headers.get("Authorization", "")
                observed.append(authorization)
                if authorization != expected:
                    self.send_response(401)
                    self.send_header("WWW-Authenticate", "Basic realm=fixture")
                else:
                    advertisement = b"# service=git-receive-pack\n"
                    capabilities = b"0" * 40 + b" capabilities^{}\x00report-status\n"
                    body = (
                        f"{len(advertisement) + 4:04x}".encode()
                        + advertisement
                        + b"0000"
                        + f"{len(capabilities) + 4:04x}".encode()
                        + capabilities
                        + b"0000"
                    )
                    self.send_response(200)
                    self.send_header("Content-Type", "application/x-git-receive-pack-advertisement")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                self.end_headers()

            def do_POST(self) -> None:
                posted.append(self.rfile.read(int(self.headers["Content-Length"])))
                response = b"000eunpack ok\n001aok refs/heads/fixture\n0000"
                self.send_response(200)
                self.send_header("Content-Type", "application/x-git-receive-pack-result")
                self.send_header("Content-Length", str(len(response)))
                self.end_headers()
                self.wfile.write(response)

            def log_message(self, _format: str, *args: object) -> None:
                pass

        with TemporaryDirectory() as temporary:
            base = Path(temporary)
            product, state = base / "product", base / "state"
            product.mkdir()
            for arguments in (
                ["init", "-q"],
                ["config", "user.name", "Fixture"],
                ["config", "user.email", "fixture@example.invalid"],
                ["commit", "--allow-empty", "-qm", "fixture"],
            ):
                subprocess.run(["git", "-C", str(product), *arguments], check=True)  # noqa: S603, S607
            linked = base / "linked"
            subprocess.run(  # noqa: S603
                [
                    shutil.which("git") or "",
                    "-C",
                    str(product),
                    "worktree",
                    "add",
                    "-qb",
                    "linked",
                    str(linked),
                ],
                check=True,
            )
            subprocess.run(  # noqa: S603
                [
                    shutil.which("git") or "",
                    "-C",
                    str(product),
                    "remote",
                    "add",
                    "origin",
                    "https://example.test/repo.git",
                ],
                check=True,
            )
            base.chmod(0o700)
            product.chmod(0o700)
            linked.chmod(0o700)
            (linked / ".git").chmod(0o600)
            for directory, _directories, files in os.walk(product / ".git"):
                Path(directory).chmod(0o700)
                for name in files:
                    (Path(directory) / name).chmod(0o600)
            (state / "tools").mkdir(parents=True)
            helper = Path(__file__).resolve().parents[1] / "tools" / "credential_exec.py"
            shutil.copy2(helper, state / "tools" / "credential_exec.py")
            fake_gh = state / "tools" / "gh"
            fake_gh.write_text(
                "#!/usr/bin/sh\n"
                'if [ "$1 $2 $3" = "auth login --with-token" ]; then\n'
                '  read -r token; [ "$token" = fixture-token ] || exit 1\n'
                '  printf %s "$token" > /tmp/fixture-token; exit 0\n'
                "fi\n"
                'if [ "$1 $2" = "auth git-credential" ]; then\n'
                '  printf "username=fixture\\npass"; printf "word="; '
                "cat /tmp/fixture-token; echo; exit 0\n"
                "fi\nexit 1\n",
                encoding="utf-8",
            )
            fake_gh.chmod(0o755)
            key, cert = base / "key.pem", base / "cert.pem"
            subprocess.run(  # noqa: S603
                [
                    shutil.which("openssl") or "",
                    "req",
                    "-x509",
                    "-newkey",
                    "rsa:2048",
                    "-nodes",
                    "-days",
                    "1",
                    "-subj",
                    "/CN=localhost",
                    "-addext",
                    "subjectAltName=DNS:localhost",
                    "-keyout",
                    str(key),
                    "-out",
                    str(cert),
                ],
                check=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            server = http.server.HTTPServer(("localhost", 0), Handler)
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.load_cert_chain(cert, key)
            server.socket = context.wrap_socket(server.socket, server_side=True)
            worker = threading.Thread(target=server.serve_forever, daemon=True)
            worker.start()
            root_fd = os.open(linked, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            read_fd, write_fd = os.pipe()
            try:
                os.write(write_fd, fixture_value + b"\n")
                os.close(write_fd)
                write_fd = -1
                args = argparse.Namespace(
                    command=[
                        "/worktree/state/tools/credential_exec.py",
                        "--credential-fd",
                        str(read_fd),
                        "git",
                        "push",
                        f"https://localhost:{server.server_port}/repo.git",
                        "HEAD:refs/heads/fixture",
                    ],
                    command_class="git-publication",
                    credential_fd=read_fd,
                    _envelope_worktree=str(linked),
                    _envelope_worktree_fd=root_fd,
                    _envelope_state_root=str(state),
                    _envelope_read_scope=["state:tools/gh"],
                    _envelope_write_scope=[],
                    _envelope_git_metadata=True,
                    _envelope_network=True,
                )
                command = sandboxed_envelope_command(args)
                payload = json.loads(command[4])
                payload["command"].extend(["--setenv", "PATH", "/worktree/state/tools:/usr/bin"])
                fixture_ca = "/tmp/fixture-ca.pem"  # noqa: S108 -- private sandbox tmpfs.
                payload["command"].extend(["--ro-bind", str(cert), fixture_ca])
                payload["command"].extend(["--setenv", "SSL_CERT_FILE", fixture_ca])
                payload["command"].extend(["--setenv", "GIT_SSL_CAINFO", fixture_ca])
                command[4] = json.dumps(payload)
                for checkout in (linked, product):
                    with self.subTest(checkout=checkout.name):
                        observed.clear()
                        posted.clear()
                        checkout_fd = (
                            root_fd
                            if checkout == linked
                            else os.open(product, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
                        )
                        token_fd = read_fd
                        if checkout == product:
                            token_fd, new_write_fd = os.pipe()
                            os.write(new_write_fd, fixture_value + b"\n")
                            os.close(new_write_fd)
                            args._envelope_worktree = str(product)
                            args._envelope_worktree_fd = checkout_fd
                            args.credential_fd = token_fd
                            args.command[2] = str(token_fd)
                            command = sandboxed_envelope_command(args)
                            payload = json.loads(command[4])
                            payload["command"].extend(
                                ["--setenv", "PATH", "/worktree/state/tools:/usr/bin"]
                            )
                            payload["command"].extend(["--ro-bind", str(cert), fixture_ca])
                            payload["command"].extend(["--setenv", "SSL_CERT_FILE", fixture_ca])
                            payload["command"].extend(["--setenv", "GIT_SSL_CAINFO", fixture_ca])
                            command[4] = json.dumps(payload)
                        try:
                            result = subprocess.run(  # noqa: S603
                                command,
                                pass_fds=(checkout_fd, token_fd),
                                capture_output=True,
                                check=False,
                                timeout=20,
                            )
                            self.assertIn(expected, observed, result.stderr.decode())
                            self.assertTrue(posted, result.stderr.decode())
                            self.assertEqual(0, result.returncode, result.stderr.decode())
                            self.assertNotIn(fixture_value, result.stdout + result.stderr)
                        finally:
                            if checkout == product:
                                os.close(checkout_fd)
                                os.close(token_fd)
            finally:
                os.close(root_fd)
                os.close(read_fd)
                if write_fd >= 0:
                    os.close(write_fd)
                server.shutdown()
                worker.join(timeout=5)
                server.server_close()

    def test_network_only_handoff_executes_in_real_sandbox(self) -> None:
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "tools").mkdir()
            helper = Path(__file__).resolve().parents[1] / "tools" / "credential_exec.py"
            shutil.copy2(helper, root / "tools" / "credential_exec.py")
            fake_gh = root / "gh"
            fake_gh.write_text(
                "#!/usr/bin/env python3\n"
                "import sys\n"
                'if sys.argv[1:] == ["auth", "login", "--with-token"]:\n'
                '    raise SystemExit(0 if sys.stdin.buffer.read() == b"fixture-value\\n" else 1)\n'
                "raise SystemExit(2)\n",
                encoding="utf-8",
            )
            fake_gh.chmod(0o755)
            for value, expected in ((b"fixture-value\n", 0), (b"wrong-value\n", 1)):
                with self.subTest(valid=expected == 0):
                    read_fd, write_fd = os.pipe()
                    try:
                        os.write(write_fd, value)
                        os.close(write_fd)
                        write_fd = -1
                        args = argparse.Namespace(
                            command=[
                                "/worktree/state/tools/credential_exec.py",
                                "--credential-fd",
                                str(read_fd),
                                "sh",
                                "-c",
                                "test ! -e /proc/self/fd/$1 && echo handoff-complete",
                                "sh",
                                str(read_fd),
                            ],
                            command_class="network-only",
                            credential_fd=read_fd,
                            _envelope_worktree=str(root),
                            _envelope_write_scope=[],
                            _envelope_read_scope=[],
                            _envelope_git_metadata=False,
                            _envelope_network=True,
                            _envelope_state_root=str(root),
                        )
                        command = sandboxed_envelope_command(args)
                        payload = json.loads(command[4])
                        payload["command"].extend(
                            [
                                "--dir",
                                "/fixture-bin",
                                "--ro-bind",
                                str(fake_gh),
                                "/fixture-bin/gh",
                                "--setenv",
                                "PATH",
                                "/fixture-bin:/usr/bin",
                            ]
                        )
                        command[4] = json.dumps(payload)
                        result = subprocess.run(  # noqa: S603
                            command,
                            check=False,
                            pass_fds=(read_fd,),
                            capture_output=True,
                            timeout=15,
                        )
                        self.assertEqual(expected, result.returncode, result.stderr.decode())
                        self.assertNotIn(value.strip(), result.stdout + result.stderr)
                        self.assertEqual(expected == 0, b"handoff-complete" in result.stdout)
                    finally:
                        os.close(read_fd)
                        if write_fd >= 0:
                            os.close(write_fd)

    def test_publication_handoff_executes_in_real_sandbox(self) -> None:
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "tools").mkdir()
            (root / "results").mkdir()
            helper = Path(__file__).resolve().parents[1] / "tools" / "credential_exec.py"
            shutil.copy2(helper, root / "tools" / "credential_exec.py")
            fake_gh = root / "tools" / "gh"
            fake_gh.write_text(
                "#!/usr/bin/env python3\n"
                "import os, sys\n"
                "from pathlib import Path\n"
                'if sys.argv[1:] == ["auth", "login", "--with-token"]:\n'
                "    raise SystemExit(0 if sys.stdin.buffer.read() == "
                'b"fixture-value\\n" else 1)\n'
                'Path("results/completed").write_text("ok")\n'
                "raise SystemExit(0 if not os.path.exists("
                '"/proc/self/fd/" + sys.argv[1]) else 2)\n',
                encoding="utf-8",
            )
            fake_gh.chmod(0o755)
            read_fd, write_fd = os.pipe()
            try:
                os.write(write_fd, b"fixture-value\n")
                os.close(write_fd)
                write_fd = -1
                fd = str(read_fd)
                args = argparse.Namespace(
                    command=[
                        "/worktree/state/tools/credential_exec.py",
                        "--credential-fd",
                        fd,
                        "tools/gh",
                        fd,
                    ],
                    command_class="git-publication",
                    credential_fd=read_fd,
                    _envelope_worktree=str(root),
                    _envelope_write_scope=["results"],
                    _envelope_read_scope=["tools"],
                    _envelope_network=True,
                    _envelope_state_root=str(root),
                )
                command = sandboxed_envelope_command(args)
                # The sandbox sees the fake gh in its admitted read-only tool scope.
                payload = json.loads(command[4])
                payload["command"].extend(["--setenv", "PATH", "/worktree/product/tools:/usr/bin"])
                command[4] = json.dumps(payload)
                result = subprocess.run(  # noqa: S603
                    command, check=False, pass_fds=(read_fd,), capture_output=True, timeout=15
                )
                self.assertEqual(0, result.returncode, result.stderr.decode())
                self.assertNotIn(b"fixture-value", result.stdout + result.stderr)
                self.assertEqual("ok", (root / "results" / "completed").read_text())
                (root / "results" / "completed").unlink()
                (root / "unadmitted").mkdir()
                blocked_read, blocked_write = os.pipe()
                try:
                    os.write(blocked_write, b"fixture-value\n")
                    os.close(blocked_write)
                    blocked_write = -1
                    args.credential_fd = blocked_read
                    args.command = [
                        "/worktree/state/tools/credential_exec.py",
                        "--credential-fd",
                        str(blocked_read),
                        "sh",
                        "-c",
                        "touch unadmitted/blocked",
                    ]
                    blocked = sandboxed_envelope_command(args)
                    payload = json.loads(blocked[4])
                    payload["command"].extend(
                        ["--setenv", "PATH", "/worktree/product/tools:/usr/bin"]
                    )
                    blocked[4] = json.dumps(payload)
                    result = subprocess.run(  # noqa: S603
                        blocked,
                        check=False,
                        pass_fds=(blocked_read,),
                        capture_output=True,
                        timeout=15,
                    )
                    self.assertNotEqual(0, result.returncode)
                    self.assertFalse((root / "unadmitted" / "blocked").exists())
                finally:
                    os.close(blocked_read)
                    if blocked_write >= 0:
                        os.close(blocked_write)
                bad_read, bad_write = os.pipe()
                try:
                    os.write(bad_write, b"incorrect\n")
                    os.close(bad_write)
                    bad_write = -1
                    bad_fd = str(bad_read)
                    args.credential_fd = bad_read
                    args.command = [
                        "/worktree/state/tools/credential_exec.py",
                        "--credential-fd",
                        bad_fd,
                        "tools/gh",
                        bad_fd,
                    ]
                    denied = sandboxed_envelope_command(args)
                    payload = json.loads(denied[4])
                    payload["command"].extend(
                        ["--setenv", "PATH", "/worktree/product/tools:/usr/bin"]
                    )
                    denied[4] = json.dumps(payload)
                    failure = subprocess.run(  # noqa: S603
                        denied, check=False, pass_fds=(bad_read,), capture_output=True, timeout=15
                    )
                    self.assertNotEqual(0, failure.returncode)
                    self.assertFalse((root / "results" / "completed").exists())
                    self.assertNotIn(b"incorrect", failure.stdout + failure.stderr)
                finally:
                    os.close(bad_read)
                    if bad_write >= 0:
                        os.close(bad_write)
            finally:
                os.close(read_fd)
                if write_fd >= 0:
                    os.close(write_fd)

    def command(
        self, root: Path, shell: str, scope: list[str], read_scope: list[str] | None = None
    ) -> list[str]:
        args = argparse.Namespace(
            command=["sh", "-ceu", shell],
            _envelope_worktree=str(root),
            _envelope_write_scope=scope,
            _envelope_read_scope=[] if read_scope is None else read_scope,
        )
        return sandboxed_envelope_command(args)

    def test_shell_can_write_only_declared_path_scope(self) -> None:
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "src").mkdir()
            (root / "outside").mkdir()
            allowed = subprocess.run(  # noqa: S603 -- fixed test argv exercises Bubblewrap.
                self.command(root, "touch src/allowed", ["src"]), check=False
            )
            self.assertEqual(0, allowed.returncode)
            self.assertTrue((root / "src" / "allowed").exists())
            denied = subprocess.run(  # noqa: S603 -- fixed test argv exercises Bubblewrap.
                self.command(root, "touch outside/forbidden", ["src"]), check=False
            )
            self.assertNotEqual(0, denied.returncode)
            self.assertFalse((root / "outside" / "forbidden").exists())

    def test_symlink_absolute_and_child_process_escapes_stay_read_only(self) -> None:
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "src"
            outside = root / "outside"
            source.mkdir()
            outside.mkdir()
            (source / "escape").symlink_to("../outside")
            for shell in (
                "touch src/escape/symlink-escape",
                f"touch {outside / 'absolute-escape'}",
                "python -c \"from pathlib import Path; Path('outside/child-escape').touch()\"",
            ):
                result = subprocess.run(  # noqa: S603 -- fixed test argv exercises Bubblewrap.
                    self.command(root, shell, ["src"]), check=False
                )
                self.assertNotEqual(0, result.returncode, shell)
            self.assertFalse((outside / "symlink-escape").exists())
            self.assertFalse((outside / "absolute-escape").exists())
            self.assertFalse((outside / "child-escape").exists())

    def test_read_only_mount_cannot_be_hard_linked_into_writable_mount(self) -> None:
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "src"
            fixtures = root / "fixtures"
            source.mkdir()
            fixtures.mkdir()
            protected = fixtures / "protected"
            protected.write_text("unchanged", encoding="utf-8")
            result = subprocess.run(  # noqa: S603 -- fixed test argv exercises Bubblewrap.
                self.command(
                    root,
                    "ln fixtures/protected src/alias && printf changed > src/alias",
                    ["src"],
                    ["fixtures"],
                ),
                check=False,
            )
            self.assertNotEqual(0, result.returncode)
            self.assertEqual("unchanged", protected.read_text(encoding="utf-8"))
            self.assertFalse((source / "alias").exists())

    def test_read_and_test_classes_receive_no_writable_paths(self) -> None:
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "src").mkdir()
            readable = subprocess.run(  # noqa: S603 -- fixed test argv exercises Bubblewrap.
                self.command(root, "test -d src", [], ["src"]), check=False
            )
            self.assertEqual(0, readable.returncode)
            result = subprocess.run(  # noqa: S603 -- fixed test argv exercises Bubblewrap.
                self.command(root, "touch src/forbidden", [], ["src"]), check=False
            )
            self.assertNotEqual(0, result.returncode)
            self.assertFalse((root / "src" / "forbidden").exists())

    def test_process_has_no_inherited_environment_or_network_route(self) -> None:
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "src").mkdir()
            shell = 'test -z "${EXECUTION_ENVELOPE_SECRET-}" && test -z "$(sed 1d /proc/net/route)"'
            with patch.dict(os.environ, {"EXECUTION_ENVELOPE_SECRET": "host-secret"}):
                result = subprocess.run(  # noqa: S603 -- fixed test argv exercises Bubblewrap.
                    self.command(root, shell, [], ["src"]), check=False
                )
            self.assertEqual(0, result.returncode)

    def test_mount_builder_rejects_missing_and_symlinked_scope(self) -> None:
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "source").mkdir()
            (root / "outside").mkdir()
            (root / "source" / "link").symlink_to("../outside")
            self.assertEqual(root / "source", envelope_scope_path(root, "source"))
            with self.assertRaisesRegex(RuntimeError, "unavailable"):
                envelope_scope_path(root, "missing")
            with self.assertRaisesRegex(RuntimeError, "symlink"):
                envelope_scope_path(root, "source/link")
            with self.assertRaisesRegex(RuntimeError, "unsafe"):
                envelope_scope_path(root, "../outside")
            mounts = envelope_sandbox_mounts(root, ["source"], [])
            self.assertEqual([("source", root / "source", "--ro-bind")], mounts)

    def test_opened_scope_descriptor_survives_path_replacement(self) -> None:
        """A later replacement cannot change the already-open mount source."""
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "source"
            outside = root / "outside"
            source.mkdir()
            outside.mkdir()
            (source / "identity").write_text("original", encoding="utf-8")
            (outside / "identity").write_text("attacker", encoding="utf-8")
            descriptor = _open_scope_path(root, "source")
            try:
                source.rename(root / "replaced")
                source.symlink_to(outside)
                self.assertEqual(
                    "original",
                    Path(f"/proc/self/fd/{descriptor}/identity").read_text(encoding="utf-8"),
                )
            finally:
                os.close(descriptor)

    def test_inherited_worktree_descriptor_survives_prelaunch_replacement(self) -> None:
        """The helper mounts the admitted descriptor, not its later pathname."""
        with TemporaryDirectory() as temporary:
            parent = Path(temporary)
            root = parent / "candidate"
            (root / "src").mkdir(parents=True)
            (root / "src" / "marker").write_text("original", encoding="utf-8")
            descriptor = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                args = argparse.Namespace(
                    command=["sh", "-ceu", 'test "$(cat src/marker)" = original'],
                    _envelope_worktree=str(root),
                    _envelope_worktree_fd=descriptor,
                    _envelope_write_scope=[],
                    _envelope_read_scope=["src"],
                )
                command = sandboxed_envelope_command(args)
                root.rename(parent / "parked")
                (root / "src").mkdir(parents=True)
                (root / "src" / "marker").write_text("replacement", encoding="utf-8")
                result = subprocess.run(  # noqa: S603 -- fixed test argv exercises descriptor passing.
                    command, check=False, pass_fds=(descriptor,)
                )
                self.assertEqual(0, result.returncode)
            finally:
                os.close(descriptor)
