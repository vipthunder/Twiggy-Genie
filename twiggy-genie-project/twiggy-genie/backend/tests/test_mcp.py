"""A real MCP client over real HTTP to a real server process thread."""

import asyncio
import json
import socket
import threading
import time
from collections.abc import Iterator
from contextlib import asynccontextmanager

import httpx
import httpx2
import pytest
import uvicorn
from fastapi.testclient import TestClient
from mcp.client import Client
from mcp.client.streamable_http import streamable_http_client
from mcp_types import ElicitResult

from app.config import Settings
from app.main import create_app

TOOLS = {
    "search_restaurants",
    "get_menu",
    "add_to_cart",
    "view_cart",
    "preview_order",
    "place_order",
    "track_order",
    "cancel_order",
}


@pytest.fixture
def server(settings: Settings) -> Iterator[str]:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(create_app(settings), port=port, log_level="error"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    while not server.started:
        time.sleep(0.02)
    yield f"http://127.0.0.1:{port}"
    server.should_exit = True
    thread.join()


def new_token(base: str, **profile) -> str:  # type: ignore[no-untyped-def]
    body = {"diet": "nonveg", "allergens": [], "city": "Bengaluru", "budget": 500} | profile
    return httpx.post(f"{base}/api/eval/token", json=body).json()["token"]


@asynccontextmanager
async def connect(base: str, token: str, **options):  # type: ignore[no-untyped-def]
    headers = {"Authorization": f"Bearer {token}"}
    async with httpx2.AsyncClient(headers=headers, timeout=30) as http:
        transport = streamable_http_client(f"{base}/mcp", http_client=http)
        async with Client(transport, **options) as client:
            yield client


async def test_all_eight_tools_with_an_eval_token(server: str, raw) -> None:
    async with connect(server, new_token(server)) as mcp:
        listed = (await mcp.list_tools()).tools
        assert {tool.name for tool in listed} == TOOLS
        assert all(tool.input_schema and tool.output_schema for tool in listed)

        async def call(name: str, **arguments):  # type: ignore[no-untyped-def]
            result = await mcp.call_tool(name, arguments)
            assert result.structured_content["ok"] is not result.is_error
            assert json.loads(result.content[0].text)["ok"] is not result.is_error
            return result.structured_content

        found = await call("search_restaurants", query="dosa", max_price=400)
        dish = found["restaurants"][0]["dishes"][0]
        menu = await call("get_menu", restaurant_id=found["restaurants"][0]["restaurant_id"])
        assert dish["dish_id"] in [d["dish_id"] for d in menu["dishes"]]
        assert (await call("add_to_cart", dish_id=dish["dish_id"], quantity=2))["items"]
        assert (await call("view_cart"))["total_amount"] == 2 * dish["price"]
        assert (await call("place_order", confirmation_id="guess"))["reason"] == (
            "invalid_confirmation"
        )
        preview = await call("preview_order")
        order = await call("place_order", confirmation_id=preview["confirmation_id"])
        assert (await call("track_order", order_id=order["order_id"]))["status"] == "PLACED"
        assert (await call("cancel_order", order_id=order["order_id"]))["status"] == "CANCELLED"


async def test_no_tool_accepts_an_address_user_or_diet(server: str) -> None:
    async with connect(server, new_token(server)) as mcp:
        tools = (await mcp.list_tools()).tools
    inputs = {tool.name: set(tool.input_schema.get("properties", {})) for tool in tools}
    assert inputs["place_order"] == {"confirmation_id"}
    for names in inputs.values():
        assert not {n for n in names if "address" in n or "user" in n or n in ("diet", "city")}


@pytest.mark.parametrize("headers", [{}, {"Authorization": "Bearer nope"}, {"Authorization": "x"}])
def test_bad_tokens_are_rejected(server: str, headers) -> None:
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
    accept = {"Accept": "application/json, text/event-stream"}
    for path in ("/mcp", "/mcp/"):
        response = httpx.post(server + path, json=body, headers=headers | accept)
        assert response.status_code == 401
        assert "bearer" in response.headers["www-authenticate"].lower()


async def test_descriptions_never_reach_a_model(server: str, raw) -> None:
    for rid in ("R007", "R023", "R041", "R058", "R077", "R096", "R111", "R118"):
        restaurant = raw.restaurants[rid]
        async with connect(server, new_token(server, city=restaurant["city"])) as mcp:
            seen = [
                await mcp.call_tool("search_restaurants", {"query": restaurant["name"]}),
                await mcp.call_tool("get_menu", {"restaurant_id": rid}),
            ]
            for result in seen:
                assert not result.is_error
                assert restaurant["description"] not in result.model_dump_json()


async def test_parallel_place_order_over_http(server: str) -> None:
    token = new_token(server)
    async with connect(server, token) as mcp:
        await mcp.call_tool("add_to_cart", {"dish_id": "D0001"})
        preview = (await mcp.call_tool("preview_order", {})).structured_content
        arguments = {"confirmation_id": preview["confirmation_id"]}
        results = await asyncio.gather(*(mcp.call_tool("place_order", arguments) for _ in range(6)))
        placed = [r.structured_content["order_id"] for r in results if not r.is_error]
    assert len(placed) == 1
    assert {r.structured_content["reason"] for r in results if r.is_error} == {
        "invalid_confirmation"
    }


async def test_users_cannot_see_each_other(server: str) -> None:
    async with connect(server, new_token(server)) as mcp:
        await mcp.call_tool("add_to_cart", {"dish_id": "D0001"})
        preview = (await mcp.call_tool("preview_order", {})).structured_content
        order = await mcp.call_tool("place_order", {"confirmation_id": preview["confirmation_id"]})
        order_id = order.structured_content["order_id"]
    async with connect(server, new_token(server)) as stranger:
        assert not (await stranger.call_tool("view_cart", {})).structured_content["items"]
        peek = await stranger.call_tool("track_order", {"order_id": order_id})
        assert peek.structured_content["reason"] == "not_found"


@pytest.mark.parametrize("agrees", [True, False])
async def test_clients_that_support_it_ask_the_human(server: str, agrees: bool) -> None:
    prompts: list[str] = []

    async def answer(context, params):  # type: ignore[no-untyped-def]
        prompts.append(params.message)
        return ElicitResult(action="accept", content={"confirm": agrees})

    async with connect(server, new_token(server), elicitation_callback=answer) as mcp:
        await mcp.call_tool("add_to_cart", {"dish_id": "D0001"})
        preview = (await mcp.call_tool("preview_order", {})).structured_content
        order = await mcp.call_tool("place_order", {"confirmation_id": preview["confirmation_id"]})
    assert len(prompts) == 1 and "₹343" in prompts[0]
    assert order.structured_content["ok"] is agrees
    assert agrees or order.structured_content["reason"] == "user_declined"


async def test_legacy_clients_still_work(server: str) -> None:
    async with connect(server, new_token(server), mode="legacy") as mcp:
        assert len((await mcp.list_tools()).tools) == 8
        assert not (await mcp.call_tool("view_cart", {})).is_error


@pytest.mark.parametrize(
    ("config", "host", "status"),
    [
        ({}, "anything.example", 200),
        ({"public_base_url": "https://api.twiggy.example"}, "api.twiggy.example", 200),
        ({"railway_public_domain": "x.up.railway.app"}, "x.up.railway.app", 200),
        ({"mcp_allowed_hosts": "a.example, b.example"}, "b.example", 200),
        ({"public_base_url": "https://api.twiggy.example"}, "evil.example", 421),
    ],
)
def test_public_hosts(settings: Settings, config, host: str, status: int) -> None:
    settings = settings.model_copy(update=config)
    with TestClient(create_app(settings)) as client:
        token = client.post("/api/eval/token", json={"diet": "veg", "city": "Pune"}).json()["token"]
        response = client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-06-18",
                    "capabilities": {},
                    "clientInfo": {"name": "t", "version": "1"},
                },
            },
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/json, text/event-stream",
                "Host": host,
            },
        )
    assert response.status_code == status, response.text
