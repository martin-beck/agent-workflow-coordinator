# Copyright (C) Huawei Technologies Co., Ltd. 2026. All rights reserved.
# SPDX-License-Identifier: MIT
"""Isolated metadata for a single linked-worktree publication.

This module deliberately does not open a repository through its Git configuration.
Only a selected branch and an explicitly validated HTTPS origin enter the view.
"""

from __future__ import annotations

import os
import re
import resource
import shutil
import signal
import stat
import subprocess
import tempfile
import threading
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from pathlib import Path
from types import FrameType
from typing import Any
from urllib.parse import urlsplit

MAX_METADATA = 65536
OID = re.compile(r"^[0-9a-f]{40}$")
BRANCH = re.compile(r"^refs/heads/[A-Za-z0-9][A-Za-z0-9._/-]*$")
PERMISSION_REMEDY = (
    "; use an independently reviewed private clone or remove group/other write "
    "access from the checkout and Git metadata, then retry"
)
REAP_UNCONFIRMED_EXIT = 125


class ReapUnconfirmedError(RuntimeError):
    """A child may still be alive; retain the publication fence for recovery."""


class ProjectionDirectory:
    """Explicitly managed private projection directory."""

    def __init__(self, parent: str | None) -> None:
        self.name = tempfile.mkdtemp(prefix=".handoff-git-", dir=parent)

    def cleanup(self) -> None:
        shutil.rmtree(self.name)


@contextmanager
def defer_termination() -> Iterator[None]:
    """Defer catchable termination until subprocess ownership is established."""
    if threading.current_thread() is not threading.main_thread():
        raise RuntimeError("linked publication helper must run on its main thread")
    pending: int | None = None
    previous_int = signal.getsignal(signal.SIGINT)
    previous_term = signal.getsignal(signal.SIGTERM)
    term_installed = False

    def defer(signum: int, _frame: FrameType | None) -> None:
        nonlocal pending
        pending = signum

    failure: BaseException | None = None
    signal.signal(signal.SIGINT, defer)
    try:
        signal.signal(signal.SIGTERM, defer)
        term_installed = True
        yield
    except BaseException as error:
        failure = error
    if not isinstance(failure, ReapUnconfirmedError):
        try:
            if term_installed:
                signal.signal(signal.SIGTERM, previous_term)
        finally:
            signal.signal(signal.SIGINT, previous_int)
    if failure is not None:
        raise failure
    if pending is not None:
        raise SystemExit(128 + pending)


@contextmanager
def owned_child(
    command: list[str], *, unconfirmed_descendants: bool = False, **kwargs: Any
) -> Iterator[subprocess.Popen[bytes]]:
    """Own a child before delivering pending termination; reap it before exit."""
    child: subprocess.Popen[bytes] | None = None
    try:
        with defer_termination():
            child = subprocess.Popen(command, **kwargs)  # noqa: S603
        yield child
    finally:
        if child is not None:
            with defer_termination():
                try:
                    running = child.poll() is None
                    if running:
                        with suppress(ProcessLookupError):
                            child.kill()
                        child.wait(timeout=5)
                except (OSError, subprocess.TimeoutExpired) as error:
                    raise ReapUnconfirmedError(
                        "linked publication child termination is unconfirmed; "
                        "preserve locks and projection and inspect running processes"
                    ) from error
                if running and unconfirmed_descendants:
                    raise ReapUnconfirmedError(
                        "linked publication sandbox descendant termination is unconfirmed; "
                        "preserve locks and projection and inspect running processes"
                    )


def _read_file(directory: int, name: str, limit: int = MAX_METADATA) -> bytes:
    """Read one bounded regular file without following its final component."""
    try:
        descriptor = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        try:
            if not stat.S_ISREG(os.fstat(descriptor).st_mode):
                raise RuntimeError("linked Git metadata is not a regular file")
            if _mount_id(descriptor) != _mount_id(directory):
                raise RuntimeError("linked Git metadata crosses a mount boundary")
            if os.fstat(descriptor).st_uid != os.geteuid() or os.fstat(descriptor).st_mode & 0o022:
                raise RuntimeError(
                    "linked Git metadata is writable by other users" + PERMISSION_REMEDY
                )
            if os.fstat(descriptor).st_nlink != 1 or os.listxattr(descriptor):
                raise RuntimeError("linked Git metadata has unsafe links or extended attributes")
            data = os.read(descriptor, limit + 1)
        finally:
            os.close(descriptor)
    except OSError as error:
        raise RuntimeError("linked Git metadata is unavailable or unsafe") from error
    if len(data) > limit or b"\x00" in data:
        raise RuntimeError("linked Git metadata exceeds its bound or is malformed")
    return data


