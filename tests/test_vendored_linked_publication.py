# Copyright (C) Huawei Technologies Co., Ltd. 2026. All rights reserved.
# SPDX-License-Identifier: MIT
"""Exercise linked-worktree publication through a vendored coordinator CLI."""

from __future__ import annotations

import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from tools import execution_envelope, handoffctl, vendor

ROOT = Path(__file__).resolve().parents[1]


@unittest.skipUnless(shutil.which("bwrap") and shutil.which("git"), "requires git and bubblewrap")
class VendoredLinkedPublicationTests(unittest.TestCase):
    def test_vendored_cli_runs_fenced_linked_publication(self) -> None:  # noqa: C901
        with TemporaryDirectory() as temporary:
            base = Path(temporary)
            base.chmod(0o700)
            state, product, linked = (base / name for name in ("state", "product", "linked"))
            state.mkdir()
            product.mkdir()
            for repo, origin in (
                (state, "https://github.com/owner/state.git"),
                (product, "https://github.com/owner/product.git"),
            ):
                subprocess.run(["git", "init", "-q", str(repo)], check=True)  # noqa: S603, S607
                for args in (
                    ["config", "user.name", "Fixture"],
                    ["config", "user.email", "fixture@example.invalid"],
                    ["config", "commit.gpgsign", "false"],
                    ["remote", "add", "origin", origin],
                ):
                    subprocess.run(["git", "-C", str(repo), *args], check=True)  # noqa: S603, S607
            subprocess.run(  # noqa: S603
                ["/usr/bin/git", "-C", str(product), "commit", "--allow-empty", "-qm", "base"],
                check=True,
            )
            subprocess.run(  # noqa: S603
                [
                    "/usr/bin/git",
                    "-C",
                    str(product),
                    "worktree",
                    "add",
                    "-qb",
                    "selected",
                    str(linked),
                ],
                check=True,
            )
            remote = base / "remote.git"
            subprocess.run(["git", "init", "--bare", "-q", str(remote)], check=True)  # noqa: S603, S607
            subprocess.run(  # noqa: S603
                ["/usr/bin/git", "-C", str(product), "push", str(remote), "HEAD:refs/heads/main"],
                check=True,
            )
            subprocess.run(  # noqa: S603
                [
                    "/usr/bin/git",
                    "-C",
                    str(product),
                    "fetch",
                    str(remote),
                    "refs/heads/main:refs/remotes/origin/main",
                ],
                check=True,
            )
            (linked / "source").mkdir()
            with patch("builtins.print"):
                vendor.sync(ROOT, state, f"v{handoffctl.COORDINATOR_VERSION}", "1" * 40)
            cli = [sys.executable, str(state / "tools/handoffctl.py")]
            initialized = subprocess.run(  # noqa: S603
                [
                    *cli,
                    "init",
                    "--state-repository",
                    "owner/state",
                    "--product-repository",
                    "owner/product",
                    "--project-name",
                    "fixture",
                    "--project-title",
                    "Fixture",
                    "--backend",
                    "git",
                ],
                cwd=state,
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(0, initialized.returncode, initialized.stdout + initialized.stderr)
            runtime = state / ".runtime"
            runtime.mkdir(exist_ok=True)
            (runtime / "config.json").write_text(
                json.dumps(
                    {
                        "projects_root": str(base),
                        "product_worktree": "product",
                        "github_repository": "owner/product",
                        "push_enabled": False,
                    }
                )
            )
            spec = json.loads((ROOT / "examples/task-specs/AR-0070.json").read_text())
            spec["spec_ref"] = "spec.json"
            (state / "spec.json").write_text(json.dumps(spec))
            envelope = {
                "schema_version": 2,
                "envelope_id": "AR-0001-e1",
                "envelope_revision": 1,
                "task": "AR-0001",
                "task_revision": 1,
                "spec_ref": "spec.json",
                "spec_revision": 1,
                "outputs": [{"id": "output", "description": "bounded output"}],
                "non_goals": ["preserve restrictions"],
                "path_scope": {
                    "read": ["product:source"],
                    "write": ["product:source"],
                },
                "command_classes": {"git-publication": {"allowed": True, "timeout_seconds": 60}},
                "capabilities": {"network": {"allowed": True}, "git_metadata": {"allowed": True}},
                "evidence": [{"id": "tests", "class": "contract-test", "required": True}],
                "stop_conditions": [{"id": "scope", "kind": "deny"}],
            }
            meta = {
                "schema_version": 1,
                "id": "AR-0001",
                "title": "Fixture task",
                "status": "in_progress",
                "priority": "P1",
                "summary": "Fixture.",
                "next_action": "Test publication.",
                "task_revision": 1,
                "updated_at": "2026-09-03T20:00:00+00:00",
                "owner": "fixture-worker",
                "claim_expires": "2099-01-01T00:00:00+00:00",
                "worktree_key": "linked",
                "branch": "selected",
                "checkpoint_commit": subprocess.check_output(  # noqa: S603
                    ["/usr/bin/git", "-C", str(linked), "rev-parse", "HEAD"], text=True
                ).strip(),
                "plan": "",
                "depends_on": [],
                "spec_ref": "spec.json",
                "spec_revision": 1,
                "execution_envelope_ref": "envelopes/AR-0001-e1.json",
                "execution_envelope_revision": 1,
                "execution_envelope_task_revision": 1,
                "execution_envelope_digest": execution_envelope.canonical_digest(envelope),
                "execution_envelope": envelope,
            }
            tasks = state / "tasks"
            tasks.mkdir(exist_ok=True)
            handoffctl.write_task(tasks / "AR-0001.md", meta, "# Fixture\n")
            (state / "envelopes").mkdir(exist_ok=True)
            (state / "envelopes/AR-0001-e1.json").write_text(json.dumps(envelope))
            subprocess.run(["git", "-C", str(state), "add", "."], check=True)  # noqa: S603, S607
            subprocess.run(["git", "-C", str(state), "commit", "-qm", "fixture"], check=True)  # noqa: S603, S607
            for path in (product, linked):
                path.chmod(0o700)
            (linked / ".git").chmod(0o600)
            for directory, _directories, files in os.walk(product / ".git"):
                Path(directory).chmod(0o700)
                for filename in files:
                    (Path(directory) / filename).chmod(0o600)
            observations = base / "observations"
            observations.mkdir()
            (observations / "gh").write_text("#!/bin/sh\nprintf '[]\\n'\n")
            (observations / "gh").chmod(0o755)
            git_wrapper = observations / "git"
            git_wrapper.write_text(
                "#!/bin/sh\n"
                'if [ "$3" = ls-remote ]; then\n'
                f'  exec /usr/bin/git "$1" "$2" ls-remote "{remote}" "$5"\n'
                'fi\nexec /usr/bin/git "$@"\n'
            )
            git_wrapper.chmod(0o755)
            result = subprocess.run(  # noqa: S603
                [
                    *cli,
                    "run",
                    "--owner",
                    "fixture-worker",
                    "--timeout-seconds",
                    "60",
                    "--command-class",
                    "git-publication",
                    "--scope-path",
                    "product:source",
                    "--authorize-external-side-effects",
                    "AR-0001",
                    "--",
                    "git",
                    "-C",
                    "/worktree/product",
                    "rev-parse",
                    "--abbrev-ref",
                    "HEAD",
                ],
                cwd=state,
                env={**os.environ, "PATH": str(observations) + os.pathsep + os.environ["PATH"]},
                capture_output=True,
                text=True,
                timeout=90,
            )
            self.assertEqual(0, result.returncode, result.stdout + result.stderr)
            self.assertIn("selected", result.stdout)

            detached = subprocess.run(  # noqa: S603
                [
                    *cli,
                    "run",
                    "--owner",
                    "fixture-worker",
                    "--timeout-seconds",
                    "30",
                    "--command-class",
                    "git-publication",
                    "--scope-path",
                    "product:source",
                    "--authorize-external-side-effects",
                    "AR-0001",
                    "--",
                    "sh",
                    "-c",
                    "setsid sh -c 'sleep 2; touch /worktree/product/source/late' "
                    ">/dev/null 2>&1 & echo started",
                ],
                cwd=state,
                env={**os.environ, "PATH": str(observations) + os.pathsep + os.environ["PATH"]},
                capture_output=True,
                text=True,
                timeout=45,
            )
            self.assertEqual(0, detached.returncode, detached.stdout + detached.stderr)
            self.assertIn("started", detached.stdout.splitlines())
            time.sleep(3)
            self.assertFalse((linked / "source/late").exists())

            subprocess.run(  # noqa: S603
                ["/usr/bin/git", "-C", str(linked), "commit", "--allow-empty", "-qm", "unreviewed"],
                check=True,
            )
            for directory, _directories, files in os.walk(product / ".git/objects"):
                Path(directory).chmod(0o700)
                for filename in files:
                    (Path(directory) / filename).chmod(0o600)
            (product / ".git/refs/heads/selected").chmod(0o600)
            stale = subprocess.run(  # noqa: S603
                result.args,
                cwd=state,
                env={**os.environ, "PATH": str(observations) + os.pathsep + os.environ["PATH"]},
                capture_output=True,
                text=True,
                timeout=90,
            )
            self.assertNotEqual(0, stale.returncode)
            self.assertIn("differs from the checkpointed commit", stale.stderr)
            self.assertNotIn("execution_reservation", handoffctl.read_task(tasks / "AR-0001.md")[0])
            subprocess.run(  # noqa: S603
                [
                    "/usr/bin/git",
                    "-C",
                    str(linked),
                    "reset",
                    "--hard",
                    str(meta["checkpoint_commit"]),
                ],
                check=True,
                stdout=subprocess.DEVNULL,
            )
            (product / ".git/refs/heads/selected").chmod(0o600)

            timed_out = subprocess.run(  # noqa: S603
                [
                    *cli,
                    "run",
                    "--owner",
                    "fixture-worker",
                    "--timeout-seconds",
                    "10",
                    "--command-class",
                    "git-publication",
                    "--scope-path",
                    "product:source",
                    "--authorize-external-side-effects",
                    "AR-0001",
                    "--",
                    "sh",
                    "-c",
                    "echo started; setsid sleep 60 & wait",
                ],
                cwd=state,
                env={
                    **os.environ,
                    "PATH": str(observations) + os.pathsep + os.environ["PATH"],
                    "TMPDIR": str(base),
                },
                capture_output=True,
                text=True,
                timeout=45,
            )
            self.assertNotEqual(0, timed_out.returncode, timed_out.stdout + timed_out.stderr)
            self.assertIn("termination is unconfirmed", timed_out.stderr)
            self.assertIn("started", timed_out.stdout.splitlines())
            self.assertEqual(1, len(list(base.glob(".handoff-git-parent-*"))))
            self.assertIn("execution_reservation", handoffctl.read_task(tasks / "AR-0001.md")[0])
            self.assertTrue((product / ".git/worktrees/linked/HEAD.lock").exists())
            self.assertTrue((product / ".git/refs/heads/selected.lock").exists())

            # Fixture-only cleanup after observing that this invocation has stopped;
            # production recovery additionally requires operator process inspection.
            for path in base.glob(".handoff-git-parent-*"):
                shutil.rmtree(path)
            (product / ".git/worktrees/linked/HEAD.lock").unlink()
            (product / ".git/refs/heads/selected.lock").unlink()
            metadata, body = handoffctl.read_task(tasks / "AR-0001.md")
            metadata.pop("execution_reservation")
            handoffctl.write_task(tasks / "AR-0001.md", metadata, body)

            interrupted = subprocess.Popen(  # noqa: S603
                [
                    *cli,
                    "run",
                    "--owner",
                    "fixture-worker",
                    "--timeout-seconds",
                    "60",
                    "--command-class",
                    "git-publication",
                    "--scope-path",
                    "product:source",
                    "--authorize-external-side-effects",
                    "AR-0001",
                    "--",
                    "sh",
                    "-c",
                    "setsid sh -c 'sleep 3; touch /worktree/product/source/orphan' "
                    ">/dev/null 2>&1 & echo ready; sleep 60",
                ],
                cwd=state,
                env={
                    **os.environ,
                    "PATH": str(observations) + os.pathsep + os.environ["PATH"],
                    "TMPDIR": str(base),
                },
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                bufsize=1,
            )
            try:
                self.assertIsNotNone(interrupted.stdout)
                assert interrupted.stdout is not None
                while interrupted.stdout.readline().strip() != "ready":
                    self.assertIsNone(interrupted.poll(), "coordinator exited before readiness")
                interrupted.send_signal(signal.SIGKILL)
                interrupted.wait(timeout=10)
                time.sleep(4)
                self.assertFalse((linked / "source/orphan").exists())
                self.assertEqual(1, len(list(base.glob(".handoff-git-parent-*"))))
                self.assertTrue((product / ".git/worktrees/linked/HEAD.lock").exists())
                self.assertTrue((product / ".git/refs/heads/selected.lock").exists())
                self.assertEqual(-signal.SIGKILL, interrupted.returncode)
            finally:
                if interrupted.poll() is None:
                    interrupted.kill()
                    interrupted.wait(timeout=10)
                if interrupted.stdout:
                    interrupted.stdout.close()
                if interrupted.stderr:
                    interrupted.stderr.close()

            if os.environ.get("AWC_READ_ONLY_GH_ACCEPTANCE") == "1":
                gh = shutil.which("gh")
                if gh is None:
                    self.fail("real gh is required for read-only acceptance")
                with subprocess.Popen(  # noqa: S603
                    [gh, "auth", "token", "--hostname", "github.com"],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                ) as token_process:
                    token_stream = token_process.stdout
                    if token_stream is None:
                        self.fail("gh token pipe unavailable")
                    credential_fd = token_stream.fileno()
                    authenticated = subprocess.run(  # noqa: S603
                        [
                            *cli,
                            "run",
                            "--owner",
                            "fixture-worker",
                            "--timeout-seconds",
                            "60",
                            "--command-class",
                            "git-publication",
                            "--scope-path",
                            "product:source",
                            "--authorize-external-side-effects",
                            "--credential-fd",
                            str(credential_fd),
                            "AR-0001",
                            "--",
                            "/worktree/state/tools/credential_exec.py",
                            "--credential-fd",
                            str(credential_fd),
                            "gh",
                            "api",
                            "user",
                            "--jq",
                            ".login",
                        ],
                        cwd=state,
                        env={
                            **os.environ,
                            "PATH": str(observations) + os.pathsep + os.environ["PATH"],
                        },
                        pass_fds=(credential_fd,),
                        capture_output=True,
                        text=True,
                        timeout=90,
                    )
                    token_stream.close()
                    self.assertEqual(0, token_process.wait(timeout=10), "gh token unavailable")
                self.assertEqual(
                    0,
                    authenticated.returncode,
                    "read-only gh acceptance failed; check connectivity and authentication",
                )
                self.assertIn("martin-beck", authenticated.stdout.splitlines())

    def test_vendored_network_only_executes_without_linked_git_metadata(self) -> None:
        with TemporaryDirectory() as temporary:
            base = Path(temporary)
            base.chmod(0o700)
            state, product, linked = (base / name for name in ("state", "product", "linked"))
            state.mkdir()
            product.mkdir()
            for repo, origin in (
                (state, "https://github.com/owner/state.git"),
                (product, "https://github.com/owner/product.git"),
            ):
                subprocess.run(["git", "init", "-q", str(repo)], check=True)  # noqa: S603, S607
                for args in (
                    ["config", "user.name", "Fixture"],
                    ["config", "user.email", "fixture@example.invalid"],
                    ["config", "commit.gpgsign", "false"],
                    ["remote", "add", "origin", origin],
                ):
                    subprocess.run(["git", "-C", str(repo), *args], check=True)  # noqa: S603, S607
            subprocess.run(  # noqa: S603
                ["/usr/bin/git", "-C", str(product), "commit", "--allow-empty", "-qm", "base"],
                check=True,
            )
            subprocess.run(  # noqa: S603
                [
                    "/usr/bin/git",
                    "-C",
                    str(product),
                    "worktree",
                    "add",
                    "-qb",
                    "selected",
                    str(linked),
                ],
                check=True,
            )
            (linked / "source").mkdir()
            (linked / "source" / "item").write_text("visible", encoding="utf-8")
            nested_git = linked / "source" / "nested" / ".git"
            nested_git.mkdir(parents=True)
            (nested_git / "config").write_text("private-metadata", encoding="utf-8")
            with patch("builtins.print"):
                vendor.sync(ROOT, state, f"v{handoffctl.COORDINATOR_VERSION}", "1" * 40)
            cli = [sys.executable, str(state / "tools/handoffctl.py")]
            initialized = subprocess.run(  # noqa: S603
                [
                    *cli,
                    "init",
                    "--state-repository",
                    "owner/state",
                    "--product-repository",
                    "owner/product",
                    "--project-name",
                    "fixture",
                    "--project-title",
                    "Fixture",
                    "--backend",
                    "git",
                ],
                cwd=state,
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(0, initialized.returncode, initialized.stdout + initialized.stderr)
            runtime = state / ".runtime"
            runtime.mkdir(exist_ok=True)
            (runtime / "config.json").write_text(
                json.dumps(
                    {
                        "projects_root": str(base),
                        "product_worktree": "product",
                        "github_repository": "owner/product",
                        "push_enabled": False,
                    }
                )
            )
            spec = json.loads((ROOT / "examples/task-specs/AR-0070.json").read_text())
            spec["spec_ref"] = "spec.json"
            (state / "spec.json").write_text(json.dumps(spec))
            envelope = {
                "schema_version": 2,
                "envelope_id": "AR-0001-e1",
                "envelope_revision": 1,
                "task": "AR-0001",
                "task_revision": 1,
                "spec_ref": "spec.json",
                "spec_revision": 1,
                "outputs": [{"id": "output", "description": "bounded output"}],
                "non_goals": ["preserve restrictions"],
                "path_scope": {"read": ["product:source"], "write": ["product:source"]},
                "command_classes": {
                    "network-only": {"allowed": True, "timeout_seconds": 60},
                    "git-publication": {"allowed": True, "timeout_seconds": 60},
                },
                "capabilities": {"network": {"allowed": True}, "git_metadata": {"allowed": True}},
                "evidence": [{"id": "tests", "class": "contract-test", "required": True}],
                "stop_conditions": [{"id": "scope", "kind": "deny"}],
            }
            meta = {
                "schema_version": 1,
                "id": "AR-0001",
                "title": "Fixture task",
                "status": "in_progress",
                "priority": "P1",
                "summary": "Fixture.",
                "next_action": "Test network admission.",
                "task_revision": 1,
                "updated_at": "2026-09-03T20:00:00+00:00",
                "owner": "fixture-worker",
                "claim_expires": "2099-01-01T00:00:00+00:00",
                "worktree_key": "linked",
                "branch": "selected",
                "plan": "",
                "depends_on": [],
                "spec_ref": "spec.json",
                "spec_revision": 1,
                "execution_envelope_ref": "envelopes/AR-0001-e1.json",
                "execution_envelope_revision": 1,
                "execution_envelope_task_revision": 1,
                "execution_envelope_digest": execution_envelope.canonical_digest(envelope),
                "execution_envelope": envelope,
            }
            tasks = state / "tasks"
            tasks.mkdir(exist_ok=True)
            handoffctl.write_task(tasks / "AR-0001.md", meta, "# Fixture\n")
            (state / "envelopes").mkdir(exist_ok=True)
            (state / "envelopes/AR-0001-e1.json").write_text(json.dumps(envelope))
            subprocess.run(["git", "-C", str(state), "add", "."], check=True)  # noqa: S603, S607
            subprocess.run(["git", "-C", str(state), "commit", "-qm", "fixture"], check=True)  # noqa: S603, S607
            (product / ".git").chmod(0o770)
            observations = base / "observations"
            observations.mkdir()
            (observations / "gh").write_text("#!/bin/sh\nprintf '[]\\n'\n")
            (observations / "gh").chmod(0o755)
            head = subprocess.check_output(  # noqa: S603
                ["/usr/bin/git", "-C", str(product), "rev-parse", "HEAD"], text=True
            ).strip()
            subprocess.run(  # noqa: S603
                [
                    "/usr/bin/git",
                    "-C",
                    str(product),
                    "update-ref",
                    "refs/remotes/origin/main",
                    head,
                ],
                check=True,
            )
            git_wrapper = observations / "git"
            git_wrapper.write_text(
                "#!/bin/sh\n"
                'if [ "$3" = ls-remote ]; then\n'
                f"  printf '{head}\\trefs/heads/main\\n'; exit 0\n"
                "fi\n"
                'exec /usr/bin/git "$@"\n'
            )
            git_wrapper.chmod(0o755)
            environment = {
                **os.environ,
                "PATH": str(observations) + os.pathsep + os.environ["PATH"],
            }
            command = [
                *cli,
                "run",
                "--owner",
                "fixture-worker",
                "--timeout-seconds",
                "60",
                "--command-class",
                "network-only",
                "--authorize-external-side-effects",
                "AR-0001",
                "--",
                "sh",
                "-c",
                "test ! -e /worktree/product/source/nested/.git/config "
                "&& test ! -e /worktree/product/source/item && test ! -e /worktree/product/.git",
            ]
            result = subprocess.run(  # noqa: S603
                command, cwd=state, env=environment, capture_output=True, text=True, timeout=90
            )
            self.assertEqual(0, result.returncode, result.stdout + result.stderr)
            task, _ = handoffctl.read_task(tasks / "AR-0001.md")
            self.assertNotIn("execution_reservation", task)
            rejected = subprocess.run(  # noqa: S603
                [
                    *cli,
                    "run",
                    "--owner",
                    "fixture-worker",
                    "--timeout-seconds",
                    "60",
                    "--command-class",
                    "git-publication",
                    "--scope-path",
                    "product:source",
                    "--authorize-external-side-effects",
                    "AR-0001",
                    "--",
                    "true",
                ],
                cwd=state,
                env=environment,
                capture_output=True,
                text=True,
                timeout=90,
            )
            self.assertNotEqual(0, rejected.returncode)
            self.assertNotIn("execution_reservation", handoffctl.read_task(tasks / "AR-0001.md")[0])

            with socket.socket() as listener:
                listener.bind(("127.0.0.1", 0))
                listener.listen()
                listener.settimeout(4)
                port = listener.getsockname()[1]
                descendant = subprocess.run(  # noqa: S603
                    [
                        *cli,
                        "run",
                        "--owner",
                        "fixture-worker",
                        "--timeout-seconds",
                        "10",
                        "--command-class",
                        "network-only",
                        "--authorize-external-side-effects",
                        "AR-0001",
                        "--",
                        "sh",
                        "-c",
                        "setsid sh -c 'sleep 2; curl -s http://127.0.0.1:"
                        f"{port}' >/dev/null 2>&1 & echo started",
                    ],
                    cwd=state,
                    env=environment,
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                self.assertEqual(0, descendant.returncode, descendant.stdout + descendant.stderr)
                self.assertIn("started", descendant.stdout.splitlines())
                with self.assertRaises(TimeoutError):
                    listener.accept()


if __name__ == "__main__":
    unittest.main()
