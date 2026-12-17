"""/v1/responses must not cap a whole upstream response at a fixed total time.

A 300s total cap cut off every long Japanese PDF translation (still streaming) and the
client's retry hit the same wall (KR 12/15-12/17). Only connect/idle limits belong here.
"""
import asyncio

import aiohttp
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from cores.chatgpt_proxy import proxy_server
from tests.test_chatgpt_proxy_codex_passthrough import SSE, _Tokens


def test_responses_route_uses_idle_timeout_not_total_cap(monkeypatch):
    monkeypatch.setattr(proxy_server, "_token_manager", None)
    used = []
    real = aiohttp.ClientTimeout

    def spy(**kwargs):
        used.append(kwargs)
        return real(**kwargs)

    monkeypatch.setattr(proxy_server.aiohttp, "ClientTimeout", spy)

    async def upstream(request):
        return web.Response(body=SSE, content_type="text/event-stream")

    async def go():
        up_app = web.Application()
        up_app.router.add_post("/backend-api/codex/responses", upstream)
        async with TestServer(up_app) as up:
            monkeypatch.setattr(proxy_server, "CHATGPT_RESPONSES_URL", str(up.make_url("/backend-api/codex/responses")))
            async with TestClient(TestServer(proxy_server.create_app(_Tokens()))) as client:
                r = await client.post("/v1/responses", json={"model": "gpt-6-luna", "input": "hi"})
                return r.status

    assert asyncio.run(go()) == 200
    assert used and used[0].get("total") is None and used[0].get("sock_read")
