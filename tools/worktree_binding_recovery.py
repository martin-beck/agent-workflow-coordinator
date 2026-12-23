# Copyright (C) Huawei Technologies Co., Ltd. 2026. All rights reserved.
# SPDX-License-Identifier: MIT
"""Audited recovery of inactive task worktree identities."""

import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.parse import urlsplit


def add_parser(commands: Any) -> None:
    item = commands.add_parser("recover-worktree-binding")
    item.add_argument("task")
    item.add_argument("--expected-revision", type=int, required=True)
    item.add_argument("--old-branch", required=True)
    item.add_argument("--old-worktree-key", required=True)
    item.add_argument("--branch", default="")
    item.add_argument("--worktree-key", default="")
    item.add_argument("--note", required=True)


def checkpoint_options(item: Any) -> None:
    item.add_argument(
        "--migrate-legacy-state-checkpoint",
        default="",
        metavar="STATE_COMMIT",
        help="explicitly migrate this exact state-only checkpoint to the bound product checkout",
    )


def require_recoverable(runtime: Any, args: Any, meta: dict[str, Any]) -> None:
    if args.expected_revision != meta["task_revision"]:
        raise RuntimeError("stale revision for worktree binding recovery")
    if meta.get("status") != "open" or meta.get("owner") or meta.get("claim_expires"):
        raise RuntimeError("binding recovery requires an open, unowned task without a lease")
    if meta.get("claim_process") is not None:
        raise RuntimeError("binding recovery requires a cleared worker identity")
    runtime.require_no_execution_reservation(meta)
    if not runtime.valid_binding_branch(args.old_branch) or not runtime.valid_binding_worktree(
        args.old_worktree_key
    ):
        raise RuntimeError("invalid retained worktree identity")
    if (meta.get("branch"), meta.get("worktree_key")) != (
        args.old_branch,
        args.old_worktree_key,
    ):
        raise RuntimeError("retained worktree identity does not match")


def git(runtime: Any, repository: Path, *args: str, check: bool = True) -> Any:
    """Run Git without inheriting repository or configuration overrides."""
    unset = [item for name in os.environ if name.startswith("GIT_") for item in ("-u", name)]
    return runtime.run(
        [
            "env",
            *unset,
            "GIT_GRAFT_FILE=/dev/null",
            "git",
            "--no-replace-objects",
            "-C",
            str(repository),
            *args,
        ],
        check=check,
    )


def remote_identity(runtime: Any, repository: Path) -> tuple[str, str]:
    """Identify a remote by its host and repository, independently of SSH/HTTPS."""
    result = git(runtime, repository, "remote", "get-url", "origin", check=False)
    origin = result.stdout.strip()
    if result.returncode != 0:
        raise RuntimeError("replacement clone requires a configured product origin")
    if origin.startswith("git@") and ":" in origin:
        host, path = origin[4:].split(":", 1)
    else:
        parsed = urlsplit(origin)
        if parsed.scheme not in {"https", "ssh", "git"} or not parsed.hostname:
            raise RuntimeError("replacement clone requires a network product origin")
        if parsed.port is not None or parsed.query or parsed.fragment:
            raise RuntimeError("replacement clone origin is not a canonical product origin")
        host, path = parsed.hostname, parsed.path
    return host.lower(), runtime.repository_slug(path)


def require_checkpoint_ancestry(
    runtime: Any, product: Path, clone: Path, meta: dict[str, Any]
) -> None:
    trusted = meta.get("product_history_anchor") or meta.get("checkpoint_commit")
    if not isinstance(trusted, str) or not runtime.re.fullmatch(r"[0-9a-f]{40}", trusted):
        raise RuntimeError("independent clone recovery requires a durable task checkpoint commit")
    exists = git(runtime, product, "cat-file", "-e", f"{trusted}^{{commit}}", check=False)
    if exists.returncode != 0:
        raise RuntimeError("task checkpoint commit is unavailable in the product checkout")
    continuity = git(runtime, clone, "merge-base", "--is-ancestor", trusted, "HEAD", check=False)
    if continuity.returncode != 0:
        raise RuntimeError("replacement clone must descend from the durable task checkpoint commit")


