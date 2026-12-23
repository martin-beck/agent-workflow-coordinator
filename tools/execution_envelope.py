# Copyright (C) Huawei Technologies Co., Ltd. 2026. All rights reserved.
# SPDX-License-Identifier: MIT
"""Strict, non-authorizing execution-envelope validation and preflight."""

from __future__ import annotations

import ctypes
import datetime as dt
import hashlib
import json
import os
import re
import shutil
import signal
import stat
import sys
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from tools import linked_git_projection

TASK = re.compile(r"^AR-[0-9]{4}$")
REF = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{2,255}$")
ENVELOPE_ID = re.compile(r"^AR-[0-9]{4}-e[1-9][0-9]*$")
DIGEST = re.compile(r"^sha256:[0-9a-f]{64}$")
COMMAND_CLASSES = frozenset({"read", "test", "source-write", "git-publication", "network-only"})
CAPABILITY_KEYS = frozenset({"git_metadata", "network"})
ROOT_NAMES = frozenset({"product", "state", "source"})
ROOT_SELECTORS = {"product-root": "product", "state-root": "state", "source-root": "source"}
prepare_linked_checkpoint = linked_git_projection.prepare_checkpoint


@dataclass(frozen=True)
class Preflight:
    """One deterministic, non-mutating command admission result."""

    allowed: bool
    code: str
    detail: str
    envelope_id: str = ""
    envelope_digest: str = ""

    def as_json(self) -> dict[str, object]:
        return {
            "allowed": self.allowed,
            "code": self.code,
            "detail": self.detail,
            "envelope_id": self.envelope_id,
            "envelope_digest": self.envelope_digest,
        }


def digest(payload: bytes) -> str:
    return "sha256:" + hashlib.sha256(payload).hexdigest()


def canonical_digest(value: dict[str, Any]) -> str:
    """Return the stable digest used for an envelope copied into task authority."""
    return digest(json.dumps(value, sort_keys=True, separators=(",", ":")).encode())


def _paths(value: object, field: str, errors: list[str]) -> None:
    if not isinstance(value, list) or not value or len(value) > 64:
        errors.append(f"{field} must be a bounded nonempty list")
        return
    if len(set(value)) != len(value):
        errors.append(f"{field} contains duplicates")
    for item in value:
        path = str(item)
        if not isinstance(item, str):
            errors.append(f"{field} contains an unsafe path")
            break
        if ":" in path:
            root, _, relative = path.partition(":")
            if (
                root not in ROOT_NAMES
                or not relative
                or relative.startswith("/")
                or not REF.fullmatch(relative)
            ):
                errors.append(f"{field} contains an invalid root-qualified path")
                break
        elif path in ROOT_SELECTORS:
            continue
        elif not REF.fullmatch(path) or path.startswith("."):
            errors.append(f"{field} contains an unsafe path")
            break


def _identity_errors(value: dict[str, Any]) -> list[str]:
    """Validate the stable envelope/task/spec identity fields."""
    result: list[str] = []
    if type(value.get("schema_version")) is not int or value.get("schema_version") not in (1, 2):
        result.append("envelope schema_version must be 1 or 2")
    envelope_id = value.get("envelope_id")
    task = value.get("task")
    if not isinstance(envelope_id, str) or not ENVELOPE_ID.fullmatch(envelope_id):
        result.append("envelope_id is invalid")
    if not isinstance(task, str) or not TASK.fullmatch(task):
        result.append("task is invalid")
    if (
        isinstance(envelope_id, str)
        and isinstance(task, str)
        and not envelope_id.startswith(task + "-")
    ):
        result.append("envelope_id does not match task")
    result.extend(
        f"{name} is invalid"
        for name in ("envelope_revision", "task_revision", "spec_revision")
        if type(value.get(name)) is not int or value[name] < 1
    )
    if not isinstance(value.get("spec_ref"), str) or not REF.fullmatch(value["spec_ref"]):
        result.append("spec_ref is invalid")
    return result


