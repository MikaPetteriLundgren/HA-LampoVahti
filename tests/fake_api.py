"""A fake LämpöVahti consumptions endpoint for coordinator tests.

It answers as the real API would have at the (frozen) current time: only rows whose
`modified_at` has already passed are visible. `modified_since` returns rows with
`modified_at >= value` ordered by `modified_at`; `start`/`end` return rows with
`start <= date < end` ordered by `date` (docs/DESIGN.md §2).
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.test_util.aiohttp import (
    AiohttpClientMocker,
    AiohttpClientMockResponse,
)
from yarl import URL

from custom_components.lampovahti.const import DEFAULT_BASE_URL

CONSUMPTIONS_URL = f"{DEFAULT_BASE_URL}/v1/consumptions/"


def ts(value: str) -> datetime:
    """Parse an API timestamp."""
    return datetime.fromisoformat(value)


class FakeApi:
    """Serves `rows` (API dicts) through `aioclient_mock`."""

    def __init__(
        self, aioclient_mock: AiohttpClientMocker, rows: list[dict[str, Any]]
    ) -> None:
        """Register the endpoint."""
        self.rows = [dict(r) for r in rows]
        self.requests: list[dict[str, str]] = []
        self.next_responses: list[dict[str, Any]] = []
        """Queued responses (kwargs for AiohttpClientMockResponse) served first."""
        aioclient_mock.get(CONSUMPTIONS_URL, side_effect=self._handle)

    async def _handle(
        self, method: str, url: URL, data: Any
    ) -> AiohttpClientMockResponse:
        query = dict(url.query)
        self.requests.append(query)
        if self.next_responses:
            return AiohttpClientMockResponse(method, url, **self.next_responses.pop(0))
        now = dt_util.utcnow()
        visible = [r for r in self.rows if ts(r["modified_at"]) <= now]
        if "modified_since" in query:
            since = ts(query["modified_since"])
            selected = sorted(
                (r for r in visible if ts(r["modified_at"]) >= since),
                key=lambda r: ts(r["modified_at"]),
            )
        else:
            start, end = ts(query["start"]), ts(query["end"])
            selected = sorted(
                (r for r in visible if start <= ts(r["date"]) < end),
                key=lambda r: ts(r["date"]),
            )
        payload = {
            "count": len(selected),
            "next": None,
            "previous": None,
            "results": selected,
        }
        return AiohttpClientMockResponse(method, url, json=payload)
