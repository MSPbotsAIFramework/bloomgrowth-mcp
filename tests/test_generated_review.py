"""Review rules for the generated tools: classes, withheld keys, paging, write-once, descriptions."""
import json
import re

import httpx
import pytest
from mcp.server.fastmcp import FastMCP

from bloomgrowth_mcp import api_client, server
from bloomgrowth_mcp.api_client import BloomGrowthClient, SpecClient
from bloomgrowth_mcp.tools import generated as G
from bloomgrowth_mcp.tools import generated_page as P
from bloomgrowth_mcp.tools.generated_ops import OPS

BY = {o["name"]: o for o in OPS}
READS = [o for o in OPS if o["cls"] == "read"]
LISTS = [o for o in READS if any(p["py"] == "limit" for p in o["params"])]


class Upstream:
    def __init__(self, monkeypatch, handler):
        self.seen = []

        def h(request):
            self.seen.append(request)
            return handler(request)

        monkeypatch.setattr(api_client, "_http_client", httpx.AsyncClient(transport=httpx.MockTransport(h)))

        async def fast(*a, **k):
            return None

        monkeypatch.setattr(api_client.asyncio, "sleep", fast)


def make_app(served=("read", "restricted_read", "write", "high_risk")):
    app = FastMCP("t")
    G.register(app, lambda: SpecClient(BloomGrowthClient("k", "https://app.bloomgrowth.com")), check_grant=lambda n: True,
               guard=P.guard, shape=P.shape, served=served)
    return app


async def call(app, name, args):
    res = await app.call_tool(name, args)
    content = res[0] if isinstance(res, tuple) else res
    return "\n".join(c.text for c in content)


def test_class_counts_and_served():
    assert G.SERVED == ("read",)
    cls = {c: sum(o["cls"] == c for o in OPS) for c in ("read", "restricted_read", "write", "high_risk")}
    assert cls == {"read": 36, "restricted_read": 29, "write": 31, "high_risk": 25}
    assert sum(o["method"] == "DELETE" for o in OPS) == 14


def test_default_registration_is_reads_only_and_off_by_default():
    app = FastMCP("t")
    G.register(app, lambda: None, check_grant=lambda n: True)
    names = {t.name for t in app._tool_manager.list_tools()}
    assert names == {o["name"] for o in READS}
    assert all(t.meta["requiresExplicitGrant"] is True for t in app._tool_manager.list_tools())
    app2 = FastMCP("t")
    G.register(app2, lambda: None)
    assert not app2._tool_manager.list_tools()


def test_notes_pad_links_are_not_plain_reads():
    for o in OPS:
        if "/notes/" in o["path"]:
            assert o["cls"] == "restricted_read"


def test_every_tool_is_marked_untested_and_described():
    app = make_app()
    for t in app._tool_manager.list_tools():
        assert "[not yet tested with a live account]" in t.description, t.name
        assert "<br" not in t.description
    for o in OPS:
        assert o["summary"].strip()
        for p in o["params"]:
            assert p["desc"] or p["py"] in ("body",), (o["name"], p["py"])


def test_no_confirm_parameter_anywhere():
    app = make_app()
    for t in app._tool_manager.list_tools():
        assert "confirm" not in t.parameters["properties"], t.name


def test_write_and_delete_descriptions_say_what_they_do():
    app = make_app()
    tools = {t.name: t for t in app._tool_manager.list_tools()}
    for o in OPS:
        if o["method"] == "DELETE":
            assert "permanent" in tools[o["name"]].description
        elif o["cls"] in ("write", "high_risk"):
            assert "Changes data" in tools[o["name"]].description


@pytest.mark.parametrize("key", [
    "Cost", "unitCost", "hourly-rate", "Price", "grossMargin", "revenue", "Budget", "CustomFields", "custom field", "ImageUrl",
    "image_url", "link", "externalLink", "external-link-x", "published_id", "reportAccess", "requestBody", "request body",
    "automationParams", "uriParams", "command", "script", "connectionString", "trace", "log", "Email", "emailAddress",
    "EmailList", "attendee_email", "Phone", "phoneNumber", "mobile", "UserName", "login", "password", "ApiKey", "Notes"])
def test_withheld_keys_are_removed_at_every_depth(key):
    out = G.slim({"Id": 1, "a": [{"b": {key: "x", "Keep": "y"}}], key: "z"})
    assert out == {"Id": 1, "a": [{"b": {"Keep": "y"}}]}


@pytest.mark.parametrize("key", ["Name", "Title", "cost_centre", "costCenter", "tax_rate", "exchangeRate", "currency_rate", "ForWeek",
                                 "Completion", "catalog", "dialog", "Owner"])
def test_harmless_keys_stay(key):
    assert G.slim({key: "x"}) == {key: "x"}


def test_name_value_pairs_of_withheld_names_hide_the_value():
    assert G.slim({"name": "Unit Cost", "value": 5}) == {"name": "Unit Cost"}
    assert G.slim({"Name": "Gross Margin", "Value": 5, "Id": 2}) == {"Name": "Gross Margin", "Id": 2}


def test_no_registered_read_offers_a_withheld_parameter():
    for o in READS:
        for p in o["params"]:
            assert not G.DROP_PATTERN.search(G._fold(p["wire"])), (o["name"], p["wire"])


def test_withheld_fields_do_not_reach_the_caller(monkeypatch):
    Upstream(monkeypatch, lambda r: httpx.Response(200, json=[{"Id": 1, "Name": "Goal", "OwnerEmail": "a@b.c", "ImageUrl": "http://x"}]))
    out = json.loads(asyncio_run(call(make_app(), "bloomgrowth_get_api_v1_rocks_user_mine", {})))
    assert out == [{"Id": 1, "Name": "Goal"}]