def require_latest_checkpoint(runtime: Any, checkout: Path, meta: dict[str, Any]) -> None:
    latest = meta.get("checkpoint_commit")
    if not latest:
        return
    if not isinstance(latest, str) or not runtime.re.fullmatch(r"[0-9a-f]{40}", latest):
        raise RuntimeError("invalid latest task checkpoint commit")
    continuity = git(runtime, checkout, "merge-base", "--is-ancestor", latest, "HEAD", check=False)
    if continuity.returncode != 0:
        raise RuntimeError("replacement worktree must descend from the latest task checkpoint")


def require_registered_worktree(runtime: Any, product: Path, target: Path, checkout: Path) -> None:
    """Verify the checkout and registry both point to the same linked worktree."""
    root = git(runtime, checkout, "rev-parse", "--show-toplevel", check=False)
    common = git(runtime, checkout, "rev-parse", "--git-common-dir", check=False)
    actual = git(runtime, checkout, "rev-parse", "--absolute-git-dir", check=False)
    product_common = git(runtime, product, "rev-parse", "--git-common-dir", check=False)
    if any(item.returncode != 0 for item in (root, common, actual, product_common)):
        raise RuntimeError("registered product worktree has invalid Git metadata")

    def absolute(base: Path, value: str) -> Path:
        path = Path(value.strip())
        return (path if path.is_absolute() else base / path).resolve()

    expected_common = absolute(product, product_common.stdout)
    actual_git = absolute(target, actual.stdout)
    try:
        backlink = (actual_git / "gitdir").read_text(encoding="utf-8").strip()
    except (OSError, UnicodeError) as error:
        raise RuntimeError("registered product worktree has invalid Git metadata") from error
    if (
        absolute(checkout, root.stdout) != target.resolve()
        or absolute(checkout, common.stdout) != expected_common
        or actual_git.parent != expected_common / "worktrees"
        or absolute(actual_git, backlink) != (target / ".git").resolve()
    ):
        raise RuntimeError("registered product worktree Git metadata does not match product")


def require_independent_clone_link(
    runtime: Any, target: Path, checkout: Path, common: Path
) -> Path:
    """Validate the parent clone and its explicit registration of this linked checkout."""
    clone = common.parent
    if common.name != ".git" or not common.is_dir() or common.is_symlink():
        raise RuntimeError("replacement must be a configured product worktree or clone")
    root = git(runtime, clone, "rev-parse", "--show-toplevel", check=False)
    clone_common = git(runtime, clone, "rev-parse", "--git-common-dir", check=False)
    clone_common_path = Path(clone_common.stdout.strip())
    if not clone_common_path.is_absolute():
        clone_common_path = clone / clone_common_path
    if (
        root.returncode
        or Path(root.stdout.strip()).resolve() != clone.resolve()
        or clone_common.returncode
        or clone_common_path.resolve() != common.resolve()
    ):
        raise RuntimeError("replacement must be a configured product worktree or clone")
    listing = git(runtime, clone, "worktree", "list", "--porcelain")
    matches = [
        path
        for path, _head, _branch in runtime.parse_worktree_listing(listing.stdout)
        if path.resolve() == target.resolve()
    ]
    if len(matches) != 1:
        raise RuntimeError("replacement linked worktree is not registered to its clone")
    require_registered_worktree(runtime, clone, target, checkout)
    return clone


