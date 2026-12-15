"""Workspace permissions and project directory validation shared by the services."""
import os
from pathlib import Path, PureWindowsPath

import yaml

from agent_backend.workspace_models import WorkspaceError
from agent_backend.workspace_storage import WorkspaceStorage, filesystem_errors, relative


def workspace_access(runtime, identity, write=False):
    access = "read_write"
    if runtime.permissions_file:
        text = str(runtime.permissions_file).replace("{frontend_id}", identity.frontend_id)
        if text.startswith("/mnt/common/"):
            text = str(runtime.common_root) + text[len("/mnt/common"):]
        try:
            raw = yaml.safe_load(Path(text).read_text(encoding="utf-8")) or {}
            users = raw.get("users", [])
            keys = [(u.get("frontend_id"), u["user_id"]) for u in users]
            if len(set(keys)) != len(keys):
                raise ValueError("duplicate users")
            matching = [u for u in users if u["user_id"] == identity.user_id
                        and u.get("frontend_id") in (None, identity.frontend_id)]
            for patch in [raw.get("defaults", {}), *matching]:
                access = patch.get("filesystem", {}).get("workspace", access)
        except (OSError, ValueError, TypeError, KeyError, AttributeError, yaml.YAMLError):
            raise WorkspaceError("POLICY_UNAVAILABLE", "workspace permission configuration is invalid", 503) from None
    if access not in ("none", "read_only", "read_write"):
        raise WorkspaceError("POLICY_UNAVAILABLE", "invalid workspace access policy", 503)
    if access == "none" or (write and access != "read_write"):
        raise WorkspaceError("WORKSPACE_FORBIDDEN", "workspace operation is not permitted", 403)
    return access


def relative_project_path(root: Path, value: str) -> str:
    """Normalize both wire forms without resolving a user-controlled symlink."""
    if "\\" in value or value.startswith("//") or any(ord(c) < 32 for c in value):
        raise WorkspaceError("INVALID_PATH", "invalid project path")
    path = Path(value)
    if ".." in path.parts:
        raise WorkspaceError("PATH_FORBIDDEN", "parent traversal is not permitted", 403)
    if path.is_absolute():
        if not path.is_relative_to(root):
            raise WorkspaceError("PATH_FORBIDDEN", "project is outside the user workspace", 403)
        path = path.relative_to(root)
    elif path.anchor or PureWindowsPath(value).drive:
        raise WorkspaceError("INVALID_PATH", "expected a server path")
    return relative(path.as_posix()) if path.parts else ""


def check_project_directory(runtime, identity, root: Path, rel: str):
    workspace_access(runtime, identity)
    if os.name == "posix":
        # Open every component from / with O_DIRECTORY | O_NOFOLLOW.
        with WorkspaceStorage(root, identity.identity_id).directory(rel):
            return
    path = root / relative(rel, root=True)
    with filesystem_errors():
        if path.resolve(strict=True) != path.absolute() or not path.is_dir():
            raise PermissionError("project must be an accessible directory without links")
