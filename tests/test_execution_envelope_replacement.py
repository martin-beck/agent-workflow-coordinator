# Copyright (C) Huawei Technologies Co., Ltd. 2026. All rights reserved.
# SPDX-License-Identifier: MIT
"""Fail-closed successor execution-envelope replacement coverage."""

from __future__ import annotations

import argparse
import unittest
from pathlib import Path
from typing import Any, cast
from unittest.mock import patch

from tools import execution_envelope, handoffctl
from tools.execution_envelope import canonical_digest


def _envelope(revision: int = 1, *, write: list[str] | None = None) -> dict[str, object]:
    return {
        "schema_version": 1,
        "envelope_id": f"AR-0001-e{revision}",
        "envelope_revision": revision,
        "task": "AR-0001",
        "task_revision": 3,
        "spec_ref": "spec.json",
        "spec_revision": 1,
        "outputs": [{"id": "output", "description": "bounded output"}],
        "non_goals": ["preserve restrictions"],
        "path_scope": {"read": ["src", "tests"], "write": write or ["src"]},
        "command_classes": {"test": {"allowed": True, "timeout_seconds": 60}},
        "evidence": [{"id": "tests", "class": "contract-test", "required": True}],
        "stop_conditions": [{"id": "scope", "kind": "deny"}],
    }


