"""Route channels at the Gateway boundary, independently of frontend runtime."""
from __future__ import annotations

from fastapi import HTTPException

from agent_backend.config import ControlConfig
from agent_backend.ingress import GatewayContext
from channel_gateway.channel_parser import ChannelOutput


class ChannelService:
    def __init__(self, config: ControlConfig):
        self.config = config
        self.parsers = {}

    def parser(self, frontend_id, channel):
        key = (frontend_id, channel)
        if key not in self.parsers:
            frontend = self.config.frontends.get(frontend_id)
            if frontend is None:
                raise HTTPException(404, "frontend is not registered")
            binding = frontend.channel_bindings().get(channel)
            if binding is None:
                raise HTTPException(404, "channel is not configured for this frontend")
            from channel_gateway.qxt_im_tool import QxtIMParser
            from channel_gateway.web_im_tool import WebIMParser
            parser_type = {"web": WebIMParser, "qxt": QxtIMParser}[channel]
            parser = parser_type(frontend_id=frontend_id, frontend_config=binding)
            parser.start()
            self.parsers[key] = parser
        return self.parsers[key]

    async def start(self, dispatch=None):
        from channel_gateway.http_state import init_dispatch_session
        init_dispatch_session()
        for frontend_id, frontend in self.config.frontends.items():
            for channel in frontend.channel_bindings():
                self.parser(frontend_id, channel)

    @staticmethod
    def context(remote):
        if remote.get("gateway_context"):
            return GatewayContext.model_validate(remote["gateway_context"])
        # Read historical CU records without changing their stored submissions.
        metadata = remote["submit"].get("metadata", {})
        return GatewayContext(channel=metadata.get("provider", "web"), mode="callback",
                              reply_target=metadata.get("reply_target", {}))

    async def parse_inbound(self, frontend_id, channel, payload):
        return await self.parser(frontend_id, channel).parse_inbound(payload)

    async def output(self, row, result=None, *, channel=None, mode=None, stream=None):
        context = self.context(row)
        channel = channel or context.channel
        mode = mode or context.mode
        parser = self.parser(row["frontend_id"], channel)
        if mode == "sse" and not parser.supports_sse:
            raise HTTPException(400, "channel does not support SSE")
        return await parser.parse_outbound(ChannelOutput(row, mode, result, stream))

    async def deliver(self, row, result):
        return await self.output(row, result, mode="callback")

    async def publish_attachment(self, row, attachment, data):
        context = self.context(row)
        frontend = self.config.frontends[row["frontend_id"]]
        return await self.parser(row["frontend_id"], context.channel).publish_attachment(
            row=row, attachment=attachment, data=data, storage=frontend.attachment_storage)

    async def stop(self):
        from channel_gateway.http_state import close_dispatch_session
        for parser in self.parsers.values():
            parser.stop()
        await close_dispatch_session()
