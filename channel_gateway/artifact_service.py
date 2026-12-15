"""Validate and forward attachment bytes without retaining files or receipts."""
from __future__ import annotations

import hashlib

from agent_backend.models import Attachment


class ArtifactService:
    def __init__(self, channels):
        self.channels = channels

    async def upload(self, row, attachment_id, data, filename, content_type, sha256):
        attachment = Attachment(attachment_id=attachment_id, filename=filename,
            content_type=content_type, size=len(data), sha256=hashlib.sha256(data).hexdigest())
        if attachment.sha256 != sha256:
            raise ValueError("attachment checksum mismatch")
        reference = await self.channels.publish_attachment(row, attachment, data)
        return Attachment.model_validate({**attachment.model_dump(mode="json"), **reference}).model_dump(mode="json")
