"""Per-request model configuration and encrypted, restart-safe credential storage."""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import re
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import urlsplit

from Crypto.Cipher import AES
from pydantic import ConfigDict, Field, SecretStr, field_validator, model_validator

from agent_backend.file_io import file_io
from agent_backend.models import StrictModel

Modality = Literal["text", "image", "audio", "video", "pdf"]
Modalities = Annotated[list[Modality], Field(min_length=1, json_schema_extra={"uniqueItems": True})]
ReasoningEffort = Literal["none", "minimal", "low", "medium", "high", "xhigh", "max"]


class RequestModel(StrictModel):
    model_config = ConfigDict(extra="forbid", serialize_by_alias=True)
    provider: Literal["openai-compatible", "openai", "anthropic", "google"]
    base_url: str = Field(alias="baseURL", min_length=1, max_length=2048)
    api_key: SecretStr = Field(alias="apiKey", repr=False)
    model: str = Field(min_length=1, max_length=500)
    context_window: int = Field(default=32768, alias="contextWindow", strict=True, ge=1)
    max_output_tokens: int = Field(default=8192, alias="maxOutputTokens", strict=True, ge=1)
    # Omit unset overrides on the wire to keep existing request fingerprints stable.
    name: str | None = Field(default=None, min_length=1, max_length=500, exclude_if=lambda v: v is None)
    reasoning_effort: ReasoningEffort | None = Field(
        default=None, alias="reasoningEffort", exclude_if=lambda v: v is None
    )
    input_modalities: Modalities | None = Field(
        default=None, alias="inputModalities", exclude_if=lambda v: v is None
    )
    output_modalities: Modalities | None = Field(
        default=None, alias="outputModalities", exclude_if=lambda v: v is None
    )

    @field_validator("base_url")
    @classmethod
    def endpoint(cls, value: str) -> str:
        try:
            url = urlsplit(value)
            valid = (url.scheme in {"http", "https"} and url.hostname and url.port != 0
                     and not url.username and not url.password and not url.query and not url.fragment)
        except ValueError:
            valid = False
        if not valid or any(char.isspace() or ord(char) < 32 for char in value):
            raise ValueError("baseURL must be an HTTP(S) base URL without credentials, query or fragment")
        return value.rstrip("/")

    @field_validator("api_key")
    @classmethod
    def credential(cls, value: SecretStr) -> SecretStr:
        raw = value.get_secret_value()
        if not raw.strip() or len(raw) > 16384 or any(ord(char) < 32 or ord(char) > 126 for char in raw):
            raise ValueError("apiKey must be a nonempty HTTP header credential")
        return value

    @field_validator("model", "name")
    @classmethod
    def model_name(cls, value: str | None) -> str | None:
        if value is not None and (not value.strip() or any(ord(char) < 32 for char in value)):
            raise ValueError("model ID and display name must be nonempty single-line strings")
        return value

    @field_validator("input_modalities", "output_modalities")
    @classmethod
    def unique_modalities(cls, value: Modalities | None) -> Modalities | None:
        if value is not None and len(set(value)) != len(value):
            raise ValueError("modalities must not contain duplicates")
        return value

    @model_validator(mode="after")
    def limits(self) -> RequestModel:
        if self.max_output_tokens > self.context_window:
            raise ValueError("maxOutputTokens must not exceed contextWindow")
        return self

    def wire(self) -> dict:
        return {**self.model_dump(mode="json"), "apiKey": self.api_key.get_secret_value()}


class RequestModelStore:
    """Only opaque references go in business records and native message metadata."""

    def __init__(self, state_root: Path):
        self.directory = state_root / "request-models"
        self._writer = asyncio.Lock()

    async def save_async(self, request_id: str, config: RequestModel) -> str:
        # Initial key creation and the per-request existence check require a single writer.
        async with self._writer:
            return await file_io(self.save, request_id, config)

    def save(self, request_id: str, config: RequestModel) -> str:
        reference = hashlib.sha256(request_id.encode()).hexdigest()
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        target = self.directory / (reference + ".json")
        if target.exists():
            if self.load(reference).wire() != config.wire():
                raise ValueError("request model configuration cannot change")
            return reference
        key_path = self.directory / ".key"
        try:
            with open(key_path, "xb", opener=self._private) as stream:
                stream.write(os.urandom(32))
                stream.flush()
                os.fsync(stream.fileno())
        except FileExistsError:
            pass
        cipher = AES.new(key_path.read_bytes(), AES.MODE_GCM, nonce=os.urandom(12))
        cipher.update(reference.encode())
        ciphertext, tag = cipher.encrypt_and_digest(json.dumps(config.wire()).encode())
        envelope = {"version": 1, **{name: base64.b64encode(value).decode() for name, value in {
            "nonce": cipher.nonce, "tag": tag, "ciphertext": ciphertext}.items()}}
        temporary = target.with_suffix("." + os.urandom(8).hex() + ".tmp")
        try:
            with open(temporary, "x", encoding="utf-8", opener=self._private) as stream:
                json.dump(envelope, stream)
                stream.flush()
                os.fsync(stream.fileno())
            temporary.replace(target)
        finally:
            temporary.unlink(missing_ok=True)
        return reference

    @staticmethod
    def _private(path, flags):
        return os.open(path, flags, 0o600)

    def load(self, reference: str) -> RequestModel:
        if not re.fullmatch(r"[0-9a-f]{64}", reference):
            raise ValueError("invalid request model reference")
        try:
            envelope = json.loads((self.directory / (reference + ".json")).read_text(encoding="utf-8"))
            if envelope["version"] != 1:
                raise ValueError("unsupported envelope")
            cipher = AES.new((self.directory / ".key").read_bytes(), AES.MODE_GCM,
                             nonce=base64.b64decode(envelope["nonce"], validate=True))
            cipher.update(reference.encode())
            value = cipher.decrypt_and_verify(base64.b64decode(envelope["ciphertext"], validate=True),
                                              base64.b64decode(envelope["tag"], validate=True))
            return RequestModel.model_validate_json(value)
        except Exception:
            raise ValueError("request model configuration is missing or unreadable") from None