def _read_nested(directory: int, name: str) -> bytes:
    parts = Path(name).parts
    current = os.dup(directory)
    try:
        for part in parts[:-1]:
            following = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=current)
            os.close(current)
            current = following
            _secure_directory(current)
            if _mount_id(current) != _mount_id(directory):
                raise RuntimeError("linked Git reference crosses a mount boundary")
        return _read_file(current, parts[-1])
    except OSError as error:
        raise RuntimeError("linked Git reference path is unsafe") from error
    finally:
        os.close(current)


def _directory(path: Path) -> int:
    """Open every directory component without following symlinks."""
    if not path.is_absolute():
        raise RuntimeError("linked Git directory must be absolute")
    current = os.open("/", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for part in path.parts[1:]:
            if part in {"", ".", ".."}:
                raise RuntimeError("linked Git directory contains an unsafe component")
            following = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=current)
            os.close(current)
            current = following
        return current
    except BaseException:
        os.close(current)
        raise


def _secure_directory(descriptor: int) -> None:
    info = os.fstat(descriptor)
    if info.st_uid != os.geteuid() or info.st_mode & 0o022 or os.listxattr(descriptor):
        raise RuntimeError(
            "linked Git metadata directory is writable by others or has extended attributes"
            + PERMISSION_REMEDY
        )


def _mount_id(descriptor: int) -> str:
    with Path(f"/proc/self/fdinfo/{descriptor}").open(encoding="ascii") as info:
        for line in info:
            if line.startswith("mnt_id:"):
                return line.partition(":")[2].strip()
    raise RuntimeError("linked Git object mount identity is unavailable")


