"""Workspace API contracts. Identities are always supplied in the route."""

from typing import Literal

from pydantic import Field, SecretStr, model_validator

from agent_backend.models import StrictModel


class WorkspaceSettings(StrictModel):
    api_key: SecretStr = Field(default_factory=lambda: SecretStr(""))
    cors_origins: list[str] = Field(default_factory=list)
    file_bytes: int = Field(default=50 * 1024**2, ge=1)
    batch_bytes: int = Field(default=1024**3, ge=1)
    batch_files: int = Field(default=5000, ge=1)
    batch_entries: int = Field(default=10000, ge=1)
    archive_bytes: int = Field(default=1024**3, ge=1)
    archive_files: int = Field(default=5000, ge=1)
    archive_entries: int = Field(default=10000, ge=1)
    spool_bytes: int = Field(default=4 * 1024**3, ge=1)
    workers: int = Field(default=4, ge=1, le=32)
    archive_workers: int = Field(default=2, ge=1, le=16)
    operation_seconds: int = Field(default=300, ge=1)
    task_ttl_seconds: int = Field(default=86400, ge=60)


class DirectoryCreate(StrictModel):
    parent_id: str = Field(min_length=1, max_length=8192)
    name: str = Field(min_length=1, max_length=255)


class RenameEntry(StrictModel):
    new_name: str = Field(min_length=1, max_length=255)
    version: str = Field(min_length=1, max_length=128)


class UploadEntry(StrictModel):
    client_item_id: str = Field(min_length=1, max_length=100)
    type: Literal["file", "directory"]
    relative_path: str = Field(min_length=1, max_length=4096)
    size_bytes: int = Field(default=0, ge=0)
    sha256: str = Field(default="", pattern=r"^(?:[0-9a-f]{64})?$")

    @model_validator(mode="after")
    def file_size_required(self):
        if self.type == "file" and "size_bytes" not in self.model_fields_set:
            raise ValueError("file entries require size_bytes, including zero-byte files")
        return self


class UploadCreate(StrictModel):
    client_batch_id: str = Field(min_length=1, max_length=100)
    target_directory_id: str = Field(min_length=1, max_length=8192)
    entries: list[UploadEntry] = Field(min_length=1, max_length=10000)


class ArchiveCreate(StrictModel):
    directory_id: str = Field(min_length=1, max_length=8192)


class WorkspaceError(Exception):
    def __init__(self, code: str, message: str, status: int = 400, *, retryable=False, **details):
        super().__init__(message)
        self.status = status
        self.body = {"code": code, "message": message, "retryable": retryable, **details}
