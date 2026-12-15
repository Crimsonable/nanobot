"""Local publication helper invoked by the trusted plugin; no daemon or remote file access."""
import fcntl
import hashlib
import json
import math
import mimetypes
import os
import re
import shutil
import stat
import sys
import time
from contextlib import contextmanager
from pathlib import Path

# Current private snapshot IDs and legacy SHA-256 directory names.
SNAPSHOT_ID = re.compile(r"(?:[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}|[0-9a-f]{64})")


def stale(directory, now):
    # The quota lock excludes in-progress copies. The manifest is committed
    # last, before releasing that lock, and the upload owns it until expiry.
    if not (directory / "manifest.json").exists():
        return True
    expires = directory / "expires"
    if expires.is_symlink():
        return False
    try:
        deadline = float(expires.read_text())
        if math.isfinite(deadline):
            return deadline <= now
    except (FileNotFoundError, ValueError):
        pass
    # A damaged marker must neither poison subsequent uploads nor trigger
    # immediate deletion of a newly created directory.
    return directory.stat().st_mtime + 600 <= now


def clean_locked(root):
    now = time.time()
    removed = 0
    for directory in root.iterdir():
        if not SNAPSHOT_ID.fullmatch(directory.name) or directory.is_symlink() or not directory.is_dir():
            continue
        try:
            if stale(directory, now):
                shutil.rmtree(directory)
                removed += 1
        except FileNotFoundError:
            # A finished upload can remove its own directory concurrently.
            continue
    return removed


def quota_lock(root):
    return os.fdopen(os.open(root / ".quota.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600), "r+")


def sweep(runtime):
    """One pass over live and scaled-down buckets. Never enter a symlink."""
    counts = {"buckets": 0, "busy": 0, "removed": 0, "errors": 0}
    if runtime.is_symlink() or not runtime.is_dir():
        raise ValueError("invalid runtime root")
    for frontend in runtime.iterdir():
        if frontend.is_symlink() or not frontend.is_dir():
            continue
        for bucket in frontend.iterdir():
            root = bucket / "publications"
            if bucket.is_symlink() or not bucket.is_dir() or root.is_symlink() or not root.is_dir():
                continue
            counts["buckets"] += 1
            try:
                with quota_lock(root) as lock:
                    try:
                        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except BlockingIOError:
                        counts["busy"] += 1
                        continue
                    counts["removed"] += clean_locked(root)
            except OSError as exc:
                counts["errors"] += 1
                print(f"snapshot sweep failed for {bucket.name}: errno={exc.errno}", file=sys.stderr)
    return counts


def open_workspace_file(workspace, source):
    """Resolve every component via directory FDs; ancestor symlink swaps cannot escape."""
    parts = source.relative_to(workspace).parts
    parent = os.open(workspace, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for component in parts[:-1]:
            child = os.open(component, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
            os.close(parent)
            parent = child
        return os.open(parts[-1], os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=parent)
    finally:
        os.close(parent)


@contextmanager
def snapshot_lock(scope):
    if scope["behavior"] == "individual":
        # Native shell does not participate in a lock. The copy below checks the
        # open file's metadata for concurrent modification before publishing it.
        yield
        return
    with Path(scope["lock_path"]).open("a") as session_lock:
        fcntl.flock(session_lock, fcntl.LOCK_EX)
        yield


def snapshot(body):
    scope = body["scope"]
    root = Path(body["root"])
    root.mkdir(parents=True, exist_ok=True)
    directory = root / body["key"]
    workspace = Path(scope["workspace"])
    cwd = Path(scope.get("directory", workspace))
    with snapshot_lock(scope):
        with quota_lock(root) as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            if time.time() >= scope["deadline_at"]:
                raise ValueError("request deadline expired")
            clean_locked(root)
            manifest = directory / "manifest.json"
            if manifest.exists():
                return json.loads(manifest.read_text())
            directory.mkdir(exist_ok=True)
            (directory / "expires").write_text(str(scope["deadline_at"]))
            used = 0
            for saved in root.glob("*/*.data"):
                try:
                    used += saved.stat().st_size
                except FileNotFoundError:
                    pass  # A completed upload can delete its snapshot concurrently.
            output = []
            for index, item in enumerate(body["files"]):
                source = Path(os.path.abspath(cwd / item["path"]))
                if not source.is_relative_to(workspace):
                    raise PermissionError("path outside user workspace")
                if any(p.is_symlink() for p in [source, *source.parents]):
                    raise PermissionError("symbolic links are not accepted")
                filename = item.get("filename") or source.name
                if not filename or filename in {".", ".."} or any(c in filename for c in "/\\\x00\r\n"):
                    raise ValueError("invalid filename")
                fd = open_workspace_file(workspace, source)
                with os.fdopen(fd, "rb") as stream:
                    info = os.fstat(stream.fileno())
                    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                        raise PermissionError("only regular singly-linked files can be published")
                    if info.st_size > scope["file_bytes"] or used + info.st_size > scope["spool_bytes"]:
                        raise ValueError("publication size limit exceeded")
                    target = directory / f"{index}.data"
                    count, checksum = 0, hashlib.sha256()
                    with target.open("wb") as destination:
                        while chunk := stream.read(256 * 1024):
                            count += len(chunk)
                            if count > scope["file_bytes"] or used + count > scope["spool_bytes"]:
                                raise ValueError("publication size limit exceeded")
                            destination.write(chunk)
                            checksum.update(chunk)
                        destination.flush()
                        os.fsync(destination.fileno())
                    final = os.fstat(stream.fileno())
                    if (info.st_size, info.st_mtime_ns, info.st_ctime_ns) != (final.st_size, final.st_mtime_ns, final.st_ctime_ns):
                        raise ValueError("source changed during publication")
                    used += count
                output.append({"path": str(target), "filename": filename, "size": count,
                    "sha256": checksum.hexdigest(), "content_type": mimetypes.guess_type(filename)[0]
                    or "application/octet-stream", "attachment_id": "att_" + hashlib.sha256(
                        f"{body['key']}:{index}".encode()).hexdigest()})
            temporary = manifest.with_suffix(".tmp")
            with temporary.open("w") as stream:
                json.dump(output, stream)
                stream.flush()
                os.fsync(stream.fileno())
            temporary.replace(manifest)
            return output


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--sweep":
        result = sweep(Path(sys.argv[2]))
        print(json.dumps(result))
        sys.exit(1 if result["errors"] else 0)
    if len(sys.argv) != 1:
        sys.exit("usage: snapshot.py [--sweep RUNTIME_ROOT]")
    print(json.dumps(snapshot(json.load(sys.stdin))))
