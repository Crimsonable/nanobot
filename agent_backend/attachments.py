"""Request attachment bodies streamed between the Adapter and Gateway."""
from collections.abc import AsyncIterable, AsyncIterator

from agent_backend.protocol import ProtocolError


class AttachmentTooLarge(ProtocolError):
    def __init__(self, received: int):
        super().__init__("ATTACHMENT_TOO_LARGE", "attachment exceeds limit", 413)
        self.received = received


async def attachment_chunks(stream: AsyncIterable[bytes], limit: int) -> AsyncIterator[bytes]:
    received = 0
    async for chunk in stream:
        received += len(chunk)
        if received > limit:
            raise AttachmentTooLarge(received)
        yield chunk
