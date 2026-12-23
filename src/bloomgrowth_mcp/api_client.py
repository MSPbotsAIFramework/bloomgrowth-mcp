import asyncio
from typing import Any

import httpx

from ._json import error_envelope

_TIMEOUT = httpx.Timeout(connect=5.0, read=30.0, write=10.0, pool=5.0)
_RETRYABLE_STATUS = {429, 500, 502, 503, 504}
_MAX_RETRIES = 3
_MAX_BACKOFF_SECONDS = 20.0

# One shared connection pool for the process lifetime. No credentials are
# ever stored on it — the access token is passed per-request via headers, so
# this is safe to share across tenants/requests (see server.py's
# contextvar-based credential isolation, which is what actually keeps
# tenants apart).
_http_client: httpx.AsyncClient | None = None


def _get_http_client() -> httpx.AsyncClient:
    global _http_client
    if _http_client is None:
        _http_client = httpx.AsyncClient(timeout=_TIMEOUT, follow_redirects=True)
    return _http_client


# status_code -> (error code, retryable). status_code 0 means a network/
# connection-level failure (no response at all).
_STATUS_TO_CODE: dict[int, tuple[str, bool]] = {
    0: ("upstream_error", True),
    400: ("invalid_argument", False),
    401: ("unauthorized", False),
    403: ("unauthorized", False),
    404: ("not_found", False),
    422: ("invalid_argument", False),
    429: ("rate_limited", True),
}


def _classify(status_code: int) -> tuple[str, bool]:
    if status_code in _STATUS_TO_CODE:
        return _STATUS_TO_CODE[status_code]
    if status_code >= 500:
        return "upstream_error", True
    return "invalid_argument", False


UNKNOWN_PREFIX = "The change may have been made. Check the record before sending it again."
REFUSED_PREFIX = "Not executed: nothing was changed. Try again in a little while."


class BloomGrowthError(Exception):
    def __init__(self, status_code: int, message: str, outcome: str | None = None):
        self.status_code = status_code
        self.message = message
        # For a write sent once: "unknown" = it may have run, "refused" = it did not run (429). None otherwise.
        self.outcome = outcome
        super().__init__(f"Bloom Growth API error {status_code}: {message}")

    @property
    def refused(self) -> bool | None:
        """Read by tools/generated.py: True when the vendor did not run the write, False when it may have."""
        return None if self.outcome is None else self.outcome == "refused"

    @property
    def retryable(self) -> bool | None:
        return None if self.outcome is None else self.outcome == "refused"

    def to_envelope(self) -> str:
        code, retryable = _classify(self.status_code)
        if self.outcome == "unknown":
            return error_envelope(code, f"{UNKNOWN_PREFIX} {self.message}", False)
        if self.outcome == "refused":
            return error_envelope(code, f"{REFUSED_PREFIX} {self.message}", True)
        return error_envelope(code, self.message, retryable)


TOKEN_PATH = "/token"  # issues a token for the posted credentials; repeating it changes nothing


class SpecClient:
    """Adapter the spec-generated tools (tools/generated.py) call: ``request(method, path, params=, json_body=, headers=)``.

    Spec paths (``/api/v1/...``) are relative to the base the BloomGrowthClient holds. Writes
    (any non-GET, and GET-typed state changes flagged ``side_effect``) are sent exactly once and
    redirects are not followed.
    """

    def __init__(self, client: "BloomGrowthClient"):
        self._client = client

    async def request(
        self,
        method: str,
        path: str,
        *,
        params: dict | None = None,
        json_body: Any = None,
        headers: dict[str, str] | None = None,
        side_effect: bool = False,
        form_body: dict | None = None,
    ) -> Any:
        return await self._client._request(
            method, path, params=params, json_body=json_body, form_body=form_body,
            extra_headers=headers, write=(method != "GET" or side_effect) and path != TOKEN_PATH,
        )


