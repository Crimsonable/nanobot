"""Linux directory-FD storage: no following user-controlled links or special files."""

from __future__ import annotations

import base64
import ctypes
import errno
import hashlib
import json
import mimetypes
import os
import stat
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from agent_backend.models import digest
from agent_backend.workspace_models import WorkspaceError


def relative(value: str, *, root=False) -> str:
    if root and value == "":
        return value
    parts = value.split("/")
    if (
        not value
        or len(value.encode()) > 4096
        or len(parts) > 128
        or any(p in {"", ".", ".."} or len(p.encode()) > 255 for p in parts)
        or any(c in value for c in "\\\x00\r\n")
        or any(ord(c) < 32 for c in value)
    ):
        raise WorkspaceError("INVALID_PATH", "path must be a relative, literal workspace path")
    return value


def filename(value: str) -> str:
    relative(value)
    if "/" in value:
        raise WorkspaceError("INVALID_NAME", "name must be a single component")
    return value


def version(info):
    return digest(
        [info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns, info.st_ctime_ns]
    )


def directory_identity(info):
    return [info.st_dev, info.st_ino]


def check_kind(info):
    if not stat.S_ISDIR(info.st_mode) and not (stat.S_ISREG(info.st_mode) and info.st_nlink == 1):
        raise WorkspaceError("UNSUPPORTED_ENTRY", "links and special files cannot be accessed", 403)


@contextmanager
def filesystem_errors():
    try:
        yield
    except FileNotFoundError:
        raise WorkspaceError(
            "ENTRY_NOT_FOUND", "entry or parent directory no longer exists", 404
        ) from None
    except FileExistsError:
        raise WorkspaceError(
            "NAME_CONFLICT", "an entry with this name already exists", 409
        ) from None
    except (PermissionError, NotADirectoryError):
        raise WorkspaceError(
            "PATH_FORBIDDEN", "path is not an accessible directory or file", 403
        ) from None
    except OSError as exc:
        if exc.errno in {errno.ELOOP, errno.EMLINK}:
            raise WorkspaceError("PATH_FORBIDDEN", "symbolic links are not accepted", 403) from None
        raise WorkspaceError(
            "STORAGE_ERROR", "storage operation failed", 503, retryable=True
        ) from exc


