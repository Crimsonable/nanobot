"""The same Gateway -> CU -> Adapter workflow against every harness."""

from unittest.mock import AsyncMock

import httpx
import pytest
from support import LocalControl

from agent_backend.config import BucketSettings, ControlConfig, GatewaySettings
from channel_gateway.server import create_app
from channel_gateway.channel_service import ChannelService

pytestmark = [pytest.mark.business, pytest.mark.conformance]


@pytest.mark.parametrize("outcome", ["completed", "failed", "cancelled"])
async def test_gateway_control_adapter_result_routing_and_capacity(
    driver_harness, tmp_path, outcome
):
    h = driver_harness
    config = ControlConfig(state_root=tmp_path / "cu", frontends={"web": {"provider": "web"}})
    control = LocalControl(config)
    cu = control.service
    cu.config.bucket_templates["web"] = BucketSettings(workspace_root=h.config.workspace_root)
    cu.pool.client = AsyncMock(return_value=h)
    channels = ChannelService(config)
    channels.deliver = AsyncMock()
    app = create_app(config, GatewaySettings(state_root=tmp_path / "gateway"), channels, control)
    gw = app.state.service
    gw.backend.client = AsyncMock(return_value=h)
    try:
        async with httpx.AsyncClient(
            base_url="http://gateway", transport=httpx.ASGITransport(app=app)
        ) as http:
            body = {
                "request_id": "r",
                "user_id": "alice",
                "chat_id": "chat",
                "content": "hello",
                "metadata": {"frontend_id": "forged", "provider": "forged"},
            }
            response = await http.post("/inbound/web", json=body)
            assert response.status_code == 200, response.text
            assert (await http.post("/inbound/web", json=body)).status_code == 200
            assert len(h.service.db.records("request")) == 1
            assert cu.pool.busy("b")
            await h.service.poll("r")
            if outcome == "cancelled":
                await cu.cancel("r")
            else:
                h.answer(error="provider unavailable" if outcome == "failed" else None)
                await h.service.poll("r")
            await cu.observe(cu.db.get("request", "r"))
            response = await http.get("/requests/web/r")
            assert response.status_code == 200, response.text
            result = response.json()
            assert result["status"] == outcome
            assert result["metadata"]["frontend_id"] == "web"
            assert result["metadata"]["provider"] == "web"
            if outcome == "completed":
                assert result["content"] == "契约测试完成"
                assert result["usage"]["output_tokens"] == 4
            assert not cu.pool.busy("b")
            assert not gw.db.records("request")
            assert "checkpoint" not in cu.db.get("request", "r")
            assert (await http.get("/requests/other/r")).status_code in {403, 404}
    finally:
        await gw.close()
