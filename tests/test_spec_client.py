"""SpecClient retry policy: state-changing calls retry only on 429; GET keeps the existing retry set."""
import httpx
import pytest

from bloomgrowth_mcp import api_client
from bloomgrowth_mcp.api_client import BloomGrowthClient, BloomGrowthError, SpecClient


@pytest.fixture
def calls(monkeypatch):
    class Seen(list):
        plan: dict

    seen = Seen()
    plan = {"statuses": []}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        st = plan["statuses"].pop(0) if plan["statuses"] else 200
        return httpx.Response(st, json={"ok": st == 200})

    monkeypatch.setattr(api_client, "_http_client", httpx.AsyncClient(transport=httpx.MockTransport(handler)))

    async def _fast(*a, **k):
        return None

    monkeypatch.setattr(api_client.asyncio, "sleep", _fast)
    seen.plan = plan
    return seen


def _client():
    return SpecClient(BloomGrowthClient("k", "https://app.bloomgrowth.com"))


@pytest.mark.asyncio
async def test_write_not_retried_on_500(calls):
    calls.plan["statuses"] = [500, 200]
    with pytest.raises(BloomGrowthError):
        await _client().request("POST", "/api/v1/users/mine", json_body={"a": 1})
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_write_429_is_sent_once_and_marked_not_executed(calls):
    calls.plan["statuses"] = [429, 200]
    with pytest.raises(BloomGrowthError) as e:
        await _client().request("POST", "/api/v1/users/mine", json_body={"a": 1})
    assert len(calls) == 1 and e.value.refused is True


@pytest.mark.asyncio
async def test_get_typed_state_change_not_retried_on_500(calls):
    calls.plan["statuses"] = [503, 200]
    with pytest.raises(BloomGrowthError):
        await _client().request("GET", "/api/v1/todo/1/complete", side_effect=True)
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_plain_get_retries_5xx_and_sends_spec_header(calls):
    calls.plan["statuses"] = [503, 200]
    assert await _client().request("GET", "/api/v1/users/mine", headers={"X-Test": "1", "Authorization": "evil"}) == {"ok": True}
    assert len(calls) == 2
    assert calls[-1].headers["X-Test"] == "1" and calls[-1].headers["Authorization"] == "Bearer k"
    assert str(calls[-1].url) == "https://app.bloomgrowth.com/api/v1/users/mine"


@pytest.mark.asyncio
async def test_write_with_non_json_200_is_unknown_and_read_is_unchanged(monkeypatch):
    html = lambda request: httpx.Response(200, text="<html>login</html>", headers={"content-type": "text/html"})
    monkeypatch.setattr(api_client, "_http_client", httpx.AsyncClient(transport=httpx.MockTransport(html)))
    with pytest.raises(BloomGrowthError) as e:
        await _client().request("POST", "/api/v1/users/mine", json_body={"a": 1})
    assert e.value.outcome == "unknown" and e.value.retryable is False
    assert '"retryable": false' in e.value.to_envelope().replace('":false', '": false')
    assert "Check the record" in e.value.to_envelope()
    assert await _client().request("GET", "/api/v1/users/mine") == {"raw_response": "<html>login</html>"}