class WorkspaceStorage:
    def __init__(self, root: Path, identity_id: str, seconds=300):
        self.root, self.identity_id, self.seconds = root, identity_id, seconds

    def entry_id(self, rel):
        if not rel:
            return "root"
        return (
            base64.urlsafe_b64encode(
                json.dumps(
                    [self.identity_id, rel], ensure_ascii=False, separators=(",", ":")
                ).encode()
            )
            .decode()
            .rstrip("=")
        )

    def decode(self, entry_id):
        if entry_id == "root":
            return ""
        try:
            identity, rel = json.loads(
                base64.b64decode(
                    entry_id + "=" * (-len(entry_id) % 4), altchars=b"-_", validate=True
                )
            )
            if identity != self.identity_id or not isinstance(rel, str):
                raise ValueError()
            return relative(rel)
        except (ValueError, TypeError, UnicodeError):
            raise WorkspaceError(
                "ENTRY_NOT_FOUND", "entry does not belong to this workspace", 404
            ) from None

    def open_dir(self, rel=""):
        if os.name != "posix":
            raise WorkspaceError(
                "PLATFORM_UNSUPPORTED", "workspace file operations require Linux", 503
            )
        relative(rel, root=True)
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        fd = os.open("/", flags)
        try:
            for component in [*self.root.absolute().parts[1:], *(rel.split("/") if rel else [])]:
                child = os.open(component, flags, dir_fd=fd)
                os.close(fd)
                fd = child
            return fd
        except BaseException:
            os.close(fd)
            raise

    @contextmanager
    def directory(self, rel=""):
        with filesystem_errors():
            fd = self.open_dir(rel)
            try:
                yield fd
            finally:
                os.close(fd)

    @contextmanager
    def parent(self, rel):
        relative(rel)
        parent, _, name = rel.rpartition("/")
        with self.directory(parent) as fd:
            yield fd, name

    def info(self, rel=""):
        if not rel:
            with self.directory() as fd:
                return os.fstat(fd)
        with self.parent(rel) as (fd, name):
            info = os.stat(name, dir_fd=fd, follow_symlinks=False)
            check_kind(info)
            return info

    def guard(self, rel, expected):
        info = self.info(rel)
        if not stat.S_ISDIR(info.st_mode) or directory_identity(info) != expected:
            raise WorkspaceError("TARGET_CHANGED", "target directory was replaced", 409)

    def open_file(self, rel):
        with self.parent(rel) as (parent, name):
            fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
            try:
                info = os.fstat(fd)
                check_kind(info)
                if not stat.S_ISREG(info.st_mode):
                    raise WorkspaceError("NOT_A_FILE", "entry is not a regular file")
                return os.fdopen(fd, "rb"), info
            except BaseException:
                os.close(fd)
                raise

    def item(self, rel, info, size):
        return {
            "entry_id": self.entry_id(rel),
            "parent_id": self.entry_id(rel.rpartition("/")[0]),
            "name": rel.rsplit("/", 1)[-1] if rel else self.root.name,
            "type": "directory" if stat.S_ISDIR(info.st_mode) else "file",
            "relative_path": rel,
            "size_bytes": size,
            "modified_at": datetime.fromtimestamp(info.st_mtime, timezone.utc).isoformat(),
            "version": version(info),
        }

    def scan(self, rel=""):
        """One traversal produces recursive byte sizes, and detects directory mutations."""
        deadline, output = time.monotonic() + self.seconds, []

        def visit(fd, path, depth):
            if depth > 128:
                raise WorkspaceError("PATH_DEPTH_LIMIT", "directory nesting exceeds 128")
            before = os.fstat(fd)
            total = 0
            for name in sorted(os.listdir(fd)):
                if time.monotonic() > deadline:
                    raise WorkspaceError(
                        "SCAN_TIMEOUT", "directory scan timed out", 503, retryable=True
                    )
                child_path = f"{path}/{name}" if path else name
                relative(child_path)
                info = os.stat(name, dir_fd=fd, follow_symlinks=False)
                check_kind(info)
                if stat.S_ISDIR(info.st_mode):
                    child = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
                    try:
                        size = visit(child, child_path, depth + 1)
                    finally:
                        os.close(child)
                else:
                    size = info.st_size
                total += size
                output.append(self.item(child_path, info, size))
            if version(before) != version(os.fstat(fd)):
                raise WorkspaceError(
                    "DIRECTORY_CHANGED", "directory changed during scan", 409, retryable=True
                )
            return total

        with self.directory(rel) as fd:
            info = os.fstat(fd)
            size = visit(fd, rel, 0)
        return self.item(rel, info, size), output

    def metadata(self, rel):
        info = self.info(rel)
        return (
            self.scan(rel)[0] if stat.S_ISDIR(info.st_mode) else self.item(rel, info, info.st_size)
        )

    def mkdir(self, rel):
        with self.parent(rel) as (fd, name):
            os.mkdir(name, mode=0o755, dir_fd=fd)
            os.fsync(fd)
        return self.metadata(rel)

    def verify_version(self, rel, expected):
        if version(self.info(rel)) != expected:
            raise WorkspaceError("VERSION_CONFLICT", "entry changed; refresh before retrying", 409)

    def rename(self, rel, name, expected):
        if not rel:
            raise WorkspaceError("ROOT_PROTECTED", "workspace root cannot be renamed", 403)
        filename(name)
        with self.parent(rel) as (fd, old):
            self.verify_version(rel, expected)
            if old == name:
                return self.metadata(rel)
            # renameat2 guarantees no overwrite even when Agent creates a target concurrently.
            libc = ctypes.CDLL(None, use_errno=True)
            rename = getattr(libc, "renameat2", None)
            result = rename(fd, os.fsencode(old), fd, os.fsencode(name), 1) if rename else -1
            error = ctypes.get_errno() if rename else errno.ENOSYS
            if result != 0:
                if error not in {errno.EINVAL, errno.ENOSYS, errno.EOPNOTSUPP}:
                    raise OSError(error, os.strerror(error))
                # NFS may lack RENAME_NOREPLACE. Exclusive mkdir/link never overwrite;
                # this fallback moves entries individually and reports partial failure.
                self.move_exclusive(fd, old, fd, name)
            os.fsync(fd)
        return self.metadata(rel.rpartition("/")[0] + "/" + name if "/" in rel else name)

    def move_exclusive(self, source_fd, source, target_fd, target):
        moved, created = 0, False
        deadline = time.monotonic() + self.seconds

        def move(sfd, old, dfd, new, depth=0):
            nonlocal moved, created
            if time.monotonic() > deadline or depth > 128:
                raise WorkspaceError("RENAME_TIMEOUT", "directory rename timed out", 503)
            before = os.stat(old, dir_fd=sfd, follow_symlinks=False)
            check_kind(before)
            if stat.S_ISDIR(before.st_mode):
                src = os.open(old, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=sfd)
                try:
                    if directory_identity(os.fstat(src)) != directory_identity(before):
                        raise WorkspaceError(
                            "SOURCE_CHANGED", "directory changed during rename", 409
                        )
                    os.mkdir(new, mode=stat.S_IMODE(before.st_mode), dir_fd=dfd)
                    created = True
                    dst = os.open(new, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=dfd)
                    try:
                        for name in os.listdir(src):
                            move(src, name, dst, name, depth + 1)
                        current = os.stat(old, dir_fd=sfd, follow_symlinks=False)
                        if directory_identity(current) != directory_identity(before):
                            raise WorkspaceError(
                                "SOURCE_CHANGED", "directory changed during rename", 409
                            )
                        os.fsync(dst)
                        os.rmdir(
                            old, dir_fd=sfd
                        )  # Concurrent additions cause ENOTEMPTY, never deletion.
                    finally:
                        os.close(dst)
                finally:
                    os.close(src)
            else:
                os.link(old, new, src_dir_fd=sfd, dst_dir_fd=dfd, follow_symlinks=False)
                created = True
                current = os.stat(old, dir_fd=sfd, follow_symlinks=False)
                linked = os.stat(new, dir_fd=dfd, follow_symlinks=False)
                if directory_identity(current) != directory_identity(before) or directory_identity(
                    linked
                ) != directory_identity(before):
                    raise WorkspaceError("SOURCE_CHANGED", "file changed during rename", 409)
                os.unlink(old, dir_fd=sfd)
            moved += 1
            os.fsync(sfd)
            os.fsync(dfd)

        try:
            move(source_fd, source, target_fd, target)
        except (OSError, WorkspaceError) as exc:
            if not created:
                raise
            raise WorkspaceError(
                "PARTIAL_RENAME",
                "rename interrupted; refresh both old and new locations",
                409,
                moved_entries=moved,
                new_name=target,
            ) from exc

    def delete(self, rel, expected):
        if not rel:
            raise WorkspaceError("ROOT_PROTECTED", "workspace root cannot be deleted", 403)
        deleted, deadline = 0, time.monotonic() + self.seconds

        def remove(fd, name, depth=0):
            nonlocal deleted
            if time.monotonic() > deadline or depth > 128:
                raise WorkspaceError(
                    "DELETE_TIMEOUT", "recursive deletion timed out", 503, retryable=True
                )
            info = os.stat(name, dir_fd=fd, follow_symlinks=False)
            check_kind(info)
            if stat.S_ISDIR(info.st_mode):
                child = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
                try:
                    for item in os.listdir(child):
                        remove(child, item, depth + 1)
                    current = os.stat(name, dir_fd=fd, follow_symlinks=False)
                    if directory_identity(current) != directory_identity(info):
                        raise WorkspaceError(
                            "TARGET_CHANGED", "directory changed during deletion", 409
                        )
                    os.rmdir(name, dir_fd=fd)
                finally:
                    os.close(child)
            else:
                os.unlink(name, dir_fd=fd)
            deleted += 1

        try:
            with self.parent(rel) as (fd, name):
                self.verify_version(rel, expected)
                remove(fd, name)
                os.fsync(fd)
        except WorkspaceError as exc:
            exc.body["deleted_entries"] = deleted
            raise
        return {"deleted": True, "deleted_entries": deleted}

    def commit(self, temporary, rel, parent_identity):
        parent = rel.rpartition("/")[0]
        with self.parent(rel) as (fd, name):
            self.guard(parent, parent_identity)
            if directory_identity(os.fstat(fd)) != parent_identity:
                raise WorkspaceError("TARGET_CHANGED", "target directory changed", 409)
            # Same-filesystem hard-link creation is atomic and never replaces a destination.
            os.link(temporary, name, dst_dir_fd=fd, follow_symlinks=False)
            os.unlink(temporary)
            os.fsync(fd)
            self.guard(parent, parent_identity)
        return self.metadata(rel)

    def checksum(self, rel):
        stream, info = self.open_file(rel)
        with stream:
            result = hashlib.file_digest(stream, "sha256").hexdigest()
            if version(info) != version(os.fstat(stream.fileno())):
                raise WorkspaceError("SOURCE_CHANGED", "file changed while reading", 409)
        return result


def content_type(name):
    return mimetypes.guess_type(name)[0] or "application/octet-stream"