class ReplacementTests(unittest.TestCase):
    def _meta(self) -> dict[str, object]:
        old = _envelope()
        return {
            "id": "AR-0001",
            "owner": "worker",
            "status": "in_progress",
            "claim_expires": "2099-01-01T00:00:00+00:00",
            "task_revision": 3,
            "spec_ref": "spec.json",
            "spec_revision": 1,
            "execution_envelope_ref": "envelopes/AR-0001-e1.json",
            "execution_envelope_revision": 1,
            "execution_envelope_task_revision": 3,
            "execution_envelope_digest": canonical_digest(old),
            "execution_envelope": old,
        }

    def _args(self, revision: int = 2, expected: int = 3) -> argparse.Namespace:
        return argparse.Namespace(
            task="AR-0001",
            owner="worker",
            expected_revision=expected,
            envelope_ref=f"envelopes/AR-0001-e{revision}.json",
            envelope_revision=revision,
        )

    def test_replaces_and_preserves_immutable_old_evidence(self) -> None:
        meta = self._meta()
        successor = _envelope(2)
        with (
            patch.object(handoffctl, "require_role_admission"),
            patch.object(execution_envelope, "load", return_value=(successor, "", [])),
        ):
            result = handoffctl.apply_replace_envelope(self._args(), meta)
        self.assertIn("Replaced execution envelope", result)
        evidence = cast(list[dict[str, Any]], meta["execution_envelope_replacements"])
        self.assertEqual(1, len(evidence))
        self.assertEqual("envelopes/AR-0001-e1.json", evidence[0]["old_ref"])
        self.assertEqual(canonical_digest(_envelope()), evidence[0]["old_digest"])
        self.assertEqual("envelopes/AR-0001-e2.json", meta["execution_envelope_ref"])

    def test_rejects_stale_owner_revision_reservation_and_scope_widening(self) -> None:
        successor = _envelope(2)
        for mutate, message in (
            (lambda m: m.update(owner="other"), "owned by"),
            (dict.copy, "stale revision"),
            (
                lambda m: m.update(execution_reservation={"live": True}),
                "EXECUTION_RECOVERY_REQUIRED",
            ),
        ):
            meta = self._meta()
            mutate(meta)
            args = self._args(expected=2 if message == "stale revision" else 3)
            with (
                patch.object(handoffctl, "require_role_admission"),
                patch.object(execution_envelope, "load", return_value=(successor, "", [])),
                self.assertRaisesRegex(RuntimeError, message),
            ):
                handoffctl.apply_replace_envelope(args, meta)
        meta = self._meta()
        broad = _envelope(2, write=["src", "tests"])
        with (
            patch.object(handoffctl, "require_role_admission"),
            patch.object(execution_envelope, "load", return_value=(broad, "", [])),
            self.assertRaisesRegex(RuntimeError, "widen path scope"),
        ):
            handoffctl.apply_replace_envelope(self._args(), meta)

    def test_existing_timeout_cannot_be_removed_or_increased(self) -> None:
        for timeout in (None, 61):
            with self.subTest(timeout=timeout):
                meta = self._meta()
                successor = _envelope(2)
                rule = cast(
                    dict[str, Any], cast(dict[str, Any], successor["command_classes"])["test"]
                )
                if timeout is None:
                    del rule["timeout_seconds"]
                else:
                    rule["timeout_seconds"] = timeout
                with (
                    patch.object(handoffctl, "require_role_admission"),
                    patch.object(execution_envelope, "load", return_value=(successor, "", [])),
                    self.assertRaisesRegex(RuntimeError, "cannot widen command timeout"),
                ):
                    handoffctl.apply_replace_envelope(self._args(), meta)
                self.assertEqual("envelopes/AR-0001-e1.json", meta["execution_envelope_ref"])
                self.assertNotIn("execution_envelope_replacements", meta)

    def test_successor_timeout_may_be_equal_or_more_restrictive(self) -> None:
        for timeout in (1, 59, 60):
            with self.subTest(timeout=timeout):
                meta = self._meta()
                successor = _envelope(2)
                rule = cast(
                    dict[str, Any], cast(dict[str, Any], successor["command_classes"])["test"]
                )
                rule["timeout_seconds"] = timeout
                with (
                    patch.object(handoffctl, "require_role_admission"),
                    patch.object(execution_envelope, "load", return_value=(successor, "", [])),
                ):
                    handoffctl.apply_replace_envelope(self._args(), meta)
                self.assertEqual("envelopes/AR-0001-e2.json", meta["execution_envelope_ref"])

    def test_successor_can_add_or_omit_previously_unbounded_timeout(self) -> None:
        for timeout in (None, 60):
            with self.subTest(timeout=timeout):
                meta = self._meta()
                old = cast(dict[str, Any], meta["execution_envelope"])
                del old["command_classes"]["test"]["timeout_seconds"]
                meta["execution_envelope_digest"] = canonical_digest(old)
                successor = _envelope(2)
                rule = cast(
                    dict[str, Any], cast(dict[str, Any], successor["command_classes"])["test"]
                )
                if timeout is None:
                    del rule["timeout_seconds"]
                with (
                    patch.object(handoffctl, "require_role_admission"),
                    patch.object(execution_envelope, "load", return_value=(successor, "", [])),
                ):
                    handoffctl.apply_replace_envelope(self._args(), meta)
                self.assertEqual("envelopes/AR-0001-e2.json", meta["execution_envelope_ref"])

    def test_recovered_envelope_requires_valid_strictly_narrower_successor(self) -> None:
        original = self._meta()
        retired = {
            key: value for key, value in original.items() if key.startswith("execution_envelope")
        }
        meta: dict[str, Any] = {
            "execution_envelope_rebind_required": True,
            "execution_envelope_retired": retired,
            "spec_ref": "spec.json",
            "spec_revision": 1,
        }
        args = self._args()
        execution_envelope.check_recovered_successor(meta, args, _envelope(2))
        for mutation, message in (
            (lambda a, _e: setattr(a, "task", "AR-9999"), "task or spec"),
            (
                lambda a, _e: setattr(a, "envelope_ref", retired["execution_envelope_ref"]),
                "distinct successor",
            ),
            (lambda _a, e: e.update(envelope_id="AR-0001-e1"), "distinct successor"),
            (lambda a, _e: setattr(a, "envelope_revision", 4), "successor revision"),
            (
                lambda _a, e: e.update(path_scope={"read": ["src", "other"], "write": ["src"]}),
                "widen path scope",
            ),
        ):
            with self.subTest(message=message):
                candidate_args = self._args()
                candidate = _envelope(2)
                mutation(candidate_args, candidate)
                with self.assertRaisesRegex(RuntimeError, message):
                    execution_envelope.check_recovered_successor(meta, candidate_args, candidate)
        invalid = dict(meta, execution_envelope_retired={})
        with self.assertRaisesRegex(RuntimeError, "authority is invalid"):
            execution_envelope.check_recovered_successor(invalid, args, _envelope(2))

    def test_recovered_envelope_rejects_mismatching_rollback_specification(self) -> None:
        original = self._meta()
        retired = {
            key: value for key, value in original.items() if key.startswith("execution_envelope")
        }
        meta: dict[str, Any] = {
            "id": "AR-0001",
            "execution_envelope_rebind_required": True,
            "execution_envelope_retired": retired,
        }
        execution_envelope.require_compatible_rollback(
            meta, {"spec_ref": "spec.json", "spec_revision": 1}
        )
        with self.assertRaisesRegex(RuntimeError, "specification conflicts"):
            execution_envelope.require_compatible_rollback(meta, {"spec_ref": "other.json"})

    def test_narrower_successor_cannot_add_network_or_remove_non_goal(self) -> None:
        old = _envelope()
        for candidate, message in (
            (dict(_envelope(2), capabilities={"network": {"allowed": True}}), "widen capabilities"),
            (dict(_envelope(2), non_goals=[]), "remove non-goals"),
        ):
            with self.subTest(message=message), self.assertRaisesRegex(RuntimeError, message):
                execution_envelope.require_narrower(old, candidate)

    def test_direct_replacement_rejects_malformed_or_mismatched_authority(self) -> None:
        cases: tuple[tuple[dict[str, Any], dict[str, Any], dict[str, Any], str], ...] = (
            ({"execution_envelope": None}, _envelope(2), {}, "existing bound"),
            ({"execution_envelope_ref": None}, _envelope(2), {}, "coherent existing"),
            ({}, dict(_envelope(2), spec_ref="other.json"), {}, "task or spec"),
            ({}, dict(_envelope(2), task_revision=4), {}, "task specification"),
            ({}, dict(_envelope(2), envelope_revision=3), {}, "revision does not match"),
            ({}, dict(_envelope(2), envelope_id="AR-0001-e1"), {}, "distinct successor"),
            ({}, _envelope(3), {"envelope_revision": 3}, "successor revision"),
            ({"execution_envelope_replacements": "bad"}, _envelope(2), {}, "evidence is invalid"),
        )
        for changes, successor, args_changes, message in cases:
            with self.subTest(message=message):
                meta = self._meta()
                meta.update(changes)
                args = self._args()
                for name, value in args_changes.items():
                    setattr(args, name, value)
                with (
                    patch.object(execution_envelope, "load", return_value=(successor, "", [])),
                    self.assertRaisesRegex(RuntimeError, message),
                ):
                    execution_envelope.replace_bound(meta, args, Path("/unused"), "2026-01-01")

    def test_direct_replacement_rejects_unreadable_successor(self) -> None:
        with (
            patch.object(execution_envelope, "load", return_value=(None, "", ["missing"])),
            self.assertRaisesRegex(RuntimeError, "envelope is invalid: missing"),
        ):
            execution_envelope.replace_bound(self._meta(), self._args(), Path("/unused"), "now")

    def test_replacement_history_validation_accepts_only_complete_bounded_records(self) -> None:
        self.assertTrue(execution_envelope.valid_replacements(None))
        meta = self._meta()
        with patch.object(execution_envelope, "load", return_value=(_envelope(2), "", [])):
            execution_envelope.replace_bound(meta, self._args(), Path("/unused"), "now")
        history = cast(list[dict[str, Any]], meta["execution_envelope_replacements"])
        self.assertTrue(execution_envelope.valid_replacements(history))
        for field in history[0]:
            with self.subTest(field=field):
                malformed = dict(history[0])
                del malformed[field]
                self.assertFalse(execution_envelope.valid_replacements([malformed]))
        self.assertFalse(execution_envelope.valid_replacements(history * 17))
        self.assertFalse(execution_envelope.valid_replacements("not a list"))

    def test_replacement_history_rejects_invalid_field_types_and_digests(self) -> None:
        meta = self._meta()
        with patch.object(execution_envelope, "load", return_value=(_envelope(2), "", [])):
            execution_envelope.replace_bound(meta, self._args(), Path("/unused"), "now")
        history = cast(list[dict[str, Any]], meta["execution_envelope_replacements"])
        for field, invalid in (
            ("old_ref", 1),
            ("new_ref", 1),
            ("old_revision", 0),
            ("old_task_revision", 0),
            ("new_revision", 0),
            ("old_digest", "invalid"),
            ("new_digest", "invalid"),
            ("replaced_at", 1),
        ):
            with self.subTest(field=field):
                malformed = dict(history[0], **{field: invalid})
                self.assertFalse(execution_envelope.valid_replacements([malformed]))

    def test_scope_and_capability_validation_reject_unsafe_values(self) -> None:
        for value in ([1], ["../escape"], ["src", "src"], ["unknown:path"], ["product:/absolute"]):
            with self.subTest(value=value):
                found: list[str] = []
                execution_envelope._paths(value, "scope", found)
                self.assertTrue(found)
        self.assertEqual(
            ["capabilities require envelope schema_version 2"],
            execution_envelope._capability_errors({"schema_version": 1, "capabilities": {}}),
        )
        self.assertEqual(
            ["capability network is invalid"],
            execution_envelope._capability_errors(
                {
                    "schema_version": 2,
                    "capabilities": {
                        "network": {"allowed": "yes"},
                        "git_metadata": {"allowed": False},
                    },
                }
            ),
        )

    def test_retired_authority_rejects_mismatched_spec_and_invalid_successor(self) -> None:
        original = self._meta()
        retired = {
            key: value for key, value in original.items() if key.startswith("execution_envelope")
        }
        meta: dict[str, Any] = {
            "id": "AR-0001",
            "execution_envelope_rebind_required": True,
            "execution_envelope_retired": retired,
            "spec_ref": "spec.json",
            "spec_revision": 1,
        }
        mismatched = dict(meta, spec_revision=2)
        with self.assertRaisesRegex(RuntimeError, "spec revision does not match"):
            execution_envelope.check_recovered_successor(mismatched, self._args(), _envelope(2))
        with self.assertRaisesRegex(RuntimeError, "coherent retired envelope"):
            execution_envelope.require_compatible_rollback(
                dict(meta, execution_envelope_retired={}), {}
            )
        self.assertFalse(execution_envelope.valid_binding({"execution_envelope_retired": retired}))

    def test_scope_mount_rejects_missing_root_and_unsafe_scope(self) -> None:
        root = Path("/unused")
        with self.assertRaisesRegex(RuntimeError, "unavailable root"):
            execution_envelope.envelope_sandbox_mounts(root, ["source:item"], [])
        with self.assertRaisesRegex(RuntimeError, "unavailable root"):
            execution_envelope.envelope_sandbox_mounts(root, [], ["state:item"])


if __name__ == "__main__":
    unittest.main()
