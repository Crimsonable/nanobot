"""CU is the sole writer of workspace ownership, including pre-chat users."""

import os

from agent_backend.file_io import file_io
from agent_backend.workspaces import workspace_path


def prepare_directory(path):
    """Filesystem only. No journal connection or open transaction crosses this boundary."""
    # Check every existing ancestor, including dangling symlinks.
    for part in [path, *path.parents]:
        if part.is_symlink() or (hasattr(part, "is_junction") and part.is_junction()):
            raise PermissionError("workspace cannot contain symbolic links")
    if os.name == "posix":
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        fd = os.open("/", flags)
        try:
            for component in path.absolute().parts[1:]:
                try:
                    child = os.open(component, flags, dir_fd=fd)
                except FileNotFoundError:
                    try:
                        os.mkdir(component, mode=0o755, dir_fd=fd)
                    except FileExistsError:
                        pass
                    os.fsync(fd)
                    child = os.open(component, flags, dir_fd=fd)
                os.close(fd)
                fd = child
        finally:
            os.close(fd)
    else:
        path.mkdir(parents=True, exist_ok=True)
    if path.resolve() != path.absolute():
        raise PermissionError("workspace cannot contain symbolic links")


async def ensure_workspace(config, db, identity):
    path = workspace_path(config.bucket_for(identity.frontend_id).workspace_root, identity)
    identity_id = identity.identity_id

    def claimed():
        owner = db.get("workspace_owner", str(path))
        if owner and owner["identity_id"] != identity_id:
            raise ValueError("workspace path collides with another user")
        return bool(owner)

    existing = claimed()
    await file_io(prepare_directory, path)
    if not existing:
        # Two different user IDs can sanitize to the same path during the await.
        with db.transaction():
            if not claimed():
                db.put("workspace_owner", str(path), {"identity_id": identity_id})
    return {
        "workspace_id": identity_id,
        "path": os.path.abspath(path),
        "frontend_id": identity.frontend_id,
        "user_id": identity.user_id,
    }