def independent_clone(runtime: Any, target: Path, descriptor: Path) -> Path:
    dot_git = descriptor / ".git"
    root = git(runtime, descriptor, "rev-parse", "--show-toplevel", check=False)
    common = git(runtime, descriptor, "rev-parse", "--git-common-dir", check=False)
    common_path = Path(common.stdout.strip())
    if not common_path.is_absolute():
        common_path = descriptor / common_path
    if (
        root.returncode != 0
        or Path(root.stdout.strip()).resolve() != target.resolve()
        or common.returncode != 0
    ):
        raise RuntimeError("replacement must be a configured product worktree or clone")
    if dot_git.is_dir() and not dot_git.is_symlink():
        if common_path.resolve() != dot_git.resolve():
            raise RuntimeError("replacement must be a configured product worktree or clone")
        return descriptor
    if dot_git.is_file() and not dot_git.is_symlink():
        return require_independent_clone_link(runtime, target, descriptor, common_path.resolve())
    raise RuntimeError("replacement must be a configured product worktree or clone")


def apply_checkpoint_binding(args: Any, meta: dict[str, Any]) -> None:
    binding = getattr(args, "checkpoint_binding", None)
    if binding is not None and binding != (meta.get("worktree_key"), meta.get("branch")):
        raise RuntimeError("checkpoint worktree binding changed during capture")
    if hasattr(args, "checkpoint_previous") and args.checkpoint_previous != meta.get(
        "checkpoint_commit"
    ):
        raise RuntimeError("checkpoint source changed during capture")
    if hasattr(args, "checkpoint_anchor_before") and args.checkpoint_anchor_before != meta.get(
        "product_history_anchor"
    ):
        raise RuntimeError("checkpoint product history anchor changed during capture")
    anchor = getattr(args, "product_history_anchor", None)
    existing = meta.get("product_history_anchor")
    if existing and anchor and existing != anchor:
        raise RuntimeError("checkpoint product history anchor changed during capture")
    if anchor:
        meta["product_history_anchor"] = anchor


def checkpoint_anchor(runtime: Any, product: Path, meta: dict[str, Any]) -> str:
    """Use a recorded product ancestor or the configured checkout HEAD for bootstrap."""
    anchor = meta.get("product_history_anchor")
    if anchor:
        if not isinstance(anchor, str) or not runtime.re.fullmatch(r"[0-9a-f]{40}", anchor):
            raise RuntimeError("invalid product history anchor")
        if git(runtime, product, "cat-file", "-e", f"{anchor}^{{commit}}", check=False).returncode:
            raise RuntimeError("product history anchor is unavailable in the product checkout")
        return anchor
    previous = meta.get("checkpoint_commit")
    if (
        isinstance(previous, str)
        and runtime.re.fullmatch(r"[0-9a-f]{40}", previous)
        and not git(
            runtime, product, "cat-file", "-e", f"{previous}^{{commit}}", check=False
        ).returncode
    ):
        return previous
    result = git(runtime, product, "rev-parse", "--verify", "HEAD^{commit}", check=False)
    anchor = result.stdout.strip()
    if result.returncode or not runtime.re.fullmatch(r"[0-9a-f]{40}", anchor):
        raise RuntimeError("cannot bootstrap product history anchor from configured checkout")
    return str(anchor)


def migrate_legacy_checkpoint(
    runtime: Any, args: Any, meta: dict[str, Any], product: Path, checkout: Path
) -> bool:
    legacy = getattr(args, "migrate_legacy_state_checkpoint", "")
    if not legacy:
        return False
    if meta.get("product_history_anchor"):
        raise RuntimeError("legacy migration cannot replace an established product checkpoint")
    if legacy != meta.get("checkpoint_commit") or not runtime.re.fullmatch(r"[0-9a-f]{40}", legacy):
        raise RuntimeError("legacy migration requires the exact retained checkpoint commit")
    state_commit = git(runtime, runtime.ROOT, "cat-file", "-e", f"{legacy}^{{commit}}", check=False)
    product_commit = git(runtime, product, "cat-file", "-e", f"{legacy}^{{commit}}", check=False)
    clone_commit = git(runtime, checkout, "cat-file", "-e", f"{legacy}^{{commit}}", check=False)
    if state_commit.returncode or not product_commit.returncode or not clone_commit.returncode:
        raise RuntimeError("legacy migration requires a state-only checkpoint commit")
    state_history = git(
        runtime, runtime.ROOT, "merge-base", "--is-ancestor", legacy, "HEAD", check=False
    )
    if state_history.returncode:
        raise RuntimeError("legacy checkpoint must belong to the state repository history")
    args.legacy_audit = f" Migrated legacy state checkpoint {legacy}."
    return True