def asyncio_run(coro):
    import asyncio
    return asyncio.new_event_loop().run_until_complete(coro)


@pytest.mark.asyncio
async def test_lists_without_upstream_paging_have_limit_and_offset(monkeypatch):
    assert len(LISTS) >= 20
    rows = [{"Id": i} for i in range(120)]
    up = Upstream(monkeypatch, lambda r: httpx.Response(200, json=rows))
    app = make_app()
    name = "bloomgrowth_get_api_v1_l10_list"
    first = json.loads(await call(app, name, {}))
    assert [r["Id"] for r in first["result"]] == list(range(50))
    assert "offset=50" in first["next_page"] and "of 120" in first["next_page"]
    last = json.loads(await call(app, name, {"limit": 50, "offset": 100}))
    assert last == [{"Id": i} for i in range(100, 120)]
    small = json.loads(await call(app, name, {"limit": 5, "offset": 5}))
    assert [r["Id"] for r in small["result"]] == [5, 6, 7, 8, 9] and "offset=10" in small["next_page"]
    assert all("limit" not in r.url.params and "offset" not in r.url.params for r in up.seen)


@pytest.mark.asyncio
@pytest.mark.parametrize("args", [{"limit": 51}, {"limit": 0}, {"offset": -1}])
async def test_bad_paging_is_refused_before_any_request(monkeypatch, args):
    up = Upstream(monkeypatch, lambda r: httpx.Response(200, json=[]))
    out = json.loads(await call(make_app(), "bloomgrowth_get_api_v1_l10_list", args))
    assert out["error"]["code"] == "invalid_argument" and not up.seen


@pytest.mark.asyncio
async def test_short_list_is_returned_as_is(monkeypatch):
    Upstream(monkeypatch, lambda r: httpx.Response(200, json=[{"Id": 1}]))
    assert json.loads(await call(make_app(), "bloomgrowth_get_api_v1_l10_list", {})) == [{"Id": 1}]


WRITE = "bloomgrowth_post_api_v1_issues_create"
DELETE = "bloomgrowth_delete_api_v1_headline_headline_id"
ARGS = {WRITE: {"body": {"title": "t", "meetingId": 1}}, DELETE: {"headline_id": 3}}


@pytest.mark.asyncio
@pytest.mark.parametrize("name", [WRITE, DELETE])
@pytest.mark.parametrize("status,needle,retry", [(429, "Not executed", True), (500, "may have been made", False),
                                                  (503, "may have been made", False), (302, "may have been made", False)])
async def test_write_is_sent_once_and_outcome_is_stated(monkeypatch, name, status, needle, retry):
    up = Upstream(monkeypatch, lambda r: httpx.Response(status, json={"message": "m"}, headers={"location": "http://evil/"} if status == 302 else {}))
    err = json.loads(await call(make_app(), name, ARGS[name]))["error"]
    assert len(up.seen) == 1 and needle in err["message"] and err["retryable"] is retry
    assert not [r for r in up.seen if r.url.host != "app.bloomgrowth.com"]


@pytest.mark.asyncio
@pytest.mark.parametrize("name", [WRITE, DELETE])
async def test_write_timeout_and_empty_body_are_unclear(monkeypatch, name):
    def boom(r):
        raise httpx.ReadTimeout("t", request=r)

    Upstream(monkeypatch, boom)
    err = json.loads(await call(make_app(), name, ARGS[name]))["error"]
    assert "may have been made" in err["message"] and err["retryable"] is False
    Upstream(monkeypatch, lambda r: httpx.Response(200, content=b""))
    err = json.loads(await call(make_app(), name, ARGS[name]))["error"]
    assert "may have been made" in err["message"] and err["retryable"] is False


@pytest.mark.asyncio
async def test_write_4xx_shows_the_vendor_reason_and_204_is_success(monkeypatch):
    Upstream(monkeypatch, lambda r: httpx.Response(400, json={"message": "Title is required"}))
    err = json.loads(await call(make_app(), WRITE, ARGS[WRITE]))["error"]
    assert "Title is required" in err["message"] and err["retryable"] is False and err["code"] == "invalid_argument"
    Upstream(monkeypatch, lambda r: httpx.Response(204))
    assert json.loads(await call(make_app(), DELETE, ARGS[DELETE])) == {"ok": True}
    Upstream(monkeypatch, lambda r: httpx.Response(200, json={"Id": 9}))
    assert json.loads(await call(make_app(), WRITE, ARGS[WRITE])) == {"Id": 9}


@pytest.mark.asyncio
async def test_read_429_is_still_retried(monkeypatch):
    plan = [429, 200]
    Upstream(monkeypatch, lambda r: httpx.Response(plan.pop(0), json=[{"Id": 1}]))
    assert json.loads(await call(make_app(), "bloomgrowth_get_api_v1_l10_list", {})) == [{"Id": 1}]


def test_server_wires_paging_and_keeps_new_tools_off_without_the_header():
    from bloomgrowth_mcp.config import Settings
    app = server.create_mcp_server(Settings(), check_grant=lambda n: True)
    names = {t.name for t in app._tool_manager.list_tools()}
    assert "bloomgrowth_get_api_v1_l10_list" in names and "bloomgrowth_post_api_v1_issues_create" not in names
    assert "bloomgrowth_get_measurable" in names  # old tools are untouched


def test_headed_list_is_under_one_megabyte():
    app = make_app(served=("read",))
    size = sum(len(t.name) + len(t.description) + len(json.dumps(t.parameters)) for t in app._tool_manager.list_tools())
    assert size < 1_000_000
