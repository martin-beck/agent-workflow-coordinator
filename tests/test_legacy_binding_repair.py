# Copyright (C) Huawei Technologies Co., Ltd. 2026. All rights reserved.
# SPDX-License-Identifier: MIT

import argparse
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tools import execution_envelope
from tools import handoffctl as h
from tools import worktree_binding_recovery as recovery


def bound_envelope() -> dict[str, object]:
    envelope = {
        "schema_version": 1,
        "envelope_id": "AR-0001-e1",
        "envelope_revision": 1,
        "task": "AR-0001",
        "task_revision": 1,
        "spec_ref": "spec.json",
        "spec_revision": 1,
        "outputs": [{"id": "output", "description": "bounded output"}],
        "non_goals": ["no expansion"],
        "path_scope": {"read": ["src"], "write": ["src"]},
        "command_classes": {"test": {"allowed": True}},
        "evidence": [{"id": "tests", "class": "contract-test", "required": True}],
        "stop_conditions": [{"id": "stop", "kind": "deny"}],
    }
    return {
        "execution_envelope_ref": "envelopes/AR-0001-e1.json",
        "execution_envelope_revision": 1,
        "execution_envelope_task_revision": 1,
        "execution_envelope_digest": execution_envelope.canonical_digest(envelope),
        "execution_envelope": envelope,
    }


class LegacyBindingRepairTests(unittest.TestCase):
    def setUp(self) -> None:
        self.args = argparse.Namespace(
            expected_revision=4, worktree_key="legacy-key", note="verified stale"
        )
        self.meta = {
            "task_revision": 4,
            "status": "open",
            "owner": "",
            "claim_expires": "",
            "branch": "",
            "worktree_key": "legacy-key",
        }

    def test_exact_match_clears_only_key(self) -> None:
        h.apply_repair_legacy_binding(self.args, self.meta, [])
        self.assertEqual("", self.meta["worktree_key"])
        self.assertEqual("open", self.meta["status"])

    def test_hostile_inputs_rejected(self) -> None:
        for replacement, message in (
            ({"expected_revision": 3}, "stale revision"),
            ({"worktree_key": "other"}, "does not match"),
            ({"worktree_key": "../escape"}, "does not match"),
            ({"note": ""}, "note"),
        ):
            value = dict(self.meta)
            value.update({"worktree_key": "legacy-key"})
            args = argparse.Namespace(**{**vars(self.args), **replacement})
            with self.assertRaisesRegex(RuntimeError, message):
                h.apply_repair_legacy_binding(args, value, [])

    def test_state_preconditions_rejected(self) -> None:
        for replacement, message in (
            ({"branch": "repair/old"}, "empty legacy branch"),
            (
                {"status": "in_progress", "owner": "worker", "claim_expires": "future"},
                "inactive, unowned",
            ),
        ):
            value = dict(self.meta)
            value.update(replacement)
            with self.assertRaisesRegex(RuntimeError, message):
                h.apply_repair_legacy_binding(self.args, value, [])

    def test_completed_history_can_clear_its_exact_stale_key(self) -> None:
        value = {**self.meta, "status": "done", "branch": "legacy/completed"}
        h.apply_repair_legacy_binding(self.args, value, [])
        self.assertEqual("", value["worktree_key"])
        self.assertEqual("legacy/completed", value["branch"])


class CompleteBindingRecoveryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.args = argparse.Namespace(
            expected_revision=4,
            old_branch="feature/old",
            old_worktree_key="old-worker",
            branch="",
            worktree_key="",
            note="verified inactive",
        )
        self.meta = {
            "id": "AR-0001",
            "task_revision": 4,
            "status": "open",
            "owner": "",
            "claim_expires": "",
            "branch": "feature/old",
            "worktree_key": "old-worker",
        }

    def test_exact_identity_clears_and_audits(self) -> None:
        note = h.apply_recover_worktree_binding(self.args, self.meta, [])
        self.assertEqual(("", ""), (self.meta["branch"], self.meta["worktree_key"]))
        self.assertIn("old-worker on feature/old", note)
        self.assertIn("verified inactive", note)

    def test_replacement_and_conflict(self) -> None:
        args = argparse.Namespace(
            **{**vars(self.args), "branch": "feature/new", "worktree_key": "new-worker"}
        )
        conflict = {
            "id": "AR-0002",
            "status": "in_progress",
            "branch": "feature/new",
            "worktree_key": "other",
        }
        with self.assertRaisesRegex(RuntimeError, "conflicts"):
            h.apply_recover_worktree_binding(args, dict(self.meta), [(h.ROOT, conflict, "")])
        with patch.object(recovery, "require_product_worktree"):
            h.apply_recover_worktree_binding(args, self.meta, [])
        self.assertEqual(
            ("feature/new", "new-worker"), (self.meta["branch"], self.meta["worktree_key"])
        )

    def test_invalid_inputs_preserve_metadata(self) -> None:
        for change in (
            {"expected_revision": 3},
            {"old_branch": "wrong"},
            {"old_worktree_key": "wrong"},
            {"branch": "feature/new"},
            {"worktree_key": "new-worker"},
            {"branch": "feature/old", "worktree_key": "old-worker"},
            {"note": ""},
            {"note": "x" * 501},
            {"note": "line one\nline two"},
            {"note": "pass" + "word=fixture-secret"},
        ):
            value = dict(self.meta)
            with self.subTest(change=change), self.assertRaises(RuntimeError):
                h.apply_recover_worktree_binding(
                    argparse.Namespace(**{**vars(self.args), **change}), value, []
                )
            self.assertEqual(self.meta, value)

    def test_complete_audit_rejects_private_identity(self) -> None:
        branch = "feature/ai" + "-ws"
        value = {**self.meta, "branch": branch}
        args = argparse.Namespace(**{**vars(self.args), "old_branch": branch})
        with self.assertRaisesRegex(RuntimeError, "audit must be privacy-safe"):
            h.apply_recover_worktree_binding(args, value, [])
        self.assertEqual(branch, value["branch"])

    def test_recovered_envelope_requires_nonwidening_successor(self) -> None:
        binding = bound_envelope()
        value = {**self.meta, **binding}
        h.apply_recover_worktree_binding(self.args, value, [])
        value.update(
            status="in_progress",
            owner="worker",
            claim_expires="2099-01-01T00:00:00+00:00",
            spec_ref="spec.json",
            spec_revision=1,
        )
        old = binding["execution_envelope"]
        assert isinstance(old, dict)
        successor = {**old, "envelope_id": "AR-0001-e2", "envelope_revision": 2, "task_revision": 4}
        args = argparse.Namespace(
            task="AR-0001",
            owner="worker",
            expected_revision=4,
            envelope_ref="envelopes/AR-0001-e2.json",
            envelope_revision=2,
        )
        for field, widened in (
            ("path_scope", {"read": ["src", "tests"], "write": ["src"]}),
            ("command_classes", {"test": {"allowed": True}, "source-write": {"allowed": True}}),
            ("capabilities", {"network": {"allowed": True}}),
            ("non_goals", []),
        ):
            candidate = {**successor, field: widened}
            before = dict(value)
            with (
                self.subTest(field=field),
                patch.object(
                    h,
                    "bind_envelope_candidate",
                    return_value=(candidate, execution_envelope.canonical_digest(candidate)),
                ),
                self.assertRaisesRegex(RuntimeError, "widen|non-goals"),
            ):
                h.apply_bind_envelope(args, value)
            self.assertEqual(before, value)
        with patch.object(
            h,
            "bind_envelope_candidate",
            return_value=(successor, execution_envelope.canonical_digest(successor)),
        ):
            h.apply_bind_envelope(args, value)
        self.assertNotIn("execution_envelope_rebind_required", value)
        self.assertNotIn("execution_envelope_retired", value)

    def test_active_or_unresolved_authority_rejected(self) -> None:
        changes: tuple[dict[str, object], ...] = (
            {"status": "in_progress"},
            {"owner": "worker"},
            {"claim_expires": "future"},
            {"claim_process": {"pid": 1}},
            {"execution_reservation": {}},
            {"execution_envelope_ref": "envelopes/old.json"},
        )
        for change in changes:
            value = {**self.meta, **change}
            with self.subTest(change=change), self.assertRaises(RuntimeError):
                h.apply_recover_worktree_binding(self.args, value, [])

    def test_retirement_requires_coherent_envelope_and_preserves_audit(self) -> None:
        binding = bound_envelope()
        for field, invalid in (
            ("execution_envelope_digest", "sha256:" + "0" * 64),
            ("execution_envelope_revision", 2),
            ("execution_envelope_task_revision", 2),
            ("execution_envelope", {}),
        ):
            value = {**self.meta, **binding, field: invalid}
            before = dict(value)
            with self.subTest(field=field), self.assertRaisesRegex(RuntimeError, "incoherent"):
                h.apply_recover_worktree_binding(self.args, value, [])
            self.assertEqual(before, value)
        value = {**self.meta, **binding}
        note = h.apply_recover_worktree_binding(self.args, value, [])
        self.assertTrue(value["execution_envelope_rebind_required"])
        self.assertTrue(execution_envelope.valid_binding(value))
        self.assertIn(str(binding["execution_envelope_ref"]), note)
        self.assertIn(str(binding["execution_envelope_digest"]), note)
        with self.assertRaisesRegex(RuntimeError, "newly bound"):
            execution_envelope.require_fresh_envelope(value)
        self.assertFalse(execution_envelope.valid_binding({**value, **binding}))
        self.assertFalse(
            execution_envelope.valid_binding({**value, "execution_envelope_rebind_required": False})
        )

    def test_replacement_is_registered_product_checkout_on_exact_branch(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            product = root / "product"
            product.mkdir()

            def git(*args: str) -> None:
                subprocess.run(["git", "-C", str(product), *args], check=True, capture_output=True)  # noqa: S603, S607

            git("init", "-q")
            git(
                "-c",
                "user.name=Test",
                "-c",
                "user.email=test@example.invalid",
                "commit",
                "--allow-empty",
                "-qm",
                "fixture",
            )
            git("worktree", "add", "-qb", "feature/new", str(root / "new-worker"))
            args = argparse.Namespace(
                **{**vars(self.args), "branch": "feature/new", "worktree_key": "new-worker"}
            )
            with patch.object(
                h,
                "config",
                return_value={"projects_root": str(root), "product_worktree": "product"},
            ):
                h.apply_recover_worktree_binding(args, dict(self.meta), [])
                with patch.dict(os.environ, {"GIT_DIR": str(product / ".git")}):
                    h.apply_recover_worktree_binding(args, dict(self.meta), [])
                original = subprocess.run(  # noqa: S603
                    ["/usr/bin/git", "-C", str(product), "rev-parse", "HEAD"],
                    check=True,
                    capture_output=True,
                    text=True,
                ).stdout.strip()
                git(
                    "-c",
                    "user.name=Test",
                    "-c",
                    "user.email=test@example.invalid",
                    "commit",
                    "--allow-empty",
                    "-qm",
                    "latest task progress",
                )
                latest = subprocess.run(  # noqa: S603
                    ["/usr/bin/git", "-C", str(product), "rev-parse", "HEAD"],
                    check=True,
                    capture_output=True,
                    text=True,
                ).stdout.strip()
                task_meta = {
                    **self.meta,
                    "checkpoint_commit": latest,
                    "product_history_anchor": original,
                }
                with self.assertRaisesRegex(RuntimeError, "latest task checkpoint"):
                    h.apply_recover_worktree_binding(args, dict(task_meta), [])
                git("worktree", "add", "-qb", "feature/advanced", str(root / "advanced"), latest)
                advanced = argparse.Namespace(
                    **{**vars(args), "branch": "feature/advanced", "worktree_key": "advanced"}
                )
                h.apply_recover_worktree_binding(advanced, dict(task_meta), [])
                subprocess.run(  # noqa: S603
                    [
                        "/usr/bin/git",
                        "-C",
                        str(root / "new-worker"),
                        "-c",
                        "user.name=Test",
                        "-c",
                        "user.email=test@example.invalid",
                        "commit",
                        "--allow-empty",
                        "-qm",
                        "divergent",
                    ],
                    check=True,
                    capture_output=True,
                )
                with self.assertRaisesRegex(RuntimeError, "latest task checkpoint"):
                    h.apply_recover_worktree_binding(args, dict(task_meta), [])
                with self.assertRaisesRegex(RuntimeError, "requested branch"):
                    h.apply_recover_worktree_binding(
                        argparse.Namespace(**{**vars(args), "branch": "feature/wrong"}),
                        dict(self.meta),
                        [],
                    )
                unrelated = root / "unrelated"
                unrelated.mkdir()
                subprocess.run(  # noqa: S603
                    ["/usr/bin/git", "-C", str(unrelated), "init", "-q"],
                    check=True,
                    capture_output=True,
                )
                with self.assertRaisesRegex(RuntimeError, "configured product origin"):
                    h.apply_recover_worktree_binding(
                        argparse.Namespace(**{**vars(args), "worktree_key": "unrelated"}),
                        dict(self.meta),
                        [],
                    )
                # The product registry still lists this path and branch, but its
                # checkout now belongs to a different repository.
                worker = root / "new-worker"
                (worker / ".git").rename(worker / ".git.original")
                subprocess.run(  # noqa: S603
                    ["/usr/bin/git", "-C", str(worker), "init", "-qb", "feature/new"],
                    check=True,
                    capture_output=True,
                )
                with self.assertRaisesRegex(RuntimeError, "registered product worktree"):
                    h.apply_recover_worktree_binding(args, dict(self.meta), [])

    def test_state_checkpoint_uses_product_head_for_clone_recovery(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            product = root / "product"
            product.mkdir()

            def git(directory: Path, *args: str) -> str:
                return subprocess.run(  # noqa: S603
                    ["/usr/bin/git", "-C", str(directory), *args],
                    check=True,
                    capture_output=True,
                    text=True,
                ).stdout.strip()

            git(product, "init", "-q")
            git(
                product,
                "-c",
                "user.name=Test",
                "-c",
                "user.email=test@example.invalid",
                "commit",
                "--allow-empty",
                "-qm",
                "fixture",
            )
            git(product, "worktree", "add", "-qb", "feature/worker", str(root / "worker"))
            git(root, "clone", "-q", str(product), "clone")
            clone = root / "clone"
            git(clone, "checkout", "-qb", "feature/clone")
            git(product, "remote", "add", "origin", "https://github.com/owner/product.git")
            git(clone, "remote", "set-url", "origin", "https://github.com/owner/product.git")
            expected = git(root / "worker", "rev-parse", "HEAD")
            meta = {**self.meta, "worktree_key": "worker", "branch": "feature/worker"}
            checkpoint = argparse.Namespace(task="AR-0001", owner="worker", expected_revision=4)
            with (
                patch.object(h, "invocation_worktree", return_value=None),
                patch.object(h, "locate", return_value=(root / "task", meta, "")),
                patch.object(
                    h,
                    "config",
                    return_value={"projects_root": str(root), "product_worktree": "product"},
                ),
                patch.object(
                    h, "project_binding", return_value={"product_repository": "owner/product"}
                ),
                patch.object(h, "mutate"),
            ):
                h.cmd_checkpoint(checkpoint)
                self.assertEqual(expected, checkpoint.source_commit)
                with patch.object(
                    h, "invocation_worktree", return_value=("worker", "feature/worker")
                ):
                    h.cmd_checkpoint(checkpoint)
                    self.assertEqual(expected, checkpoint.source_commit)
                    checkpoint.migrate_legacy_state_checkpoint = "f" * 40
                    with self.assertRaisesRegex(RuntimeError, "exact retained checkpoint"):
                        h.cmd_checkpoint(checkpoint)
                    checkpoint.migrate_legacy_state_checkpoint = ""
                with (
                    patch.object(
                        h, "invocation_worktree", return_value=("other", "feature/worker")
                    ),
                    self.assertRaisesRegex(RuntimeError, "invocation worktree"),
                ):
                    h.cmd_checkpoint(checkpoint)
                replacement = argparse.Namespace(
                    **{**vars(self.args), "branch": "feature/clone", "worktree_key": "clone"}
                )
                h.apply_recover_worktree_binding(
                    replacement, {**self.meta, "checkpoint_commit": checkpoint.source_commit}, []
                )
                # The bound independent clone remains checkpointable from state.
                meta.update(worktree_key="clone", branch="feature/clone", checkpoint_commit="")
                git(
                    clone,
                    "-c",
                    "user.name=Test",
                    "-c",
                    "user.email=test@example.invalid",
                    "commit",
                    "--allow-empty",
                    "-qm",
                    "clone progress",
                )
                h.cmd_checkpoint(checkpoint)
                self.assertEqual(git(clone, "rev-parse", "HEAD"), checkpoint.source_commit)
                self.assertEqual(expected, checkpoint.product_history_anchor)
                recovery.apply_checkpoint_binding(checkpoint, meta)
                meta["checkpoint_commit"] = checkpoint.source_commit
                first_clone_commit = checkpoint.source_commit
                git(
                    clone,
                    "-c",
                    "user.name=Test",
                    "-c",
                    "user.email=test@example.invalid",
                    "commit",
                    "--allow-empty",
                    "-qm",
                    "second clone progress",
                )
                h.cmd_checkpoint(checkpoint)
                self.assertEqual(git(clone, "rev-parse", "HEAD"), checkpoint.source_commit)
                self.assertEqual(expected, checkpoint.product_history_anchor)
                recovery.apply_checkpoint_binding(checkpoint, meta)
                meta["checkpoint_commit"] = checkpoint.source_commit
                h.apply_recover_worktree_binding(
                    replacement,
                    {
                        **self.meta,
                        "checkpoint_commit": meta["checkpoint_commit"],
                        "product_history_anchor": meta["product_history_anchor"],
                    },
                    [],
                )
                # Both the older commit and a divergent branch share the trusted
                # product base but must not replace the latest task state.
                git(root, "clone", "-q", str(clone), "stale")
                stale = root / "stale"
                git(stale, "checkout", "-qb", "feature/stale", first_clone_commit)
                git(stale, "remote", "set-url", "origin", "https://github.com/owner/product.git")
                stale_args = argparse.Namespace(
                    **{**vars(self.args), "branch": "feature/stale", "worktree_key": "stale"}
                )
                latest_meta = {
                    **self.meta,
                    "checkpoint_commit": meta["checkpoint_commit"],
                    "product_history_anchor": meta["product_history_anchor"],
                }
                with self.assertRaisesRegex(RuntimeError, "latest task checkpoint"):
                    h.apply_recover_worktree_binding(stale_args, dict(latest_meta), [])
                git(
                    stale,
                    "-c",
                    "user.name=Test",
                    "-c",
                    "user.email=test@example.invalid",
                    "commit",
                    "--allow-empty",
                    "-qm",
                    "divergent clone progress",
                )
                with self.assertRaisesRegex(RuntimeError, "latest task checkpoint"):
                    h.apply_recover_worktree_binding(stale_args, dict(latest_meta), [])
                git(clone, "remote", "set-url", "origin", "https://github.com/owner/foreign.git")
                with self.assertRaisesRegex(RuntimeError, "configured product origin"):
                    h.cmd_checkpoint(checkpoint)
                git(clone, "remote", "set-url", "origin", "https://github.com/owner/product.git")
                unrelated = root / "unrelated-checkpoint"
                unrelated.mkdir()
                git(unrelated, "init", "-qb", "feature/impostor")
                git(
                    unrelated,
                    "-c",
                    "user.name=Test",
                    "-c",
                    "user.email=test@example.invalid",
                    "commit",
                    "--allow-empty",
                    "-qm",
                    "foreign history",
                )
                git(unrelated, "remote", "add", "origin", "https://github.com/owner/product.git")
                meta.update(worktree_key="unrelated-checkpoint", branch="feature/impostor")
                with self.assertRaisesRegex(RuntimeError, "descend from"):
                    h.cmd_checkpoint(checkpoint)
                meta.update(worktree_key="worker", branch="feature/worker")
                (root / "worker" / ".git").rename(root / "worker" / ".git.original")
                git(root / "worker", "init", "-qb", "feature/worker")
                with self.assertRaisesRegex(RuntimeError, "registered product worktree"):
                    h.cmd_checkpoint(checkpoint)

    def test_explicit_migration_of_legacy_state_checkpoint(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            product, state = root / "product", root / "state"
            product.mkdir()
            state.mkdir()

            def git(directory: Path, *args: str) -> str:
                return subprocess.run(  # noqa: S603
                    ["/usr/bin/git", "-C", str(directory), *args],
                    check=True,
                    capture_output=True,
                    text=True,
                ).stdout.strip()

            for repo, message in ((product, "product"), (state, "state")):
                git(repo, "init", "-q")
                git(
                    repo,
                    "-c",
                    "user.name=Test",
                    "-c",
                    "user.email=test@example.invalid",
                    "commit",
                    "--allow-empty",
                    "-qm",
                    message,
                )
            product_head = git(product, "rev-parse", "HEAD")
            legacy = git(state, "rev-parse", "HEAD")
            git(product, "worktree", "add", "-qb", "feature/worker", str(root / "worker"))
            git(root, "clone", "-q", str(product), "clone")
            git(root / "clone", "checkout", "-qb", "feature/clone")
            git(product, "remote", "add", "origin", "https://github.com/owner/product.git")
            git(
                root / "clone",
                "remote",
                "set-url",
                "origin",
                "https://github.com/owner/product.git",
            )
            meta = {
                **self.meta,
                "worktree_key": "worker",
                "branch": "feature/worker",
                "checkpoint_commit": legacy,
            }
            checkpoint = argparse.Namespace(task="AR-0001", owner="worker", expected_revision=4)
            with (
                patch.object(h, "ROOT", state),
                patch.object(h, "invocation_worktree", return_value=None),
                patch.object(h, "locate", return_value=(state / "task", meta, "")),
                patch.object(
                    h,
                    "config",
                    return_value={"projects_root": str(root), "product_worktree": "product"},
                ),
                patch.object(
                    h, "project_binding", return_value={"product_repository": "owner/product"}
                ),
                patch.object(h, "mutate"),
            ):
                for key, branch in (("worker", "feature/worker"), ("clone", "feature/clone")):
                    with self.subTest(key=key):
                        meta.update(worktree_key=key, branch=branch, checkpoint_commit=legacy)
                        checkpoint.migrate_legacy_state_checkpoint = ""
                        with self.assertRaisesRegex(RuntimeError, "latest task checkpoint"):
                            h.cmd_checkpoint(checkpoint)
                        checkpoint.migrate_legacy_state_checkpoint = product_head
                        with self.assertRaisesRegex(RuntimeError, "exact retained checkpoint"):
                            h.cmd_checkpoint(checkpoint)
                        checkpoint.migrate_legacy_state_checkpoint = legacy
                        h.cmd_checkpoint(checkpoint)
                        self.assertEqual(product_head, checkpoint.source_commit)
                        self.assertIn(legacy, checkpoint.legacy_audit)
                        self.assertEqual(legacy, meta["checkpoint_commit"])
                        recovery.apply_checkpoint_binding(checkpoint, meta)
                        with self.assertRaisesRegex(RuntimeError, "established product checkpoint"):
                            h.cmd_checkpoint(checkpoint)
                        meta.pop("product_history_anchor")
                meta["checkpoint_commit"] = product_head
                checkpoint.migrate_legacy_state_checkpoint = product_head
                with self.assertRaisesRegex(RuntimeError, "state-only checkpoint"):
                    h.cmd_checkpoint(checkpoint)

    def test_independent_clone_linked_worktree_checkpoint_identity(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            product = root / "product"
            product.mkdir()

            def git(directory: Path, *args: str) -> str:
                return subprocess.run(  # noqa: S603
                    ["/usr/bin/git", "-C", str(directory), *args],
                    check=True,
                    capture_output=True,
                    text=True,
                ).stdout.strip()

            git(product, "init", "-q")
            git(
                product,
                "-c",
                "user.name=Test",
                "-c",
                "user.email=test@example.invalid",
                "commit",
                "--allow-empty",
                "-qm",
                "fixture",
            )
            anchor = git(product, "rev-parse", "HEAD")
            git(root, "clone", "-q", str(product), "clone")
            clone, linked = root / "clone", root / "linked"
            git(product, "remote", "add", "origin", "https://github.com/owner/product.git")
            git(clone, "remote", "set-url", "origin", "https://github.com/owner/product.git")
            git(clone, "worktree", "add", "-qb", "feature/linked", str(linked))
            args = argparse.Namespace(branch="feature/linked", worktree_key="linked")
            meta = {**self.meta, "product_history_anchor": anchor, "checkpoint_commit": anchor}
            with (
                patch.object(
                    h,
                    "config",
                    return_value={"projects_root": str(root), "product_worktree": "product"},
                ),
                patch.object(
                    h, "project_binding", return_value={"product_repository": "owner/product"}
                ),
            ):
                recovery.require_product_worktree(h, args, meta)
                checkpoint = argparse.Namespace(task="AR-0001", owner="worker", expected_revision=4)
                bound = {**meta, "worktree_key": "linked", "branch": "feature/linked"}
                with (
                    patch.object(h, "invocation_worktree", return_value=None),
                    patch.object(h, "locate", return_value=(root / "task", bound, "")),
                    patch.object(h, "mutate"),
                ):
                    h.cmd_checkpoint(checkpoint)
                self.assertEqual(anchor, checkpoint.source_commit)
                with self.assertRaisesRegex(RuntimeError, "branch"):
                    recovery.require_product_worktree(
                        h, argparse.Namespace(branch="wrong", worktree_key="linked"), meta
                    )
                git(clone, "remote", "set-url", "origin", "https://github.com/owner/other.git")
                with self.assertRaisesRegex(RuntimeError, "configured product origin"):
                    recovery.require_product_worktree(h, args, meta)
                git(clone, "remote", "set-url", "origin", "https://github.com/owner/product.git")
                git(
                    product,
                    "-c",
                    "user.name=Test",
                    "-c",
                    "user.email=test@example.invalid",
                    "commit",
                    "--allow-empty",
                    "-qm",
                    "later",
                )
                later = git(product, "rev-parse", "HEAD")
                with self.assertRaisesRegex(RuntimeError, "descend from"):
                    recovery.require_product_worktree(
                        h, args, {**meta, "product_history_anchor": later}
                    )
                with self.assertRaisesRegex(RuntimeError, "latest task checkpoint"):
                    recovery.require_product_worktree(h, args, {**meta, "checkpoint_commit": later})
                backlink = clone / ".git" / "worktrees" / "linked" / "gitdir"
                original = backlink.read_text()
                backlink.write_text(str(root / "wrong" / ".git") + "\n")
                with self.assertRaises(RuntimeError):
                    recovery.require_product_worktree(h, args, meta)
                backlink.write_text(original)
                recovery.require_product_worktree(h, args, meta)

    def test_replacement_accepts_only_independent_clone_of_configured_product(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            product = root / "product"
            product.mkdir()

            def git(directory: Path, *args: str) -> None:
                subprocess.run(  # noqa: S603
                    ["/usr/bin/git", "-C", str(directory), *args], check=True, capture_output=True
                )

            git(product, "init", "-q")
            git(
                product,
                "-c",
                "user.name=Test",
                "-c",
                "user.email=test@example.invalid",
                "commit",
                "--allow-empty",
                "-qm",
                "fixture",
            )
            git(root, "clone", "-q", str(product), "independent")
            clone = root / "independent"
            git(clone, "checkout", "-qb", "feature/clone")
            git(product, "remote", "add", "origin", "https://github.com/owner/product.git")
            git(clone, "remote", "set-url", "origin", "git@github.com:owner/product.git")
            checkpoint = subprocess.run(  # noqa: S603
                ["/usr/bin/git", "-C", str(product), "rev-parse", "HEAD"],
                check=True,
                capture_output=True,
                text=True,
            ).stdout.strip()
            meta = {**self.meta, "checkpoint_commit": checkpoint}
            args = argparse.Namespace(
                **{**vars(self.args), "branch": "feature/clone", "worktree_key": "independent"}
            )
            with (
                patch.object(
                    h,
                    "config",
                    return_value={"projects_root": str(root), "product_worktree": "product"},
                ),
                patch.object(
                    h, "project_binding", return_value={"product_repository": "owner/product"}
                ),
            ):
                with self.assertRaisesRegex(RuntimeError, "durable task checkpoint"):
                    h.apply_recover_worktree_binding(args, dict(self.meta), [])
                git(
                    product,
                    "-c",
                    "user.name=Test",
                    "-c",
                    "user.email=test@example.invalid",
                    "commit",
                    "--allow-empty",
                    "-qm",
                    "later main commit",
                )
                h.apply_recover_worktree_binding(args, dict(meta), [])
                impostor = root / "impostor"
                impostor.mkdir()
                git(impostor, "init", "-q")
                git(
                    impostor,
                    "-c",
                    "user.name=Test",
                    "-c",
                    "user.email=test@example.invalid",
                    "commit",
                    "--allow-empty",
                    "-qm",
                    "unrelated fixture",
                )
                git(impostor, "checkout", "-qb", "feature/impostor")
                git(impostor, "remote", "add", "origin", "https://github.com/owner/product.git")
                with (
                    patch.dict(os.environ, {"GIT_DIR": str(product / ".git")}),
                    self.assertRaises(RuntimeError),
                ):
                    h.apply_recover_worktree_binding(
                        argparse.Namespace(
                            **{
                                **vars(args),
                                "branch": "feature/impostor",
                                "worktree_key": "impostor",
                            }
                        ),
                        dict(meta),
                        [],
                    )
                commondir = clone / ".git" / "commondir"
                commondir.write_text(str(product / ".git") + "\n")
                with self.assertRaisesRegex(RuntimeError, "configured product worktree or clone"):
                    h.apply_recover_worktree_binding(args, dict(meta), [])
                commondir.unlink()
                with self.assertRaisesRegex(RuntimeError, "descend from"):
                    h.apply_recover_worktree_binding(
                        argparse.Namespace(
                            **{
                                **vars(args),
                                "branch": "feature/impostor",
                                "worktree_key": "impostor",
                            }
                        ),
                        dict(meta),
                        [],
                    )
                git(impostor, "fetch", "-q", str(product), checkpoint)
                impostor_head = subprocess.run(  # noqa: S603
                    ["/usr/bin/git", "-C", str(impostor), "rev-parse", "HEAD"],
                    check=True,
                    capture_output=True,
                    text=True,
                ).stdout.strip()
                grafts = impostor / ".git" / "info" / "grafts"
                grafts.write_text(f"{impostor_head} {checkpoint}\n")
                with self.assertRaisesRegex(RuntimeError, "descend from"):
                    h.apply_recover_worktree_binding(
                        argparse.Namespace(
                            **{
                                **vars(args),
                                "branch": "feature/impostor",
                                "worktree_key": "impostor",
                            }
                        ),
                        dict(meta),
                        [],
                    )
                grafts.unlink()
                git(impostor, "replace", "--graft", "HEAD", checkpoint)
                with self.assertRaisesRegex(RuntimeError, "descend from"):
                    h.apply_recover_worktree_binding(
                        argparse.Namespace(
                            **{
                                **vars(args),
                                "branch": "feature/impostor",
                                "worktree_key": "impostor",
                            }
                        ),
                        dict(meta),
                        [],
                    )
                git(impostor, "replace", "-d", "HEAD")
                git(impostor, "worktree", "add", "-qb", "feature/linked", str(root / "linked"))
                grafts.write_text(f"{impostor_head} {checkpoint}\n")
                with self.assertRaisesRegex(RuntimeError, "descend from"):
                    recovery.require_checkpoint_ancestry(h, product, root / "linked", dict(meta))
                grafts.unlink()
                with self.assertRaisesRegex(RuntimeError, "requested branch"):
                    h.apply_recover_worktree_binding(
                        argparse.Namespace(**{**vars(args), "branch": "feature/wrong"}),
                        dict(meta),
                        [],
                    )
                for foreign in (
                    "https://github.com/owner/foreign.git",
                    "https://example.invalid/owner/product.git",
                    "https://github.com:8443/owner/product.git",
                ):
                    with self.subTest(foreign=foreign):
                        git(clone, "remote", "set-url", "origin", foreign)
                        with self.assertRaisesRegex(RuntimeError, "configured product origin"):
                            h.apply_recover_worktree_binding(args, dict(meta), [])


if __name__ == "__main__":
    unittest.main()
