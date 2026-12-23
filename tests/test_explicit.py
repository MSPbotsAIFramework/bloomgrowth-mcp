# Copyright 2026 MSPbots.ai
# SPDX-License-Identifier: Apache-2.0
"""Generated tools ship switched off: listed and run only for requests that carry the explicit header.

Everything is offline: httpx.AsyncClient.send is replaced, nothing reaches the vendor.
"""
import asyncio
import json

import httpx
import pytest
from starlette.testclient import TestClient

from bloomgrowth_mcp import __main__ as entry
from bloomgrowth_mcp.__main__ import _build_http_app
from bloomgrowth_mcp.config import Settings
from bloomgrowth_mcp.server import create_mcp_server
from bloomgrowth_mcp.tools import explicit
from bloomgrowth_mcp.tools.generated import NEVER_SERVED
from bloomgrowth_mcp.tools.generated_ops import OPS
from test_generated import _args

OPEN = {explicit.HEADER: "1"}
CREDS = {"X-BloomGrowth-Token": "t"}
BODY = {"jsonrpc": "2.0", "id": "1", "visa": "v", "result": {"result": []}, "data": [], "meta": {}, "items": []}


def _result(response):
    if response.headers["content-type"].startswith("text/event-stream"):  # the transport answers as one SSE message
        data = [line[6:] for line in response.text.splitlines() if line.startswith("data: ")]
        return json.loads(data[-1])["result"]
    return response.json()["result"]


@pytest.fixture
def rpc(monkeypatch):
    sent = []

    async def send(client, request, **kw):
        sent.append(request)
        return httpx.Response(200, json=BODY, request=request)

    monkeypatch.setattr(httpx.AsyncClient, "send", send)
    app = _build_http_app(create_mcp_server(Settings(), check_grant=explicit.opened), Settings())
    with TestClient(app) as client:

        def call(method, params=None, headers=None):
            r = client.post(
                "/mcp",
                json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}},
                headers={"Accept": "application/json, text/event-stream", **CREDS, **(headers or {})},
            )
            assert r.status_code == 200, r.text
            return _result(r)

        call.sent = sent
        yield call


def tools(result):
    return {t["name"]: t for t in result["tools"]}


def _served(cls=None):
    return [op["name"] for op in OPS if (cls is None or op["cls"] == cls) and op["name"] not in NEVER_SERVED]


def test_listed_only_with_the_header(rpc):
    plain = tools(rpc("tools/list"))
    opened = tools(rpc("tools/list", headers=OPEN))
    original = {t.name for t in asyncio.run(create_mcp_server(Settings()).list_tools())}
    assert set(plain) == original  # without the header: exactly the tools there were before
    new = set(opened) - set(plain)
    assert new == set(_served()) and new
    assert all(opened[n]["_meta"][explicit.MARK] is True for n in new)
    assert {n: opened[n] for n in plain} == plain
    assert set(tools(rpc("tools/list"))) == set(plain)


def test_a_new_tool_is_refused_without_the_header(rpc):
    op = next(o for o in OPS if o["cls"] == "read")
    refused = rpc("tools/call", {"name": op["name"], "arguments": _args(op)})
    assert refused["isError"] and "Unknown tool" in refused["content"][0]["text"]
    assert not rpc.sent  # nothing went to the vendor


def test_a_new_tool_runs_with_the_header(rpc):
    op = next(o for o in OPS if o["cls"] == "read")
    result = rpc("tools/call", {"name": op["name"], "arguments": _args(op)}, OPEN)
    assert not result.get("isError"), result
    assert rpc.sent


@pytest.mark.parametrize("cls", ["read", "restricted_read", "write", "high_risk"])
def test_every_class_is_listed_with_the_header_and_hidden_without(rpc, cls):
    names = _served(cls)
    assert names
    assert not set(names) & set(tools(rpc("tools/list")))
    opened = tools(rpc("tools/list", headers=OPEN))
    assert set(names) <= set(opened)
    assert all(opened[n]["_meta"][explicit.MARK] is True for n in names)
    for name in names:
        refused = rpc("tools/call", {"name": name, "arguments": {}})
        assert refused["isError"] and "Unknown tool" in refused["content"][0]["text"]
    assert not rpc.sent


def test_production_entry_passes_the_gate(monkeypatch):
    seen = {}

    def fake(*a, **k):
        seen.update(k)
        return object()

    monkeypatch.setattr(entry, 'create_mcp_server', fake)
    monkeypatch.setattr(entry, "_build_http_app", lambda mcp, settings: object())
    monkeypatch.setattr("uvicorn.run", lambda *a, **k: None)
    entry.main()
    assert seen["check_grant"] is explicit.opened