def checkpoint_source(runtime: Any, args: Any) -> str:
    """Validate the task binding and capture its product HEAD from any invocation."""
    _, meta, _ = runtime.locate(args.task)
    runtime.assert_invocation_worktree(meta)
    args.checkpoint_binding = (meta.get("worktree_key"), meta.get("branch"))
    args.checkpoint_anchor_before = meta.get("product_history_anchor")
    args.checkpoint_previous = meta.get("checkpoint_commit")
    if not meta.get("worktree_key"):
        if getattr(args, "migrate_legacy_state_checkpoint", ""):
            raise RuntimeError("legacy checkpoint migration requires a bound product worktree")
        return str(
            runtime.run(["git", "-C", str(runtime.ROOT), "rev-parse", "HEAD"]).stdout.strip()
        )
    settings = runtime.config()
    root = Path(str(settings["projects_root"]))
    product = root / str(settings["product_worktree"])
    branch = str(meta.get("branch") or "")
    if not runtime.valid_binding_branch(branch):
        raise RuntimeError("checkpoint requires the bound product branch")
    binding = SimpleNamespace(branch=branch, worktree_key=str(meta["worktree_key"]))
    with runtime.change_drift.bound_worktree(
        meta, root, str(settings["product_worktree"])
    ) as checkout:
        anchor = checkpoint_anchor(runtime, product, meta)
        candidate = {**meta, "product_history_anchor": anchor}
        if migrate_legacy_checkpoint(runtime, args, meta, product, checkout):
            candidate["checkpoint_commit"] = ""
        require_product_worktree(runtime, binding, candidate, checkout=checkout)
        actual = git(runtime, checkout, "symbolic-ref", "--short", "-q", "HEAD")
        if actual.stdout.strip() != branch:
            raise RuntimeError("checkpoint worktree branch does not match task")
        source = str(git(runtime, checkout, "rev-parse", "HEAD").stdout.strip())
        args.product_history_anchor = anchor
        return source


def require_product_worktree(
    runtime: Any, args: Any, meta: dict[str, Any], *, checkout: Path | None = None
) -> None:
    """Require the exact direct child to be a product checkout on the branch."""
    settings = runtime.config()
    projects_root = Path(str(settings["projects_root"]))
    product = projects_root / str(settings["product_worktree"])
    target = projects_root / args.worktree_key
    with runtime.change_drift.bound_worktree(
        {"worktree_key": args.worktree_key}, projects_root, str(settings["product_worktree"])
    ) as bound:
        descriptor = checkout if checkout is not None else bound
        if descriptor.resolve() != bound.resolve():
            raise RuntimeError("bound product worktree changed during validation")
        listed = git(runtime, product, "worktree", "list", "--porcelain")
        matches = [
            (path, branch)
            for path, _head, branch in runtime.parse_worktree_listing(listed.stdout)
            if path.resolve() == target.resolve()
        ]
        if matches:
            if len(matches) != 1 or matches[0][1] != args.branch:
                raise RuntimeError("replacement product worktree is not on the requested branch")
            require_registered_worktree(runtime, product, target, descriptor)
        else:
            clone = independent_clone(runtime, target, descriptor)
            try:
                configured = remote_identity(runtime, product)
                replacement = remote_identity(runtime, clone)
            except (RuntimeError, ValueError) as error:
                raise RuntimeError(
                    "replacement clone does not match the configured product origin"
                ) from error
            expected = runtime.repository_slug(runtime.project_binding()["product_repository"])
            if configured != replacement or configured[1] != expected:
                raise RuntimeError("replacement clone does not match the configured product origin")
            require_checkpoint_ancestry(runtime, product, descriptor, meta)
        require_latest_checkpoint(runtime, descriptor, meta)
        actual = git(runtime, descriptor, "symbolic-ref", "--short", "-q", "HEAD", check=False)
        if actual.returncode != 0 or actual.stdout.strip() != args.branch:
            raise RuntimeError("replacement worktree branch does not match the requested branch")


