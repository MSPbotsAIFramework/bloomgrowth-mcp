"""Rules for the generated read tools: lists are cut here to `limit` rows (at most 50) with `offset`, a cut answer
says how to read on, and bad paging values are refused before anything is sent."""
import json
import re
from typing import Any

from .generated import error_envelope, render

MAX_LIMIT = 50


_EMAIL_OR_PHONE = re.compile(r"@|(\d[\s().-]*){6,}")


async def guard(op, kw, client):
    term = kw.get("term")  # a name search must not be a way to find out whom an email address or phone number belongs to
    if isinstance(term, str) and _EMAIL_OR_PHONE.search(term):
        return error_envelope("invalid_argument", "term must be a name; searching by email address or phone number is not supported.")
    limit, offset = kw.get("limit"), kw.get("offset")
    for name, v, low in (("limit", limit, 1), ("offset", offset, 0)):
        if v is not None and (isinstance(v, bool) or not isinstance(v, int) or v < low):
            return error_envelope("invalid_argument", f"{name} must be an integer of at least {low}.")
    if limit is not None and limit > MAX_LIMIT:
        return error_envelope("invalid_argument", f"limit must be {MAX_LIMIT} or less; read on with offset.")
    return None


def _slice(data: Any, lo: int, hi: int):
    """(data with the list cut to lo:hi, total rows) for a top-level list or a dict holding one list."""
    if isinstance(data, list):
        return data[lo:hi], len(data)
    if isinstance(data, dict):
        keys = [k for k, v in data.items() if isinstance(v, list)]
        if len(keys) == 1:
            rows = data[keys[0]]
            return {**data, keys[0]: rows[lo:hi]}, len(rows)
    return None, 0


def shape(op, kw, data):
    """Apply limit/offset to a list answer; say how to get the next rows when some remain or were cut."""
    if not any(p["py"] == "limit" for p in op["params"]):
        return None
    limit = kw.get("limit") or MAX_LIMIT
    offset = kw.get("offset") or 0
    part, total = _slice(data, offset, offset + limit)
    if part is None:
        return None
    text = render(part)
    body = json.loads(text)
    chars = isinstance(body, dict) and body.get("truncated") is True and "partial" in body
    if offset + limit >= total and not chars:
        return text
    if chars:
        hint = "The answer was too long and was cut. Repeat with a smaller limit (for example 10) and read on with offset."
    else:
        hint = f"Rows {offset + 1}-{min(offset + limit, total)} of {total}. Read on with offset={offset + limit}."
    return json.dumps({"next_page": hint, "result": body}, ensure_ascii=False, separators=(",", ":"))