def _origin(config: bytes) -> str:
    """Extract one literal HTTPS origin without activating Git include directives."""
    try:
        result = subprocess.run(  # noqa: S603 -- fixed Git configuration parser argv.
            [
                shutil.which("git") or "",
                "config",
                "--no-includes",
                "--null",
                "--file",
                "-",
                "--get-all",
                "remote.origin.url",
            ],
            input=config,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=10,
            check=False,
            env={"PATH": "/usr/bin:/bin", "HOME": "/nonexistent", "GIT_CONFIG_NOSYSTEM": "1"},
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise RuntimeError("cannot parse linked Git origin") from error
    if result.returncode or not result.stdout.endswith(b"\x00"):
        raise RuntimeError("linked Git repository requires one literal origin URL")
    entries = result.stdout[:-1].split(b"\x00")
    try:
        url = entries[0].decode("ascii") if len(entries) == 1 else ""
        parsed = urlsplit(url)
        valid = (
            parsed.scheme == "https"
            and bool(parsed.hostname)
            and parsed.username is None
            and parsed.password is None
            and not parsed.query
            and not parsed.fragment
            and bool(parsed.path and parsed.path != "/")
            and not any(ord(character) < 33 for character in url)
            and parsed.port in (None, 443)
        )
    except (UnicodeError, ValueError):
        valid = False
        url = ""
    if not valid:
        raise RuntimeError("linked Git origin must be one credential-free HTTPS URL")
    return url


def _validate_config(config: bytes) -> None:
    """Reject repository formats that a fresh SHA-1 projection cannot preserve."""
    result = subprocess.run(  # noqa: S603 -- fixed Git configuration parser argv.
        [
            shutil.which("git") or "",
            "config",
            "--no-includes",
            "--null",
            "--file",
            "-",
            "--get-regexp",
            "^(core\\.repositoryformatversion|extensions\\..*)$",
        ],
        input=config,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        timeout=10,
        check=False,
        env={"PATH": "/usr/bin:/bin", "HOME": "/nonexistent", "GIT_CONFIG_NOSYSTEM": "1"},
    )
    if result.returncode not in (0, 1):
        raise RuntimeError("linked Git configuration is malformed")
    versions = 0
    for item in result.stdout.split(b"\x00"):
        if not item:
            continue
        key, separator, value = item.partition(b"\n")
        if not separator or key.lower() != b"core.repositoryformatversion" or value != b"0":
            raise RuntimeError("linked Git repository format is unsupported")
        versions += 1
    if versions != 1:
        raise RuntimeError("linked Git repository format is ambiguous")


def _no_symlinks(directory: int) -> None:  # noqa: C901
    """Reject symlinks in an object store before Git traverses its contents."""
    budget = [1_000_000]
    mount_id = _mount_id(directory)

    def scan(current: int, depth: int) -> None:  # noqa: C901
        if depth > 3:
            raise RuntimeError("linked Git object store nesting is unsupported")
        if _mount_id(current) != mount_id:
            raise RuntimeError("linked Git object store contains a nested mount")
        _secure_directory(current)
        if os.fstat(current).st_dev != os.fstat(directory).st_dev:
            raise RuntimeError("linked Git object store crosses a filesystem boundary")
        with os.scandir(current) as entries:
            for entry in entries:
                budget[0] -= 1
                if budget[0] < 0:
                    raise RuntimeError("linked Git object store exceeds the entry limit")
                info = entry.stat(follow_symlinks=False)
                if stat.S_ISLNK(info.st_mode):
                    raise RuntimeError("linked Git object store contains a symlink")
                if stat.S_ISREG(info.st_mode) and info.st_nlink != 1:
                    raise RuntimeError("linked Git object store contains a hard-linked file")
                if info.st_dev != os.fstat(directory).st_dev:
                    raise RuntimeError("linked Git object store crosses a filesystem boundary")
                if stat.S_ISREG(info.st_mode):
                    descriptor = os.open(entry.name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=current)
                    try:
                        if not os.path.samestat(info, os.fstat(descriptor)):
                            raise RuntimeError("linked Git object store changed during validation")
                        if _mount_id(descriptor) != mount_id:
                            raise RuntimeError("linked Git object store contains a nested mount")
                        if os.listxattr(descriptor):
                            raise RuntimeError(
                                "linked Git object store contains extended attributes"
                            )
                    finally:
                        os.close(descriptor)
                if stat.S_ISREG(info.st_mode) and info.st_mode & 0o022:
                    raise RuntimeError(
                        "linked Git object store contains a writable-by-others file"
                        + PERMISSION_REMEDY
                    )
                if stat.S_ISDIR(info.st_mode) and info.st_mode & 0o022:
                    raise RuntimeError(
                        "linked Git object store contains a writable-by-others directory"
                        + PERMISSION_REMEDY
                    )
                if info.st_uid != os.geteuid():
                    raise RuntimeError("linked Git object store has an unexpected owner")
                if not stat.S_ISREG(info.st_mode) and not stat.S_ISDIR(info.st_mode):
                    raise RuntimeError("linked Git object store contains a special file")
                if stat.S_ISREG(info.st_mode) and entry.name.endswith(".promisor"):
                    raise RuntimeError("linked Git repository uses partial clone objects")
                if depth == 1 and entry.name in {"alternates", "http-alternates"}:
                    raise RuntimeError("linked Git repository uses alternate objects")
                if stat.S_ISDIR(info.st_mode):
                    child = os.open(
                        entry.name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=current
                    )
                    try:
                        if not os.path.samestat(info, os.fstat(child)):
                            raise RuntimeError("linked Git object store changed during validation")
                        if os.listxattr(child):
                            raise RuntimeError(
                                "linked Git object store contains extended attributes"
                            )
                        scan(child, depth + 1)
                    finally:
                        os.close(child)

    scan(directory, 0)


def linked_metadata(root_fd: int, expected_branch: str | None = None) -> tuple[str, str, str, int]:  # noqa: C901
    """Validate the linked checkout and return branch, oid, origin and object-dir fd.

    The caller owns the returned descriptor. Unborn, detached, packed-ref, shallow,
    alternate-object and non-SHA-1 repositories currently fail closed.
    """
    try:
        pointer = _read_file(root_fd, ".git").decode("utf-8", errors="strict").strip()
    except UnicodeError as error:
        raise RuntimeError("linked Git pointer is malformed") from error
    if not pointer.startswith("gitdir: "):
        raise RuntimeError("linked Git pointer is malformed")
    gitdir = Path(pointer.removeprefix("gitdir: "))
    if gitdir.parent.name != "worktrees" or gitdir.parent.parent.name != ".git":
        raise RuntimeError("linked Git directory is not a standard worktree directory")
    if not gitdir.is_absolute() or any(part in {".", ".."} for part in gitdir.parts):
        raise RuntimeError("linked Git directory is not an absolute canonical path")
    common = gitdir.parent.parent
    checkout_path = Path(f"/proc/self/fd/{root_fd}").readlink()
    if (
        not checkout_path.is_absolute()
        or checkout_path.parent != gitdir.parent.parent.parent.parent
    ):
        raise RuntimeError("linked Git source repository is outside the projects root")
    _secure_directory(root_fd)
    root_pointer = os.open(".git", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=root_fd)
    try:
        if _mount_id(root_pointer) != _mount_id(root_fd):
            raise RuntimeError("linked Git pointer crosses a mount boundary")
    finally:
        os.close(root_pointer)
    projects_fd = os.open("..", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=root_fd)
    try:
        _secure_directory(projects_fd)
    finally:
        os.close(projects_fd)
    source_parent = _directory(gitdir.parent.parent.parent)
    try:
        _secure_directory(source_parent)
    finally:
        os.close(source_parent)
    git_fd = _directory(gitdir)
    try:
        common_fd = _directory(common)
    except BaseException:
        os.close(git_fd)
        raise
    try:
        _secure_directory(git_fd)
        _secure_directory(common_fd)
        worktrees_fd = os.open(
            "worktrees", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=common_fd
        )
        try:
            _secure_directory(worktrees_fd)
            registered_fd = os.open(
                gitdir.name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=worktrees_fd
            )
            try:
                if not os.path.samestat(os.fstat(registered_fd), os.fstat(git_fd)):
                    raise RuntimeError("linked Git worktree registration changed")
                if _mount_id(registered_fd) != _mount_id(git_fd):
                    raise RuntimeError("linked Git worktree registration mount changed")
            finally:
                os.close(registered_fd)
        finally:
            os.close(worktrees_fd)
        source_parent = _directory(gitdir.parent.parent.parent)
        try:
            _secure_directory(source_parent)
            checkout_parent = os.open(
                "..", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=root_fd
            )
            try:
                source_grandparent = os.open(
                    "..", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=source_parent
                )
                try:
                    if not os.path.samestat(
                        os.fstat(checkout_parent), os.fstat(source_grandparent)
                    ):
                        raise RuntimeError(
                            "linked Git source repository moved outside the projects root"
                        )
                finally:
                    os.close(source_grandparent)
            finally:
                os.close(checkout_parent)
            common_check = os.open(
                ".git", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=source_parent
            )
            try:
                if not os.path.samestat(os.fstat(common_check), os.fstat(common_fd)):
                    raise RuntimeError("linked Git common directory changed")
                if _mount_id(common_check) != _mount_id(common_fd):
                    raise RuntimeError("linked Git common directory mount changed")
            finally:
                os.close(common_check)
        finally:
            os.close(source_parent)
        backlink = Path(_read_file(git_fd, "gitdir").decode("utf-8").strip())
        if backlink.name != ".git" or not backlink.is_absolute():
            raise RuntimeError("linked Git worktree backlink is invalid")
        if backlink != checkout_path / ".git":
            raise RuntimeError("linked Git worktree backlink names another checkout")
        if _read_file(root_fd, ".git").decode("utf-8").strip() != pointer:
            raise RuntimeError("linked Git worktree pointer changed during validation")
        if any(part in {".", ".."} for part in backlink.parts):
            raise RuntimeError("linked Git worktree backlink is not canonical")
        if backlink.parent.parent != gitdir.parent.parent.parent.parent:
            raise RuntimeError("linked Git worktree backlink leaves the projects root")
        backlink_fd = _directory(backlink.parent)
        try:
            if os.path.samestat(os.fstat(backlink_fd), os.fstat(root_fd)) is False:
                raise RuntimeError("linked Git worktree backlink names another checkout")
            if _mount_id(backlink_fd) != _mount_id(root_fd):
                raise RuntimeError("linked Git worktree backlink crosses a mount boundary")
        finally:
            os.close(backlink_fd)
        relative_common = _read_file(git_fd, "commondir").decode("utf-8").strip()
        if relative_common != "../..":
            raise RuntimeError("linked Git common directory is not canonical")
        head = _read_file(git_fd, "HEAD").decode("ascii").strip()
        if not head.startswith("ref: ") or not BRANCH.fullmatch(head[5:]):
            raise RuntimeError("linked Git HEAD must name a valid branch")
        branch = head[5:]
        if expected_branch is not None and branch != "refs/heads/" + expected_branch:
            raise RuntimeError("linked Git HEAD does not match the authorized branch")
        if (
            any(
                part in {"", ".", ".."} or part.endswith(".lock") or part.startswith(".")
                for part in branch.split("/")
            )
            or ".." in branch
            or "@{" in branch
            or branch.endswith(".")
        ):
            raise RuntimeError("linked Git HEAD names an unsafe branch")
        oid = _read_nested(common_fd, branch).decode("ascii").strip()
        if not OID.fullmatch(oid):
            raise RuntimeError("linked Git branch must name a SHA-1 commit")
        config = _read_file(common_fd, "config")
        _validate_config(config)
        origin = _origin(config)
        objects = os.open("objects", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=common_fd)
        try:
            if os.fstat(objects).st_dev != os.fstat(common_fd).st_dev:
                raise RuntimeError("linked Git object store crosses a filesystem boundary")
            if _mount_id(objects) != _mount_id(common_fd):
                raise RuntimeError("linked Git object store contains a nested mount")
            if os.fstat(objects).st_mode & 0o022:
                raise RuntimeError(
                    "linked Git object store is writable by others" + PERMISSION_REMEDY
                )
            if os.fstat(objects).st_uid != os.geteuid():
                raise RuntimeError("linked Git object store has an unexpected owner")
            if os.listxattr(objects):
                raise RuntimeError("linked Git object store contains extended attributes")
            _no_symlinks(objects)
        except BaseException:
            os.close(objects)
            raise
        try:
            os.stat("shallow", dir_fd=common_fd, follow_symlinks=False)
        except FileNotFoundError:
            pass
        else:
            os.close(objects)
            raise RuntimeError("linked Git repository uses a shallow object history")
    except (OSError, UnicodeError) as error:
        raise RuntimeError("linked Git metadata is unavailable or malformed") from error
    finally:
        os.close(git_fd)
        os.close(common_fd)
    return branch, oid, origin, objects


@contextmanager
def publication_fence(root_fd: int, branch: str, expected_head: str) -> Iterator[None]:  # noqa: C901
    """Hold Git-compatible locks while projecting one checkpointed branch.

    A crashed coordinator may leave lockfiles behind: Git and subsequent
    publications then fail closed until an operator verifies and removes them.
    """
    if not OID.fullmatch(expected_head):
        raise RuntimeError("linked Git publication requires a checkpointed commit")
    selected, head, _origin_url, objects = linked_metadata(root_fd, branch)
    os.close(objects)
    if head != expected_head:
        raise RuntimeError("linked Git HEAD differs from the checkpointed commit")
    pointer = _read_file(root_fd, ".git").decode("utf-8").strip()
    gitdir = Path(pointer.removeprefix("gitdir: "))
    git_fd = _directory(gitdir)
    try:
        common_fd = _directory(gitdir.parent.parent)
    except BaseException:
        os.close(git_fd)
        raise
    descriptors: list[tuple[int, str, int]] = []
    parents: list[int] = [git_fd, common_fd]
    retain = False
    try:
        _secure_directory(git_fd)
        _secure_directory(common_fd)
        reference = selected.split("/")
        ref_parent = os.dup(common_fd)
        parents.append(ref_parent)
        for component in reference[:-1]:
            following = os.open(
                component, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=ref_parent
            )
            parents.append(following)
            ref_parent = following
            _secure_directory(ref_parent)
            if _mount_id(ref_parent) != _mount_id(common_fd):
                raise RuntimeError("linked Git reference crosses a mount boundary")
        for directory, name in ((git_fd, "HEAD.lock"), (ref_parent, reference[-1] + ".lock")):
            try:
                fd = os.open(
                    name,
                    os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                    0o600,
                    dir_fd=directory,
                )
            except FileExistsError as error:
                raise RuntimeError(
                    "linked Git publication is locked; verify the owner "
                    "before removing a stale lock"
                ) from error
            descriptors.append((directory, name, fd))
        current, current_head, _current_origin, objects = linked_metadata(root_fd, branch)
        os.close(objects)
        current_pointer = _read_file(root_fd, ".git").decode("utf-8").strip()
        current_git = _directory(Path(current_pointer.removeprefix("gitdir: ")))
        try:
            if not os.path.samestat(os.fstat(current_git), os.fstat(git_fd)):
                raise RuntimeError("linked Git worktree registration changed during fencing")
        finally:
            os.close(current_git)
        if current != selected or current_head != expected_head:
            raise RuntimeError("linked Git HEAD changed while acquiring the publication fence")
        try:
            yield
        except ReapUnconfirmedError:
            retain = True
            raise
    finally:
        for directory, name, fd in reversed(descriptors):
            try:
                if not retain and os.path.samestat(
                    os.fstat(fd), os.stat(name, dir_fd=directory, follow_symlinks=False)
                ):
                    os.unlink(name, dir_fd=directory)
            except FileNotFoundError:
                pass
            finally:
                os.close(fd)
        for descriptor in reversed(parents):
            os.close(descriptor)


def prepare_checkpoint(args: object, meta: dict[str, object], worktree: Path) -> None:
    """Bind linked publication to the latest reviewed task checkpoint."""
    args._envelope_branch = str(meta.get("branch") or "")  # type: ignore[attr-defined]
    if getattr(args, "_envelope_git_metadata", False) and (worktree / ".git").is_file():
        checkpoint = meta.get("checkpoint_commit")
        if not isinstance(checkpoint, str) or not OID.fullmatch(checkpoint):
            raise RuntimeError("linked publication requires a reviewed task checkpoint")
        args._envelope_expected_head = checkpoint  # type: ignore[attr-defined]


def _projection_command(
    command: list[str], *, timeout: float, input_data: bytes | None = None, **kwargs: Any
) -> None:
    """Stop and reap a projection child before unwinding an interruption."""
    with owned_child(command, **kwargs) as result:
        result.communicate(input=input_data, timeout=timeout)
        if result.returncode:
            raise subprocess.CalledProcessError(result.returncode, command)


def build_projection(
    root_fd: int,
    destination: Path,
    expected_branch: str | None = None,
    expected_head: str | None = None,
) -> None:
    """Populate an isolated object store with only the selected branch closure.

    Git object discovery runs inside a second, network-denied sandbox whose only
    repository input is the descriptor-bound object directory. The resulting
    pack is indexed into the projection; the shared object store is never made
    available to the publication command itself.
    """
    branch, oid, origin, objects_fd = linked_metadata(root_fd, expected_branch)
    try:
        if expected_head is not None and oid != expected_head:
            raise RuntimeError("linked Git HEAD differs from the checkpointed commit")
        gitdir = destination / "git"
        _projection_command(
            [shutil.which("git") or "", "init", "--bare", "-q", str(gitdir)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=10,
            env={"PATH": "/usr/bin:/bin", "HOME": "/nonexistent", "GIT_CONFIG_NOSYSTEM": "1"},
        )
        (gitdir / "config").write_text(
            "[core]\n\trepositoryformatversion = 0\n\tbare = true\n", encoding="ascii"
        )
        os.set_inheritable(objects_fd, True)
        pack = destination / "objects.pack"
        object_mount = f"/proc/self/fd/{objects_fd}"
        command = [
            "bwrap",
            "--die-with-parent",
            "--unshare-pid",
            "--unshare-user",
            "--unshare-net",
            "--uid",
            "0",
            "--gid",
            "0",
            "--tmpfs",
            "/",
            "--clearenv",
            "--setenv",
            "PATH",
            "/usr/bin:/bin",
            "--setenv",
            "HOME",
            "/tmp",  # noqa: S108 -- private sandbox tmpfs.
            "--setenv",
            "GIT_CONFIG_NOSYSTEM",
            "1",
            "--setenv",
            "GIT_NO_REPLACE_OBJECTS",
            "1",
            "--dir",
            "/usr",
            "--ro-bind",
            "/usr",
            "/usr",
            "--symlink",
            "usr/bin",
            "/bin",
            "--symlink",
            "usr/lib",
            "/lib",
            "--symlink",
            "usr/lib64",
            "/lib64",
            "--tmpfs",
            "/tmp",  # noqa: S108 -- private sandbox tmpfs.
            "--proc",
            "/proc",
            "--dev",
            "/dev",
            "--dir",
            "/repository",
            "--ro-bind",
            str(gitdir),
            "/repository/git",
            "--ro-bind",
            object_mount,
            "/repository/git/objects",
            "--",
            "git",
            "--git-dir=/repository/git",
            "pack-objects",
            "--stdout",
            "--revs",
            "--no-reuse-delta",
            "--no-reuse-object",
            "--no-use-bitmap-index",
            "--threads=1",
        ]
        # Git metadata is data, never an inherited configuration or credential source.
        # This runs in the single-threaded sandbox helper, before the user command.
        with pack.open("xb") as output:
            previous_limit = resource.getrlimit(resource.RLIMIT_FSIZE)
            hard_limit = previous_limit[1]
            soft_limit = previous_limit[0]
            limit = (
                256 * 1024 * 1024
                if soft_limit == resource.RLIM_INFINITY
                else min(256 * 1024 * 1024, soft_limit)
            )
            resource.setrlimit(resource.RLIMIT_FSIZE, (limit, hard_limit))
            try:
                _projection_command(
                    command,
                    input_data=(oid + "\n").encode("ascii"),
                    stdin=subprocess.PIPE,
                    stdout=output,
                    stderr=subprocess.DEVNULL,
                    pass_fds=(objects_fd,),
                    timeout=300,
                    env={"PATH": "/usr/bin:/bin"},
                )
            finally:
                resource.setrlimit(resource.RLIMIT_FSIZE, previous_limit)
        with pack.open("rb") as source:
            resource.setrlimit(resource.RLIMIT_FSIZE, (limit, hard_limit))
            try:
                _projection_command(
                    [
                        shutil.which("git") or "",
                        f"--git-dir={gitdir}",
                        "index-pack",
                        "--stdin",
                        "--strict",
                    ],
                    stdin=source,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=300,
                    env={
                        "PATH": "/usr/bin:/bin",
                        "HOME": "/nonexistent",
                        "GIT_CONFIG_NOSYSTEM": "1",
                    },
                )
            finally:
                resource.setrlimit(resource.RLIMIT_FSIZE, previous_limit)
        _projection_command(
            [shutil.which("git") or "", f"--git-dir={gitdir}", "cat-file", "-e", oid + "^{commit}"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=10,
            env={"PATH": "/usr/bin:/bin", "HOME": "/nonexistent", "GIT_CONFIG_NOSYSTEM": "1"},
        )
        pack.unlink()
        reference = gitdir / branch
        reference.parent.mkdir(parents=True, exist_ok=True)
        reference.write_text(oid + "\n", encoding="ascii")
        (gitdir / "HEAD").write_text("ref: " + branch + "\n", encoding="ascii")
        (gitdir / "config").write_text(
            "[core]\n\trepositoryformatversion = 0\n\tbare = false\n"
            '[remote "origin"]\n\turl = ' + origin + "\n",
            encoding="ascii",
        )
        _no_symlinks(objects_fd)
    except (OSError, subprocess.SubprocessError) as error:
        raise RuntimeError("could not build isolated linked Git projection") from error
    finally:
        os.close(objects_fd)


def open_projection(
    root_fd: int,
    expected_branch: str | None = None,
    *,
    parent: str | None = None,
    expected_head: str | None = None,
) -> tuple[ProjectionDirectory, Path]:
    """Create a private temporary projection owned by the caller until cleanup."""
    temporary = ProjectionDirectory(parent)
    prior_term = signal.getsignal(signal.SIGTERM)
    prior_int = signal.getsignal(signal.SIGINT)

    def interrupted(signum: int, _frame: object) -> None:
        raise SystemExit(128 + signum)

    signal.signal(signal.SIGTERM, interrupted)
    signal.signal(signal.SIGINT, interrupted)
    try:
        path = Path(temporary.name)
        build_projection(root_fd, path, expected_branch, expected_head)
        return temporary, path / "git"
    except ReapUnconfirmedError:
        raise
    except BaseException:
        temporary.cleanup()
        raise
    finally:
        signal.signal(signal.SIGTERM, prior_term)
        signal.signal(signal.SIGINT, prior_int)
