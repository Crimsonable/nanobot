"""CU is the sole writer of workspace ownership, including pre-chat users."""

import os

from agent_backend.workspaces import workspace_path


def register_workspace(config, db, identity, *, create=False):
    path = workspace_path(config.bucket_for(identity.frontend_id).workspace_root, identity)
    # Check every existing ancestor, including dangling symlinks.
    for part in [path, *path.parents]:
        if part.is_symlink() or (hasattr(part, "is_junction") and part.is_junction()):
            raise PermissionError("workspace cannot contain symbolic links")
    with db.transaction():
        owner = db.get("workspace_owner", str(path))
        if owner and owner["identity_id"] != identity.identity_id:
            raise ValueError("workspace path collides with another user")
        if not owner:
            db.put("workspace_owner", str(path), {"identity_id": identity.identity_id})
        if create:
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
                            child = os.open(component, flags, dir_fd=fd)
                            os.fsync(fd)
                        os.close(fd)
                        fd = child
                finally:
                    os.close(fd)
            else:
                path.mkdir(parents=True, exist_ok=True)
            if path.resolve() != path.absolute():
                raise PermissionError("workspace cannot contain symbolic links")
    return {
        "workspace_id": identity.identity_id,
        "path": os.path.abspath(path),
        "frontend_id": identity.frontend_id,
        "user_id": identity.user_id,
    }