def _collection_errors(value: dict[str, Any]) -> list[str]:
    """Validate bounded descriptive collections without interpreting their text."""
    result: list[str] = []
    for name in ("outputs", "evidence", "stop_conditions"):
        items = value.get(name)
        if not isinstance(items, list) or not items or len(items) > 32:
            result.append(f"{name} must be a bounded nonempty list")
            continue
        ids = [item.get("id") for item in items if isinstance(item, dict)]
        if (
            len(ids) != len(items)
            or not all(
                isinstance(item, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{2,63}", item)
                for item in ids
            )
            or len(set(ids)) != len(ids)
        ):
            result.append(f"{name} identifiers are invalid")
    result.extend(_item_shape_errors(value))
    non_goals = value.get("non_goals")
    valid_non_goals = (
        isinstance(non_goals, list)
        and bool(non_goals)
        and len(non_goals) <= 32
        and all(isinstance(item, str) and item.strip() and len(item) <= 240 for item in non_goals)
    )
    if not valid_non_goals:
        result.append("non_goals must be a bounded nonempty string list")
    return result


def _item_shape_errors(value: dict[str, Any]) -> list[str]:
    """Apply the schema's exact output, evidence, and stop-condition item shapes."""
    result: list[str] = []
    for item in value.get("outputs", []):
        if (
            not isinstance(item, dict)
            or set(item) != {"id", "description"}
            or not isinstance(item.get("description"), str)
            or not item["description"].strip()
            or len(item["description"]) > 1000
        ):
            result.append("outputs contain an invalid item")
            break
    for item in value.get("evidence", []):
        if (
            not isinstance(item, dict)
            or set(item) != {"id", "class", "required"}
            or not isinstance(item.get("class"), str)
            or not re.fullmatch(r"[a-z]+(?:-[a-z]+)*", item["class"])
            or type(item.get("required")) is not bool
        ):
            result.append("evidence contain an invalid item")
            break
    return result


def _rule_errors(value: dict[str, Any]) -> list[str]:
    """Validate path, command, and stop-condition rules."""
    result: list[str] = []
    scope = value.get("path_scope")
    if not isinstance(scope, dict) or set(scope) != {"read", "write"}:
        result.append("path_scope must contain exactly read and write")
    else:
        _paths(scope["read"], "path_scope.read", result)
        _paths(scope["write"], "path_scope.write", result)
    classes = value.get("command_classes")
    if not isinstance(classes, dict) or not classes or set(classes) - COMMAND_CLASSES:
        result.append("command_classes are invalid")
    elif any(not _valid_command_rule(rule) for rule in classes.values()):
        result.append("command_classes contain an invalid rule")
    stops = value.get("stop_conditions")
    if not isinstance(stops, list) or not stops or len(stops) > 32:
        result.append("stop_conditions must be a bounded nonempty list")
    elif any(not _valid_stop_condition(item) for item in stops):
        result.append("stop_conditions contain an invalid rule")
    return result


def _valid_command_rule(rule: object) -> bool:
    return (
        isinstance(rule, dict)
        and set(rule) <= {"allowed", "timeout_seconds"}
        and type(rule.get("allowed")) is bool
        and (
            "timeout_seconds" not in rule
            or (type(rule["timeout_seconds"]) is int and 1 <= rule["timeout_seconds"] <= 3600)
        )
    )


def _valid_stop_condition(item: object) -> bool:
    return (
        isinstance(item, dict)
        and set(item) == {"id", "kind"}
        and isinstance(item.get("id"), str)
        and bool(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{2,63}", item["id"]))
        and item.get("kind") in {"deny", "pause"}
    )


def _capability_errors(value: dict[str, Any]) -> list[str]:
    """Validate opt-in publication capabilities; absent v1 capabilities deny all."""
    capabilities = value.get("capabilities")
    if capabilities is None:
        return []
    if value.get("schema_version") != 2:
        return ["capabilities require envelope schema_version 2"]
    if not isinstance(capabilities, dict) or set(capabilities) != CAPABILITY_KEYS:
        return ["capabilities must contain exactly git_metadata and network"]
    for name in CAPABILITY_KEYS:
        item = capabilities[name]
        if (
            not isinstance(item, dict)
            or set(item) != {"allowed"}
            or type(item.get("allowed")) is not bool
        ):
            return [f"capability {name} is invalid"]
    return []


def errors(value: object) -> list[str]:
    """Validate a closed version-one envelope without inferring authorization."""
    if not isinstance(value, dict):
        return ["envelope must be an object"]
    required = {
        "schema_version",
        "envelope_id",
        "envelope_revision",
        "task",
        "task_revision",
        "spec_ref",
        "spec_revision",
        "outputs",
        "non_goals",
        "path_scope",
        "command_classes",
        "evidence",
        "stop_conditions",
    }
    # Capabilities are optional for version-one envelopes and required by the
    # version-two schema; retain v1 readability while rejecting unknown fields.
    if isinstance(value.get("schema_version"), int) and value.get("schema_version") == 2:
        required.add("capabilities")
    result = [f"envelope missing field: {name}" for name in sorted(required - set(value))]
    result.extend(f"envelope unknown field: {name}" for name in sorted(set(value) - required))
    result.extend(_identity_errors(value))
    result.extend(_capability_errors(value))
    result.extend(_collection_errors(value))
    result.extend(_rule_errors(value))
    return result


def require_no_execution_reservation(meta: dict[str, Any]) -> None:
    if meta.get("execution_reservation") is not None:
        raise RuntimeError("EXECUTION_RECOVERY_REQUIRED: task has a bound execution reservation")


def require_fresh_envelope(meta: dict[str, Any]) -> None:
    if meta.get("execution_envelope_rebind_required"):
        raise RuntimeError("execution requires a newly bound execution envelope")


def require_compatible_rollback(meta: dict[str, Any], state: dict[str, Any]) -> None:
    """Keep a recovered envelope compatible with the restored task specification."""
    if (
        "execution_envelope_rebind_required" not in meta
        and "execution_envelope_retired" not in meta
    ):
        return
    if not valid_binding(meta) or not meta.get("execution_envelope_rebind_required"):
        raise RuntimeError("rollback requires coherent retired envelope authority")
    old = meta["execution_envelope_retired"]["execution_envelope"]
    if old.get("task") != meta.get("id") or any(
        state.get(field, meta.get(field)) != old.get(field)
        for field in ("spec_ref", "spec_revision")
    ):
        raise RuntimeError("rollback task specification conflicts with retired envelope authority")


def check_recovered_successor(meta: dict[str, Any], args: Any, new: dict[str, Any]) -> None:
    retired = meta.get("execution_envelope_retired")
    if meta.get("execution_envelope_rebind_required"):
        if not isinstance(retired, dict) or not valid_retired(retired):
            raise RuntimeError("recovered envelope authority is invalid")
        old = retired["execution_envelope"]
        if old.get("task") != args.task or old.get("spec_ref") != meta.get("spec_ref"):
            raise RuntimeError("recovered envelope task or spec does not match")
        if old.get("spec_revision") != meta.get("spec_revision"):
            raise RuntimeError("recovered envelope spec revision does not match")
        if args.envelope_ref == retired["execution_envelope_ref"]:
            raise RuntimeError("recovered envelope requires a distinct successor")
        if new["envelope_id"] == old["envelope_id"]:
            raise RuntimeError("recovered envelope requires a distinct successor")
        if args.envelope_revision != retired["execution_envelope_revision"] + 1:
            raise RuntimeError("recovered envelope successor revision is invalid")
        require_narrower(old, new)


def bound_envelope(meta: dict[str, Any]) -> None:
    meta.pop("execution_envelope_rebind_required", None)
    meta.pop("execution_envelope_retired", None)


def valid_retired(value: object) -> bool:
    fields = {
        "execution_envelope_ref",
        "execution_envelope_revision",
        "execution_envelope_task_revision",
        "execution_envelope_digest",
        "execution_envelope",
    }
    if not isinstance(value, dict) or set(value) != fields or not valid_binding(value):
        return False
    old = value["execution_envelope"]
    return (
        not errors(old)
        and canonical_digest(old) == value["execution_envelope_digest"]
        and old["envelope_revision"] == value["execution_envelope_revision"]
        and old["task_revision"] == value["execution_envelope_task_revision"]
    )


def valid_binding(meta: dict[str, Any]) -> bool:
    """Accept no envelope binding fields or one complete, correctly typed binding."""
    envelope = (
        meta.get("execution_envelope_ref"),
        meta.get("execution_envelope_revision"),
        meta.get("execution_envelope_task_revision"),
        meta.get("execution_envelope_digest"),
        meta.get("execution_envelope"),
    )
    if "execution_envelope_rebind_required" in meta:
        return (
            meta["execution_envelope_rebind_required"] is True
            and not any(value is not None for value in envelope)
            and valid_retired(meta.get("execution_envelope_retired"))
        )
    if "execution_envelope_retired" in meta:
        return False
    return not any(value is not None for value in envelope) or (
        isinstance(envelope[0], str)
        and REF.fullmatch(envelope[0]) is not None
        and type(envelope[1]) is int
        and envelope[1] >= 1
        and type(envelope[2]) is int
        and envelope[2] >= 1
        and isinstance(envelope[3], str)
        and DIGEST.fullmatch(envelope[3]) is not None
        and isinstance(envelope[4], dict)
    )


def replace_bound(meta: dict[str, Any], args: Any, root: Path, replaced_at: str) -> str:  # noqa: C901
    """Admit one exact, narrower successor and retain the old identity."""
    old = meta.get("execution_envelope")
    if not isinstance(old, dict):
        raise RuntimeError("replace-envelope requires an existing bound execution envelope")
    old_ref, old_rev, old_task_rev, old_digest = (
        meta.get("execution_envelope_ref"),
        meta.get("execution_envelope_revision"),
        meta.get("execution_envelope_task_revision"),
        meta.get("execution_envelope_digest"),
    )
    if not (
        isinstance(old_ref, str)
        and type(old_rev) is int
        and type(old_task_rev) is int
        and isinstance(old_digest, str)
    ):
        raise RuntimeError("replace-envelope requires a coherent existing binding")
    envelope, _file_digest, found = load(root, args.envelope_ref)
    if found or envelope is None or errors(envelope):
        raise RuntimeError("replace-envelope envelope is invalid: " + "; ".join(found))
    if envelope.get("task") != args.task or envelope.get("spec_ref") != meta.get("spec_ref"):
        raise RuntimeError("replace-envelope envelope task or spec does not match")
    if envelope.get("task_revision") != meta.get("task_revision") or envelope.get(
        "spec_revision"
    ) != meta.get("spec_revision"):
        raise RuntimeError("replace-envelope envelope revision does not match task specification")
    if args.envelope_revision != envelope.get("envelope_revision"):
        raise RuntimeError("replace-envelope envelope revision does not match")
    actual_digest = canonical_digest(envelope)
    if args.envelope_ref == old_ref or envelope["envelope_id"] == old["envelope_id"]:
        raise RuntimeError("replace-envelope requires a distinct successor envelope")
    if args.envelope_revision != old_rev + 1 or actual_digest == old_digest:
        raise RuntimeError("replace-envelope successor revision or bytes are invalid")
    require_narrower(old, envelope)
    history = meta.get("execution_envelope_replacements", [])
    if not isinstance(history, list):
        raise RuntimeError("replace-envelope replacement evidence is invalid")
    history.append(
        {
            "old_ref": old_ref,
            "old_revision": old_rev,
            "old_task_revision": old_task_rev,
            "old_digest": old_digest,
            "new_ref": args.envelope_ref,
            "new_revision": args.envelope_revision,
            "new_digest": actual_digest,
            "replaced_at": replaced_at,
        }
    )
    meta["execution_envelope_replacements"] = history
    meta.update(
        execution_envelope_ref=args.envelope_ref,
        execution_envelope_revision=args.envelope_revision,
        execution_envelope_task_revision=meta["task_revision"],
        execution_envelope_digest=actual_digest,
        execution_envelope=envelope,
    )
    return (
        f"Replaced execution envelope {old_ref} with {args.envelope_ref} "
        f"revision {args.envelope_revision}."
    )


def require_narrower(old: dict[str, Any], envelope: dict[str, Any]) -> None:
    """Apply the same non-widening constraints to replacement and recovery."""
    for access in ("read", "write"):
        if not set(envelope["path_scope"][access]).issubset(set(old["path_scope"][access])):
            raise RuntimeError("replace-envelope cannot widen path scope")
    for name, rule in envelope["command_classes"].items():
        prior = old["command_classes"].get(name, {"allowed": False})
        if rule.get("allowed") and not prior.get("allowed", False):
            raise RuntimeError("replace-envelope cannot widen command classes")
        prior_timeout = prior.get("timeout_seconds")
        next_timeout = rule.get("timeout_seconds")
        if prior_timeout is not None and (next_timeout is None or next_timeout > prior_timeout):
            raise RuntimeError("replace-envelope cannot widen command timeout")
    for name, rule in envelope.get("capabilities", {}).items():
        if rule.get("allowed") and not old.get("capabilities", {}).get(name, {}).get(
            "allowed", False
        ):
            raise RuntimeError("replace-envelope cannot widen capabilities")
    if not set(old.get("non_goals", [])).issubset(set(envelope.get("non_goals", []))):
        raise RuntimeError("replace-envelope cannot remove non-goals")


def valid_replacements(value: object) -> bool:
    """Validate bounded immutable replacement evidence."""
    if value is None:
        return True
    fields = {
        "old_ref",
        "old_revision",
        "old_task_revision",
        "old_digest",
        "new_ref",
        "new_revision",
        "new_digest",
        "replaced_at",
    }
    return (
        isinstance(value, list)
        and len(value) <= 16
        and all(
            isinstance(item, dict)
            and set(item) == fields
            and isinstance(item["old_ref"], str)
            and isinstance(item["new_ref"], str)
            and type(item["old_revision"]) is int
            and item["old_revision"] >= 1
            and type(item["old_task_revision"]) is int
            and item["old_task_revision"] >= 1
            and DIGEST.fullmatch(str(item["old_digest"])) is not None
            and type(item["new_revision"]) is int
            and item["new_revision"] >= 1
            and DIGEST.fullmatch(str(item["new_digest"])) is not None
            and isinstance(item["replaced_at"], str)
            for item in value
        )
    )


def load(root: Path, reference: str) -> tuple[dict[str, Any] | None, str, list[str]]:
    """Load one root-bound immutable envelope and return its exact digest."""
    if not REF.fullmatch(reference) or reference.startswith(".") or ".." in Path(reference).parts:
        return None, "", ["envelope reference is unsafe"]
    base = root.resolve()
    candidate = base / reference
    try:
        current = base
        for part in Path(reference).parts:
            current /= part
            if stat.S_ISLNK(current.lstat().st_mode):
                return None, "", ["envelope reference contains a symlink"]
        descriptor = os.open(candidate, os.O_RDONLY | os.O_NOFOLLOW)
        with os.fdopen(descriptor, "rb") as stream:
            payload = stream.read()
        value = json.loads(payload)
    except (OSError, json.JSONDecodeError) as error:
        return None, "", [f"cannot read envelope: {error}"]
    found = errors(value)
    return value if isinstance(value, dict) else None, digest(payload), found


def _bound_envelope(meta: dict[str, Any]) -> tuple[dict[str, Any] | None, Preflight | None]:
    """Load and verify the immutable envelope bound in task metadata."""
    reference = meta.get("execution_envelope_ref")
    embedded = meta.get("execution_envelope")
    if not isinstance(reference, str) or not isinstance(embedded, dict):
        return None, Preflight(False, "ENVELOPE_MISSING", "task has no bound execution envelope")
    found = errors(embedded)
    if found:
        return None, Preflight(False, "ENVELOPE_INVALID", "; ".join(found))
    envelope = embedded
    actual_digest = canonical_digest(envelope)
    if meta.get("execution_envelope_digest") != actual_digest:
        return None, Preflight(False, "ENVELOPE_DIGEST_MISMATCH", "bound envelope data changed")
    if (
        envelope["task"] != meta.get("id")
        or envelope["envelope_revision"] != meta.get("execution_envelope_revision")
        or envelope["task_revision"] != meta.get("execution_envelope_task_revision")
        or envelope["spec_ref"] != meta.get("spec_ref")
        or envelope["spec_revision"] != meta.get("spec_revision")
    ):
        return None, Preflight(
            False,
            "ENVELOPE_REVISION_MISMATCH",
            "envelope does not match durable task specification",
        )
    return envelope, None


def _scope_error(  # noqa: C901 - each branch is a fail-closed admission check
    envelope: dict[str, Any],
    command_class: str,
    paths: list[str],
    worktree: Path,
    state_root: Path | None = None,
    source_root: Path | None = None,
) -> Preflight | None:
    """Return a denial if declared paths leave their class-specific scope."""
    if command_class in {"source-write", "git-publication"} and not paths:
        return Preflight(
            False, "SCOPE_DECLARATION_REQUIRED", "mutating command classes require --scope-path"
        )
    allowed = envelope["path_scope"][
        "write" if command_class in {"source-write", "git-publication"} else "read"
    ]
    roots = {"product": worktree}
    if state_root is not None:
        roots["state"] = state_root
    if source_root is not None:
        roots["source"] = source_root
    for declared in paths:
        selector_root = ROOT_SELECTORS.get(declared)
        prefix, separator, relative = declared.partition(":")
        if not separator:
            relative = declared
        root_name = selector_root or (prefix if separator else "product")
        if selector_root:
            relative = ""
        if root_name not in roots:
            if root_name == "source" and (selector_root or separator):
                return Preflight(False, "PATH_SCOPE_UNAVAILABLE", "declared root is unavailable")
            return Preflight(
                False, "PATH_OUTSIDE_SCOPE", "declared path has an unavailable or invalid root"
            )
        if not relative or relative.startswith("/"):
            if selector_root and root_name in roots:
                relative = "."
            else:
                return Preflight(
                    False, "PATH_OUTSIDE_SCOPE", "declared path has an unavailable or invalid root"
                )
        root = roots[root_name]
        scope_name = f"{root_name}:{relative}" if separator else declared
        if not any(
            (scope in ROOT_SELECTORS and ROOT_SELECTORS[scope] == root_name)
            or scope_name == scope.rstrip("/")
            or scope_name.startswith(scope.rstrip("/") + "/")
            for scope in allowed
        ):
            return Preflight(
                False, "PATH_OUTSIDE_SCOPE", "declared path is outside the command-class scope"
            )
        try:
            # Validate every component before resolving.  Resolving first would turn a
            # symlink into an apparently in-root path and silently authorize an alias.
            try:
                candidate = root if relative == "." else envelope_scope_path(root, relative)
            except RuntimeError as error:
                if "unavailable" in str(error):
                    parts = Path(relative).parts
                    if command_class not in {"source-write", "git-publication"} or len(parts) < 2:
                        return Preflight(
                            False, "PATH_SCOPE_UNAVAILABLE", "declared path is unavailable"
                        )
                    envelope_scope_path(root, str(Path(*parts[:-1])))
                    candidate = root / relative
                # A source-write may name a new leaf beneath an existing, safe
                # directory; the mount itself still targets the declared parent.
                parts = Path(relative).parts
                if command_class not in {"source-write", "git-publication"} or len(parts) < 2:
                    raise error
                envelope_scope_path(root, str(Path(*parts[:-1])))
                candidate = root / relative
            candidate.relative_to(root)
        except (RuntimeError, ValueError):
            return Preflight(False, "PATH_OUTSIDE_SCOPE", "declared path is unavailable or unsafe")
    return None


def _capability_denial(
    envelope: dict[str, Any], command_class: str, authorize_external_side_effects: bool
) -> Preflight | None:
    capabilities = envelope.get("capabilities", {})
    metadata_allowed = (
        isinstance(capabilities, dict)
        and isinstance(capabilities.get("git_metadata"), dict)
        and capabilities["git_metadata"].get("allowed") is True
    )
    network_allowed = (
        isinstance(capabilities, dict)
        and isinstance(capabilities.get("network"), dict)
        and capabilities["network"].get("allowed") is True
    )
    if command_class == "git-publication" and not metadata_allowed:
        return Preflight(
            False, "GIT_METADATA_CAPABILITY_DENIED", "git metadata capability is required"
        )
    if authorize_external_side_effects and command_class not in {"git-publication", "network-only"}:
        return Preflight(
            False, "EXTERNAL_SIDE_EFFECTS_DENIED", "external side effects require a network command"
        )
    if authorize_external_side_effects and not network_allowed:
        return Preflight(False, "NETWORK_CAPABILITY_DENIED", "network capability is not authorized")
    if command_class == "network-only" and not network_allowed:
        return Preflight(False, "NETWORK_CAPABILITY_DENIED", "network capability is not authorized")
    if (
        command_class in {"git-publication", "network-only"}
        and network_allowed
        and not authorize_external_side_effects
    ):
        return Preflight(
            False,
            "EXTERNAL_SIDE_EFFECT_AUTHORIZATION_REQUIRED",
            "network publication requires explicit authorization",
        )
    return None


def publication_metadata_allowed(envelope: dict[str, Any]) -> bool:
    capabilities = envelope.get("capabilities", {})
    return (
        isinstance(capabilities, dict)
        and isinstance(capabilities.get("git_metadata"), dict)
        and capabilities["git_metadata"].get("allowed") is True
    )


def preflight(  # noqa: C901 - root validation and capability gates are fail-closed branches
    meta: dict[str, Any],
    owner: str,
    command_class: str,
    paths: list[str],
    worktree: Path,
    authorize_external_side_effects: bool = False,
    state_root: Path | None = None,
    source_root: Path | None = None,
) -> Preflight:
    """Evaluate only durable task/envelope facts; this function has no side effects."""
    if source_root is not None:
        try:
            validate_external_root(source_root, "source")
        except RuntimeError as error:
            return Preflight(False, "PATH_SCOPE_UNAVAILABLE", str(error))
    if command_class == "network-only" and paths:
        return Preflight(False, "PATH_OUTSIDE_SCOPE", "network-only mounts no project paths")
    envelope, denial = _bound_envelope(meta)
    if denial is not None or envelope is None:
        return denial or Preflight(False, "ENVELOPE_INVALID", "envelope could not be loaded")
    if meta.get("owner") != owner or meta.get("status") != "in_progress":
        return Preflight(False, "OWNER_CLAIM_REQUIRED", "active durable owner claim is required")
    claim_expires = meta.get("claim_expires")
    if not isinstance(claim_expires, str) or not claim_expires:
        return Preflight(False, "OWNER_CLAIM_REQUIRED", "active durable owner lease is required")
    try:
        if dt.datetime.fromisoformat(claim_expires.replace("Z", "+00:00")) <= dt.datetime.now(
            dt.UTC
        ):
            return Preflight(False, "OWNER_CLAIM_REQUIRED", "active durable owner lease is expired")
    except ValueError:
        return Preflight(False, "OWNER_CLAIM_REQUIRED", "active durable owner lease is invalid")
    if (
        command_class not in COMMAND_CLASSES
        or command_class not in envelope["command_classes"]
        or not envelope["command_classes"][command_class]["allowed"]
    ):
        return Preflight(
            False, "COMMAND_CLASS_DENIED", "command class is not allowed by the envelope"
        )
    capability_denial = _capability_denial(envelope, command_class, authorize_external_side_effects)
    if capability_denial is not None:
        return capability_denial
    scope_denial = _scope_error(envelope, command_class, paths, worktree, state_root, source_root)
    if scope_denial is not None:
        return scope_denial
    return Preflight(
        True,
        "ALLOWED",
        "durable envelope admission passed",
        envelope["envelope_id"],
        str(meta["execution_envelope_digest"]),
    )


def sandboxed_envelope_command(args: Any) -> list[str]:  # noqa: C901
    """Confine a bound command to its declared writable worktree paths."""
    worktree = getattr(args, "_envelope_worktree", None)
    write_scope = getattr(args, "_envelope_write_scope", None)
    read_scope = getattr(args, "_envelope_read_scope", None)
    git_metadata = bool(getattr(args, "_envelope_git_metadata", False))
    state_root = getattr(args, "_envelope_state_root", None)
    source_root = getattr(args, "_envelope_source_root", None)
    credential_fd = getattr(args, "credential_fd", None)
    if (
        not isinstance(worktree, str)
        or not isinstance(write_scope, list)
        or not isinstance(read_scope, list)
    ):
        if credential_fd is not None:
            raise RuntimeError("credential handoff requires an authorized execution envelope")
        return list(args.command)
    if credential_fd is not None:
        if args.command_class not in {"git-publication", "network-only"} or not getattr(
            args, "_envelope_network", False
        ):
            raise RuntimeError("credential handoff requires authorized network command")
        if type(credential_fd) is not int or credential_fd < 3:
            raise RuntimeError("credential handoff fd must be an inherited descriptor >= 3")
        if not args.command or args.command[0] != "/worktree/state/tools/credential_exec.py":
            raise RuntimeError(
                "credential handoff requires credential_exec.py as command entrypoint"
            )
        if len(args.command) < 4 or args.command[1:3] != ["--credential-fd", str(credential_fd)]:
            raise RuntimeError("credential handoff descriptor must match helper arguments")
    if getattr(args, "command_class", None) == "network-only" and (
        read_scope or write_scope or git_metadata
    ):
        raise RuntimeError("network-only may not mount project paths or Git metadata")
    if shutil.which("bwrap") is None:
        raise RuntimeError("execution envelope sandbox requires bubblewrap (bwrap)")
    root = Path(worktree).absolute()
    root_fd = getattr(args, "_envelope_worktree_fd", None)
    publication_cwd = credential_fd is not None
    mounts = envelope_sandbox_mounts(
        root,
        read_scope,
        write_scope,
        git_metadata=git_metadata,
        state_root=Path(state_root) if isinstance(state_root, str) else None,
        source_root=Path(source_root) if isinstance(source_root, str) else None,
        product_rooted=publication_cwd,
    )
    linked_projection = git_metadata and (root / ".git").is_file()
    args._envelope_linked_projection = linked_projection
    if linked_projection and (type(root_fd) is not int or root_fd < 0):
        raise RuntimeError("linked worktree publication requires a descriptor-bound checkout")
    if credential_fd is not None:
        if not isinstance(state_root, str):
            raise RuntimeError("credential handoff requires the trusted state root")
        helper = envelope_scope_path(Path(state_root), "tools/credential_exec.py")
        mounts.append(("state/tools/credential_exec.py", helper, "--ro-bind"))
    targets = {Path("/worktree")}
    if publication_cwd:
        targets.add(Path("/worktree/product"))
    for relative, _candidate, _flag in mounts:
        targets.update(
            (Path(relative) if relative.startswith("/") else Path("/worktree") / relative).parents
        )
    command = sandbox_base_command(network=getattr(args, "_envelope_network", False))
    if linked_projection or getattr(args, "command_class", None) == "network-only":
        command.append("--unshare-pid")
    command.extend(["--symlink", "usr/bin", "/bin"])
    if getattr(args, "_envelope_network", False):
        command.extend(
            [
                "--dir",
                "/etc",
                "--dir",
                "/etc/ssl",
                "--dir",
                "/etc/ssl/certs",
                "--setenv",
                "SSL_CERT_FILE",
                "/etc/ssl/certs/ca-certificates.crt",
                "--setenv",
                "GIT_SSL_CAINFO",
                "/etc/ssl/certs/ca-certificates.crt",
            ]
        )
    for directory in sorted(
        (path for path in targets if path != Path("/")), key=lambda path: len(path.parts)
    ):
        command.extend(["--dir", str(directory)])
    specification = {
        "root": str(root),
        "root_fd": root_fd,
        "mounts": [
            {
                "relative": relative,
                "source": str(candidate),
                "destination": relative if relative.startswith("/") else f"/worktree/{relative}",
                "mode": flag,
            }
            for relative, candidate, flag in mounts
        ],
        "network": bool(getattr(args, "_envelope_network", False)),
        "cwd": "/worktree/product" if publication_cwd else "/worktree",
        "linked_projection": linked_projection,
        "credential_fd": credential_fd,
        "branch": getattr(args, "_envelope_branch", None),
        "expected_head": getattr(args, "_envelope_expected_head", None),
    }
    launcher = (
        "import sys; sys.path.insert(0, sys.argv[1]); "
        "from tools.execution_envelope import _run_sandbox_helper; _run_sandbox_helper()"
    )
    return [
        sys.executable,
        "-c",
        launcher,
        str(Path(__file__).resolve().parent.parent),
        json.dumps({"command": command, "specification": specification}),
        "--",
        *args.command,
    ]


def envelope_sandbox_mounts(
    root: Path,
    read_scope: list[object],
    write_scope: list[object],
    *,
    git_metadata: bool = False,
    state_root: Path | None = None,
    source_root: Path | None = None,
    product_rooted: bool = False,
) -> list[tuple[str, Path, str]]:
    """Return read-only and writable project mounts for one envelope execution."""
    roots = {"product": root}
    if state_root is not None:
        roots["state"] = state_root
    if source_root is not None:
        roots["source"] = source_root

    def mount(item: object, mode: str) -> tuple[str, Path, str]:
        declared = str(item)
        selector_root = ROOT_SELECTORS.get(declared)
        prefix, separator, relative = declared.partition(":")
        if not separator:
            relative = declared
        root_name = selector_root or (prefix if separator else "product")
        if selector_root:
            relative = "."
        if root_name not in roots:
            raise RuntimeError("execution envelope path scope has an unavailable root")
        destination = (
            f"{root_name}/{relative}"
            if separator or selector_root or (root_name == "product" and product_rooted)
            else relative
        )
        source = (
            roots[root_name] if relative == "." else envelope_scope_path(roots[root_name], relative)
        )
        return destination, source, mode

    read_mounts = [mount(relative, "--ro-bind") for relative in read_scope]
    write_mounts = [mount(relative, "--bind") for relative in write_scope]
    metadata_mounts = (
        [
            (
                "product/.git" if state_root is not None else ".git",
                envelope_scope_path(root, ".git"),
                "--ro-bind",
            )
        ]
        if git_metadata
        else []
    )
    return [*read_mounts, *metadata_mounts, *write_mounts]


def valid_reservation(value: object) -> bool:  # noqa: C901
    """Validate a durable execution fence without interpreting its command."""
    required = {
        "execution_id",
        "owner",
        "task_revision",
        "envelope_digest",
        "command_class",
        "scope_digest",
        "argv_digest",
        "expires_at",
    }
    if not isinstance(value, dict) or set(value) not in (required, required | {"phase"}):
        return False
    if "phase" in value and value["phase"] not in {"prepared", "dispatch-authorized"}:
        return False
    if not re.fullmatch(r"[0-9a-f]{32}", str(value.get("execution_id", ""))):
        return False
    if not isinstance(value.get("owner"), str) or not value["owner"] or len(value["owner"]) > 128:
        return False
    if type(value.get("task_revision")) is not int or value["task_revision"] < 1:
        return False
    if not DIGEST.fullmatch(str(value.get("envelope_digest", ""))):
        return False
    if value.get("command_class") not in COMMAND_CLASSES:
        return False
    if not DIGEST.fullmatch(str(value.get("scope_digest", ""))):
        return False
    if not re.fullmatch(r"[0-9a-f]{64}", str(value.get("argv_digest", ""))):
        return False
    try:
        expires_at = dt.datetime.fromisoformat(
            str(value.get("expires_at", "")).replace("Z", "+00:00")
        )
    except ValueError:
        return False
    return expires_at.tzinfo is not None and expires_at.utcoffset() is not None


def sandbox_base_command(*, network: bool = False) -> list[str]:
    """Build a private Bubblewrap root with no inherited host state."""
    return [
        "bwrap",
        "--die-with-parent",
        "--unshare-user",
        *([] if network else ["--unshare-net"]),
        "--uid",
        "0",
        "--gid",
        "0",
        "--tmpfs",
        "/",
        "--clearenv",
        "--setenv",
        "PATH",
        "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
        "--setenv",
        "HOME",
        "/tmp",  # noqa: S108
        "--setenv",
        "TMPDIR",
        "/tmp",  # noqa: S108
        "--setenv",
        "LANG",
        "C.UTF-8",
        "--proc",
        "/proc",
        "--dev",
        "/dev",
        "--tmpfs",
        "/tmp",  # noqa: S108
    ]


def _open_path(path: Path, *, directory: bool = False) -> int:
    """Open an absolute path one component at a time without following links."""
    parts = path.parts
    if not parts or parts[0] != "/":
        raise RuntimeError("sandbox source must be absolute")
    flags = os.O_PATH | os.O_NOFOLLOW
    current = os.open("/", os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for index, part in enumerate(parts[1:], 1):
            next_fd = os.open(part, flags, dir_fd=current)
            if index < len(parts) - 1 and not stat.S_ISDIR(os.fstat(next_fd).st_mode):
                os.close(next_fd)
                raise RuntimeError("sandbox source contains a non-directory component")
            os.close(current)
            current = next_fd
        if directory and not stat.S_ISDIR(os.fstat(current).st_mode):
            raise RuntimeError("sandbox source is not a directory")
        os.set_inheritable(current, True)
        return current
    except BaseException:
        os.close(current)
        raise


def _open_scope_path(root: Path, relative: str) -> int:
    """Open a declared source beneath a stable, link-free directory descriptor."""
    parts = Path(relative).parts
    if not parts or any(part in {"", ".", ".."} for part in parts):
        raise RuntimeError("sandbox source path is unsafe")
    root_fd = _open_path(root, directory=True)
    current = root_fd
    try:
        for index, part in enumerate(parts):
            next_fd = os.open(part, os.O_PATH | os.O_NOFOLLOW, dir_fd=current)
            if index < len(parts) - 1 and not stat.S_ISDIR(os.fstat(next_fd).st_mode):
                os.close(next_fd)
                raise RuntimeError("sandbox source contains a non-directory component")
            os.close(current)
            current = next_fd
        os.set_inheritable(current, True)
        return current
    except BaseException:
        os.close(current)
        raise


def _open_scope_fd(root_fd: int, relative: str) -> int:
    """Open a declared source beneath an inherited no-follow root descriptor."""
    parts = Path(relative).parts
    if not parts or any(part in {"", ".", ".."} for part in parts):
        raise RuntimeError("sandbox source path is unsafe")
    current = os.dup(root_fd)
    try:
        for index, part in enumerate(parts):
            next_fd = os.open(part, os.O_PATH | os.O_NOFOLLOW, dir_fd=current)
            if index < len(parts) - 1 and not stat.S_ISDIR(os.fstat(next_fd).st_mode):
                os.close(next_fd)
                raise RuntimeError("sandbox source contains a non-directory component")
            os.close(current)
            current = next_fd
        os.set_inheritable(current, True)
        return current
    except BaseException:
        os.close(current)
        raise


def _run_sandbox_helper() -> None:  # noqa: C901 -- descriptor-bound sandbox setup.
    """Open sources by descriptor, then exec Bubblewrap with descriptor mounts."""
    if len(sys.argv) < 4 or sys.argv[3] != "--":
        raise RuntimeError("sandbox helper arguments are invalid")
    sys.path.insert(0, sys.argv[1])
    payload = json.loads(sys.argv[2])
    command = [str(item) for item in payload["command"]]
    specification = payload["specification"]
    coordinator_pid = specification.get("coordinator_pid")
    completion_fd = specification.get("completion_fd")
    if coordinator_pid is not None:
        _bind_coordinator_lifetime(coordinator_pid)
    root = Path(specification["root"])
    root_fd = specification.get("root_fd")
    opened: list[int] = []
    projection = None
    retain_projection = False
    previous_int = signal.getsignal(signal.SIGINT)
    previous_term = signal.getsignal(signal.SIGTERM)
    try:
        if specification.get("linked_projection"):
            if type(root_fd) is not int or root_fd < 0:
                raise RuntimeError(
                    "linked Git projection requires an inherited checkout descriptor"
                )
            credential_fd = specification.get("credential_fd")
            if type(credential_fd) is int:
                os.set_inheritable(credential_fd, False)
            projection_parent = specification.get("projection_parent")
            if projection_parent is None:
                projection, gitdir = linked_git_projection.open_projection(
                    root_fd, specification.get("branch")
                )
            else:
                projection, gitdir = linked_git_projection.open_projection(
                    root_fd,
                    specification.get("branch"),
                    parent=projection_parent,
                    expected_head=specification.get("expected_head"),
                )
            if any(mount["relative"] in {"product/.", "."} for mount in specification["mounts"]):
                raise RuntimeError(
                    "linked Git publication cannot mount the full checkout root; "
                    "declare individual product paths or use an independent private clone"
                )
            if type(credential_fd) is int:
                os.set_inheritable(credential_fd, True)
            for mount in specification["mounts"]:
                if mount["relative"] in {".git", "product/.git"}:
                    mount["source"] = str(gitdir)
        for runtime_source, runtime_destination in (
            ("/usr", "/usr"),
            ("/usr/lib", "/lib"),
            ("/usr/lib64", "/lib64"),
        ):
            try:
                fd = _open_path(Path(runtime_source), directory=True)
            except FileNotFoundError:
                continue
            opened.append(fd)
            command.extend(["--ro-bind-fd", str(fd), runtime_destination])
        if specification.get("network"):
            for source in (
                "/etc/resolv.conf",
                "/etc/hosts",
                "/etc/nsswitch.conf",
                "/etc/ssl/certs/ca-certificates.crt",
            ):
                try:
                    fd = _open_path(Path(source).resolve(strict=True))
                except FileNotFoundError:
                    continue
                opened.append(fd)
                command.extend(["--ro-bind-fd", str(fd), source])
        for mount in specification["mounts"]:
            mount_source = Path(mount.get("source", root / mount["relative"]))
            try:
                relative = mount_source.relative_to(root)
            except ValueError:
                fd = _open_path(mount_source)
            else:
                if str(relative) == ".":
                    fd = (
                        os.dup(root_fd)
                        if type(root_fd) is int and root_fd >= 0
                        else _open_path(root)
                    )
                    os.set_inheritable(fd, True)
                else:
                    fd = (
                        _open_scope_fd(root_fd, str(relative))
                        if type(root_fd) is int and root_fd >= 0
                        else _open_scope_path(root, str(relative))
                    )
            opened.append(fd)
            command.extend(
                [
                    "--ro-bind-fd" if mount["mode"] == "--ro-bind" else "--bind-fd",
                    str(fd),
                    str(mount["destination"]),
                ]
            )
        command.extend(["--chdir", str(specification.get("cwd", "/worktree")), "--", *sys.argv[4:]])
        bwrap = shutil.which("bwrap")
        if bwrap is None:
            raise RuntimeError("execution envelope sandbox requires bubblewrap (bwrap)")
        if projection is None:
            os.execvpe(bwrap, command, os.environ)  # noqa: S606

        def terminate(_signal: int, _frame: Any) -> None:
            raise SystemExit(128 + _signal)

        signal.signal(signal.SIGTERM, terminate)
        signal.signal(signal.SIGINT, terminate)
        credential_fd = specification.get("credential_fd")
        inherited = (*opened, credential_fd) if type(credential_fd) is int else tuple(opened)
        with linked_git_projection.owned_child(
            command, pass_fds=inherited, unconfirmed_descendants=True
        ) as child:
            raise SystemExit(child.wait())
    except linked_git_projection.ReapUnconfirmedError as error:
        retain_projection = True
        print(str(error), file=sys.stderr)
        raise SystemExit(linked_git_projection.REAP_UNCONFIRMED_EXIT) from error
    finally:
        cleanup_complete = False
        try:
            for fd in opened:
                with suppress(OSError):
                    os.close(fd)
            if projection is not None and not retain_projection:
                projection.cleanup()
            if coordinator_pid is not None and not retain_projection:
                with suppress(FileNotFoundError):
                    shutil.rmtree(specification["projection_parent"])
            cleanup_complete = not retain_projection
        finally:
            signal.signal(signal.SIGINT, previous_int)
            signal.signal(signal.SIGTERM, previous_term)
        if cleanup_complete and type(completion_fd) is int:
            os.write(completion_fd, b"C")
            os.close(completion_fd)


def _bind_coordinator_lifetime(expected_pid: object) -> None:
    """Terminate the helper if its original coordinator disappears on Linux."""
    if type(expected_pid) is not int or expected_pid <= 1:
        raise RuntimeError("linked publication coordinator identity is invalid")

    def terminate(signum: int, _frame: Any) -> None:
        raise SystemExit(128 + signum)

    signal.signal(signal.SIGTERM, terminate)
    libc = ctypes.CDLL(None, use_errno=True)
    # PR_SET_PDEATHSIG binds to the creating thread; compare PPID after setting
    # it to close the race where that parent died before this helper started.
    if libc.prctl(1, signal.SIGTERM, 0, 0, 0) != 0:
        raise RuntimeError("cannot bind linked publication helper to its coordinator")
    if os.getppid() != expected_pid:
        raise RuntimeError("linked publication coordinator exited before helper startup")


def envelope_scope_path(root: Path, relative: str) -> Path:
    """Resolve one mount source without accepting aliases outside its declared path."""
    parts = Path(relative).parts
    if not parts or any(part in {"", ".", ".."} for part in parts):
        raise RuntimeError("execution envelope path scope is unsafe")
    candidate = root
    for part in parts:
        candidate /= part
        try:
            mode = candidate.lstat().st_mode
        except OSError as error:
            raise RuntimeError("execution envelope path scope is unavailable") from error
        if stat.S_ISLNK(mode):
            raise RuntimeError("execution envelope path scope contains a symlink")
    return candidate


def validate_external_root(root: Path, name: str) -> Path:
    """Validate an explicitly supplied root without following an alias."""
    if not root.is_absolute():
        raise RuntimeError(f"{name} root must be absolute")
    try:
        mode = root.lstat().st_mode
    except OSError as error:
        raise RuntimeError(f"{name} root is unavailable") from error
    if stat.S_ISLNK(mode) or not stat.S_ISDIR(mode):
        raise RuntimeError(f"{name} root is not a real directory")
    return root