def recover(namespace: dict[str, Any], args: Any, meta: dict[str, Any], tasks: list[Any]) -> str:
    """Recover one exact inactive binding while retaining its audit trail."""
    runtime = SimpleNamespace(**namespace)
    require_recoverable(runtime, args, meta)
    if bool(args.branch) != bool(args.worktree_key):
        raise RuntimeError("replacement branch and worktree key must be supplied together")
    if args.branch and (
        not runtime.valid_binding_branch(args.branch)
        or not runtime.valid_binding_worktree(args.worktree_key)
    ):
        raise RuntimeError("invalid replacement worktree identity")
    if args.branch and runtime.binding_identity_conflicts(args, meta, tasks):
        raise RuntimeError("replacement worktree identity conflicts with an active task")
    if (args.branch, args.worktree_key) == (args.old_branch, args.old_worktree_key):
        raise RuntimeError("replacement worktree identity must differ")
    if args.branch:
        require_product_worktree(runtime, args, meta)
    if not isinstance(args.note, str) or not args.note.strip() or len(args.note) > 500:
        raise RuntimeError("binding recovery requires a bounded nonempty note")
    if (
        "\n" in args.note
        or "\r" in args.note
        or runtime.private_text_errors(Path("tasks/recovery.md"), args.note)
    ):
        raise RuntimeError("binding recovery note must be a single privacy-safe line")
    runtime.retry_circuit.require_no_live_reservation(meta, runtime.now())
    candidate = dict(meta)
    retired = retire_envelope(runtime, candidate)
    new_key = args.worktree_key or "none"
    new_branch = args.branch or "none"
    note = (
        f"Recovered worktree binding {args.old_worktree_key} on {args.old_branch} to "
        f"{new_key} on {new_branch}: {args.note.strip()}{retired}"
    )
    if runtime.private_text_errors(Path("tasks/recovery.md"), note):
        raise RuntimeError("binding recovery audit must be privacy-safe")
    candidate.update(branch=args.branch, worktree_key=args.worktree_key)
    meta.clear()
    meta.update(candidate)
    return note


def retire_envelope(runtime: Any, meta: dict[str, Any]) -> str:
    """Record the old immutable authority and require a freshly bound envelope."""
    fields = (
        "execution_envelope_ref",
        "execution_envelope_revision",
        "execution_envelope_task_revision",
        "execution_envelope_digest",
        "execution_envelope",
    )
    if not any(meta.get(field) is not None for field in fields):
        return ""
    envelope = meta.get("execution_envelope")
    if (
        not runtime.execution_envelope.valid_binding(meta)
        or not isinstance(envelope, dict)
        or runtime.execution_envelope.errors(envelope)
        or runtime.execution_envelope.canonical_digest(envelope)
        != meta.get("execution_envelope_digest")
        or envelope.get("task") != meta.get("id")
        or envelope.get("envelope_revision") != meta.get("execution_envelope_revision")
        or envelope.get("task_revision") != meta.get("execution_envelope_task_revision")
    ):
        raise RuntimeError("cannot retire an incoherent execution envelope")
    reference = meta["execution_envelope_ref"]
    digest = meta["execution_envelope_digest"]
    revision = meta["execution_envelope_revision"]
    task_revision = meta["execution_envelope_task_revision"]
    meta["execution_envelope_retired"] = {field: meta[field] for field in fields}
    for field in fields:
        meta.pop(field, None)
    meta["execution_envelope_rebind_required"] = True
    return (
        f"; retired envelope {reference} revision {revision} task revision {task_revision}"
        f" digest {digest}; fresh envelope binding required"
    )