class BloomGrowthClient:
    """Async httpx client wrapping the Bloom Growth REST API (v1).

    Reuses the module-level connection pool (see _get_http_client) across
    every call made through this instance, rather than opening a new
    connection per request. The bearer access token is supplied per-request
    by the gateway (see server.py's contextvar-based credential isolation);
    this client performs no OAuth2 token exchange of its own — the token
    exchange (POST /Token) happens upstream, once, before the request ever
    reaches this server.
    """

    def __init__(self, access_token: str, base_url: str):
        self._token = access_token
        self._base_url = base_url.rstrip("/")

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self._token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }

    def _clean_params(self, params: dict | None) -> dict:
        if not params:
            return {}
        return {k: v for k, v in params.items() if v is not None}

    async def get(self, path: str, params: dict | None = None) -> Any:
        return await self._request("GET", path, params=params)

    async def post(self, path: str, json_body: Any = None, params: dict | None = None) -> Any:
        return await self._request("POST", path, params=params, json_body=json_body)

    async def put(self, path: str, json_body: Any = None, params: dict | None = None) -> Any:
        return await self._request("PUT", path, params=params, json_body=json_body)

    async def patch(self, path: str, json_body: Any = None, params: dict | None = None) -> Any:
        return await self._request("PATCH", path, params=params, json_body=json_body)

    async def delete(self, path: str, params: dict | None = None) -> Any:
        return await self._request("DELETE", path, params=params)

    async def _request(
        self,
        method: str,
        path: str,
        params: dict | None = None,
        json_body: Any = None,
        *,
        form_body: dict | None = None,
        extra_headers: dict[str, str] | None = None,
        only_429: bool = False,
        write: bool = False,
    ) -> Any:
        client = _get_http_client()
        url = f"{self._base_url}{path}"
        headers = self._headers()
        if form_body is not None:  # token exchange: the caller's credentials are in the body, no bearer header
            headers.pop("Authorization", None)
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        for k, v in (extra_headers or {}).items():  # spec-declared headers only; never auth/content headers
            if k.lower() not in ("authorization", "accept", "content-type", "content-length", "host"):
                headers[k] = v
        retryable = set() if write else {429} if only_429 else _RETRYABLE_STATUS  # state-changing calls retry only the refused-before-processing 429
        params = self._clean_params(params)

        last_exc: Exception | None = None
        for attempt in range(_MAX_RETRIES + 1):
            try:
                kw = {"follow_redirects": False} if write or form_body is not None else {}
                resp = await client.request(
                    method, url, headers=headers, params=params,
                    **({"data": form_body} if form_body is not None else {"json": json_body}), **kw
                )
            except httpx.RequestError as e:
                last_exc = e
                if write:
                    raise BloomGrowthError(0, f"{e or type(e).__name__} (url={url})", "unknown") from e
                if attempt < _MAX_RETRIES and not only_429:
                    await asyncio.sleep(min(2**attempt, _MAX_BACKOFF_SECONDS))
                    continue
                raise BloomGrowthError(0, f"{e or type(e).__name__} (url={url})") from e

            if resp.status_code in retryable and attempt < _MAX_RETRIES:
                delay = self._retry_delay(resp, attempt)
                await asyncio.sleep(delay)
                continue

            self._raise_for_status(resp, write)
            if form_body is not None and 300 <= resp.status_code < 400:
                raise BloomGrowthError(resp.status_code, f"Bloom Growth answered {method} {path} with a redirect; the credentials were not forwarded.")
            if write:  # a redirect or an empty 200/201 leaves the result unclear
                if 300 <= resp.status_code < 400:
                    raise BloomGrowthError(resp.status_code, f"Bloom Growth answered {method} {path} with a redirect.", "unknown")
                if resp.status_code != 204 and not resp.content.strip():
                    raise BloomGrowthError(resp.status_code, f"Bloom Growth answered {method} {path} with an empty response.", "unknown")
                try:
                    if resp.content.strip():
                        resp.json()
                except ValueError:
                    raise BloomGrowthError(resp.status_code, f"Bloom Growth answered {method} {path} with something that is not JSON.", "unknown")
            return self._parse_body(resp)

        # Unreachable in practice (loop always returns or raises above), but
        # keeps type checkers happy and guards against future edits.
        if last_exc:
            raise BloomGrowthError(0, f"{last_exc}") from last_exc
        raise BloomGrowthError(0, "request failed with no response")

    def _retry_delay(self, resp: httpx.Response, attempt: int) -> float:
        retry_after = resp.headers.get("Retry-After")
        if retry_after:
            try:
                return min(float(retry_after), _MAX_BACKOFF_SECONDS)
            except ValueError:
                pass
        return min(2**attempt, _MAX_BACKOFF_SECONDS)

    def _parse_body(self, resp: httpx.Response) -> Any:
        if not resp.content:
            return None
        try:
            return resp.json()
        except ValueError:
            return {"raw_response": resp.text}

    def _raise_for_status(self, resp: httpx.Response, write: bool = False) -> None:
        if resp.status_code >= 400:
            try:
                detail = resp.json()
                if isinstance(detail, dict):
                    msg = detail.get("message") or detail.get("error_description") or detail.get("error") or str(detail)
                else:
                    msg = str(detail)
            except ValueError:
                msg = resp.text
            outcome = None
            if write:
                if resp.status_code == 429:
                    outcome = "refused"
                elif resp.status_code >= 500 or resp.status_code in (408, 425):
                    outcome = "unknown"
            raise BloomGrowthError(resp.status_code, msg, outcome)
