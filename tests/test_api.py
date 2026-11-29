"""Tests for api.py: endpoints, pagination, errors and the API-key host check (§5.1)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone
from http import HTTPStatus
from typing import Any

import aiohttp
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
import pytest
from pytest_homeassistant_custom_component.test_util.aiohttp import (
    AiohttpClientMocker,
)
from yarl import URL

from custom_components.lampovahti.api import (
    API_KEY_HEADER,
    LampoVahtiAuthError,
    LampoVahtiClient,
    LampoVahtiConnectionError,
    LampoVahtiError,
    LampoVahtiRateLimitError,
    LampoVahtiResponseError,
    format_timestamp,
    parse_retry_after,
)
from custom_components.lampovahti.const import DEFAULT_BASE_URL
from custom_components.lampovahti.models import ConsumptionRow, Location

from .conftest import load_json_fixture

API_KEY = "test-api-key-not-real"
LOCATIONS_URL = f"{DEFAULT_BASE_URL}/v1/locations/"
CONSUMPTIONS_URL = f"{DEFAULT_BASE_URL}/v1/consumptions/"
SINCE = datetime(2026, 11, 23, 10, 15, 25, 786388, tzinfo=UTC)
SINCE_PARAM = "2026-11-23T10:15:25.786388Z"


@pytest.fixture
def client(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> LampoVahtiClient:
    """A client on Home Assistant's (mocked) shared session."""
    return LampoVahtiClient(async_get_clientsession(hass), API_KEY)


def _page(results: list[dict[str, Any]], next_url: str | None = None) -> dict[str, Any]:
    return {
        "count": len(results),
        "next": next_url,
        "previous": None,
        "results": results,
    }


def _sent_keys(aioclient_mock: AiohttpClientMocker) -> list[tuple[str, str | None]]:
    """(host, API key header) for every request made."""
    return [
        (url.host, (headers or {}).get(API_KEY_HEADER))
        for _, url, _, headers in aioclient_mock.mock_calls
    ]


# --- Endpoints -------------------------------------------------------------------


async def test_get_locations(
    client: LampoVahtiClient, aioclient_mock: AiohttpClientMocker
) -> None:
    aioclient_mock.get(LOCATIONS_URL, json=load_json_fixture("locations_multiple.json"))
    locations = await client.async_get_locations()
    assert locations == [
        Location(1001, "Kotitalo", "Testikatu 1", "00000", "Testikylä"),
        Location(1002, "Kesämökki", "Testitie 2", "00000", "Testikylä"),
    ]
    (_, url, _, headers) = aioclient_mock.mock_calls[0]
    assert url == URL(LOCATIONS_URL)
    assert headers[API_KEY_HEADER] == API_KEY
    assert headers["Accept"] == "application/json"


async def test_get_consumptions_modified_since(
    client: LampoVahtiClient,
    aioclient_mock: AiohttpClientMocker,
    week_payload: dict[str, Any],
) -> None:
    aioclient_mock.get(CONSUMPTIONS_URL, json=week_payload)
    rows = await client.async_get_consumptions(location_id=1001, modified_since=SINCE)
    assert len(rows) == 178
    assert rows == [ConsumptionRow.from_api(r) for r in week_payload["results"]]
    (_, url, _, _) = aioclient_mock.mock_calls[0]
    assert dict(url.query) == {"location_id": "1001", "modified_since": SINCE_PARAM}


async def test_get_consumptions_start_end(
    client: LampoVahtiClient, aioclient_mock: AiohttpClientMocker
) -> None:
    aioclient_mock.get(
        CONSUMPTIONS_URL, json=load_json_fixture("consumptions_empty.json")
    )
    start = datetime(2026, 10, 1, tzinfo=UTC)
    end = datetime(2026, 11, 1, 2, tzinfo=timezone(timedelta(hours=2)))
    rows = await client.async_get_consumptions(location_id=7, start=start, end=end)
    assert rows == []
    (_, url, _, _) = aioclient_mock.mock_calls[0]
    assert dict(url.query) == {
        "location_id": "7",
        "start": "2026-10-01T00:00:00Z",
        "end": "2026-11-01T00:00:00Z",
    }


@pytest.mark.parametrize(
    "kwargs",
    [
        {},
        {"start": datetime(2026, 10, 1, tzinfo=UTC)},
        {"end": datetime(2026, 10, 1, tzinfo=UTC)},
    ],
)
async def test_get_consumptions_needs_a_time_range(
    client: LampoVahtiClient, aioclient_mock: AiohttpClientMocker, kwargs: dict
) -> None:
    with pytest.raises(ValueError, match="modified_since"):
        await client.async_get_consumptions(location_id=1001, **kwargs)
    assert aioclient_mock.call_count == 0


async def test_naive_times_are_refused(
    client: LampoVahtiClient, aioclient_mock: AiohttpClientMocker
) -> None:
    with pytest.raises(ValueError, match="timezone-aware"):
        await client.async_get_consumptions(
            location_id=1001,
            modified_since=datetime(2026, 11, 23, 10),  # noqa: DTZ001
        )
    assert aioclient_mock.call_count == 0


def test_format_timestamp() -> None:
    assert format_timestamp(SINCE) == SINCE_PARAM
    helsinki = timezone(timedelta(hours=2))
    assert format_timestamp(datetime(2026, 11, 23, 12, tzinfo=helsinki)) == (
        "2026-11-23T10:00:00Z"
    )


@pytest.mark.parametrize("base_url", [DEFAULT_BASE_URL, f"{DEFAULT_BASE_URL}/"])
async def test_base_url_with_or_without_trailing_slash(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, base_url: str
) -> None:
    aioclient_mock.get(LOCATIONS_URL, json=load_json_fixture("locations_single.json"))
    client = LampoVahtiClient(async_get_clientsession(hass), API_KEY, base_url)
    assert [loc.id for loc in await client.async_get_locations()] == [1001]


# --- Pagination ------------------------------------------------------------------


async def test_pagination_across_three_pages(
    client: LampoVahtiClient,
    aioclient_mock: AiohttpClientMocker,
    week_rows: list[dict[str, Any]],
) -> None:
    page2 = f"{CONSUMPTIONS_URL}?location_id=1001&modified_since={SINCE_PARAM}&page=2"
    page3 = f"{CONSUMPTIONS_URL}?location_id=1001&modified_since={SINCE_PARAM}&page=3"
    # Most specific first: the mock matches on a subset of query parameters.
    aioclient_mock.get(page3, json=_page(week_rows[120:]))
    aioclient_mock.get(page2, json=_page(week_rows[60:120], page3))
    aioclient_mock.get(CONSUMPTIONS_URL, json=_page(week_rows[:60], page2))

    rows = await client.async_get_consumptions(location_id=1001, modified_since=SINCE)

    assert [r.date for r in rows] == [
        ConsumptionRow.from_api(r).date for r in week_rows
    ]
    assert aioclient_mock.call_count == 3
    for _, url, _, headers in aioclient_mock.mock_calls:
        assert headers[API_KEY_HEADER] == API_KEY
        assert url.query["location_id"] == "1001"
        assert url.query["modified_since"] == SINCE_PARAM
    assert [c[1].query.get("page") for c in aioclient_mock.mock_calls] == [
        None,
        "2",
        "3",
    ]


async def test_relative_next_link_is_resolved_on_the_api_host(
    client: LampoVahtiClient, aioclient_mock: AiohttpClientMocker
) -> None:
    payload = load_json_fixture("locations_multiple.json")
    aioclient_mock.get(f"{LOCATIONS_URL}?page=2", json=_page(payload["results"][1:]))
    aioclient_mock.get(LOCATIONS_URL, json=_page(payload["results"][:1], "?page=2"))
    locations = await client.async_get_locations()
    assert [loc.id for loc in locations] == [1001, 1002]


@pytest.mark.parametrize(
    "next_url",
    [
        "https://evil.example.com/external/api/v1/locations/?page=2",
        "http://api-lampovahti.salonkaukolampo.fi/external/api/v1/locations/?page=2",
        "https://api-lampovahti.salonkaukolampo.fi:8443/external/api/v1/locations/?page=2",
        "//evil.example.com/v1/locations/?page=2",
    ],
)
async def test_next_link_to_another_host_is_refused(
    client: LampoVahtiClient, aioclient_mock: AiohttpClientMocker, next_url: str
) -> None:
    payload = load_json_fixture("locations_multiple.json")
    aioclient_mock.get(next_url, json=_page(payload["results"][1:]))
    aioclient_mock.get(LOCATIONS_URL, json=_page(payload["results"][:1], next_url))
    with pytest.raises(LampoVahtiResponseError, match="another host"):
        await client.async_get_locations()
    assert _sent_keys(aioclient_mock) == [
        ("api-lampovahti.salonkaukolampo.fi", API_KEY)
    ]


async def test_repeating_next_link_does_not_loop(
    client: LampoVahtiClient, aioclient_mock: AiohttpClientMocker
) -> None:
    aioclient_mock.get(LOCATIONS_URL, json=_page([], LOCATIONS_URL))
    with pytest.raises(LampoVahtiResponseError, match="twice"):
        await client.async_get_locations()
    assert aioclient_mock.call_count == 1


async def test_redirects_are_not_followed(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """aiohttp would forward the X-API-Key header to the redirect target."""
    session = async_get_clientsession(hass)
    seen_kwargs: list[dict[str, Any]] = []

    class _SpySession:
        def get(self, *args: Any, **kwargs: Any) -> Any:
            seen_kwargs.append(kwargs)
            return session.get(*args, **kwargs)

    aioclient_mock.get(
        LOCATIONS_URL,
        status=HTTPStatus.FOUND,
        headers={"Location": "https://evil.example.com/"},
    )
    client = LampoVahtiClient(_SpySession(), API_KEY)  # type: ignore[arg-type]
    with pytest.raises(LampoVahtiResponseError, match="HTTP 302"):
        await client.async_get_locations()
    assert seen_kwargs[0]["allow_redirects"] is False
    assert seen_kwargs[0]["timeout"].total == 30
    assert aioclient_mock.call_count == 1


# --- Errors ----------------------------------------------------------------------


@pytest.mark.parametrize("status", [HTTPStatus.UNAUTHORIZED, HTTPStatus.FORBIDDEN])
async def test_auth_errors(
    client: LampoVahtiClient, aioclient_mock: AiohttpClientMocker, status: HTTPStatus
) -> None:
    aioclient_mock.get(LOCATIONS_URL, status=status)
    with pytest.raises(LampoVahtiAuthError) as err:
        await client.async_get_locations()
    assert API_KEY not in str(err.value)


@pytest.mark.parametrize(
    ("headers", "retry_after"),
    [
        ({"Retry-After": "120"}, 120.0),
        ({"Retry-After": "Wed, 01 Jan 2200 00:00:00 GMT"}, None),  # checked below
        ({}, None),
        ({"Retry-After": "soon"}, None),
    ],
)
async def test_rate_limit(
    client: LampoVahtiClient,
    aioclient_mock: AiohttpClientMocker,
    headers: dict[str, str],
    retry_after: float | None,
) -> None:
    aioclient_mock.get(
        LOCATIONS_URL, status=HTTPStatus.TOO_MANY_REQUESTS, headers=headers
    )
    with pytest.raises(LampoVahtiRateLimitError) as err:
        await client.async_get_locations()
    if "GMT" in headers.get("Retry-After", ""):
        assert err.value.retry_after is not None
        assert err.value.retry_after > 0
    else:
        assert err.value.retry_after == retry_after


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (None, None),
        ("0", 0.0),
        (" 30 ", 30.0),
        ("Mon, 23 Nov 2026 10:02:00 GMT", 120.0),
        ("Mon, 23 Nov 2026 10:02:00 -0000", 120.0),  # parsed as naive, means UTC
        ("Mon, 23 Nov 2026 09:00:00 GMT", 0.0),  # already past
        ("-5", None),
        ("later", None),
    ],
)
def test_parse_retry_after(value: str | None, expected: float | None) -> None:
    now = datetime(2026, 11, 23, 10, 0, tzinfo=UTC)
    assert parse_retry_after(value, now) == expected


@pytest.mark.parametrize(
    "status",
    [
        HTTPStatus.INTERNAL_SERVER_ERROR,
        HTTPStatus.BAD_GATEWAY,
        HTTPStatus.SERVICE_UNAVAILABLE,
    ],
)
async def test_server_errors_are_connection_errors(
    client: LampoVahtiClient, aioclient_mock: AiohttpClientMocker, status: HTTPStatus
) -> None:
    aioclient_mock.get(LOCATIONS_URL, status=status)
    with pytest.raises(LampoVahtiConnectionError, match=str(int(status))):
        await client.async_get_locations()


@pytest.mark.parametrize(
    "exc",
    [
        TimeoutError(),
        aiohttp.ClientConnectionError(),
        aiohttp.ServerDisconnectedError(),
    ],
)
async def test_network_failures_are_connection_errors(
    client: LampoVahtiClient, aioclient_mock: AiohttpClientMocker, exc: Exception
) -> None:
    aioclient_mock.get(LOCATIONS_URL, exc=exc)
    with pytest.raises(LampoVahtiConnectionError):
        await client.async_get_locations()


@pytest.mark.parametrize(
    "status", [HTTPStatus.BAD_REQUEST, HTTPStatus.NOT_FOUND, HTTPStatus.NO_CONTENT]
)
async def test_other_statuses_are_response_errors(
    client: LampoVahtiClient, aioclient_mock: AiohttpClientMocker, status: HTTPStatus
) -> None:
    aioclient_mock.get(LOCATIONS_URL, status=status)
    with pytest.raises(LampoVahtiResponseError):
        await client.async_get_locations()


@pytest.mark.parametrize(
    "body",
    [
        "not json",
        "",
        "[]",
        '"results"',
        '{"count": 0}',
        '{"results": {"id": 1}}',
        '{"results": [1, 2]}',
        '{"results": [], "next": 5}',
    ],
)
async def test_malformed_bodies_are_response_errors(
    client: LampoVahtiClient, aioclient_mock: AiohttpClientMocker, body: str
) -> None:
    aioclient_mock.get(LOCATIONS_URL, text=body)
    with pytest.raises(LampoVahtiResponseError):
        await client.async_get_locations()


async def test_unreadable_row_is_a_response_error(
    client: LampoVahtiClient,
    aioclient_mock: AiohttpClientMocker,
    week_rows: list[dict[str, Any]],
) -> None:
    bad = week_rows[:3]
    bad[2] = bad[2] | {"consumption": "lots"}
    aioclient_mock.get(CONSUMPTIONS_URL, json=_page(bad))
    with pytest.raises(LampoVahtiResponseError, match=r"consumption row .*item 2"):
        await client.async_get_consumptions(location_id=1001, modified_since=SINCE)


async def test_unreadable_location_is_a_response_error(
    client: LampoVahtiClient, aioclient_mock: AiohttpClientMocker
) -> None:
    aioclient_mock.get(LOCATIONS_URL, json=_page([{"id": 1001}]))
    with pytest.raises(LampoVahtiResponseError, match=r"location .*item 0"):
        await client.async_get_locations()


def test_all_errors_share_a_base_class() -> None:
    for error in (
        LampoVahtiAuthError,
        LampoVahtiRateLimitError,
        LampoVahtiConnectionError,
        LampoVahtiResponseError,
    ):
        assert issubclass(error, LampoVahtiError)
    assert LampoVahtiRateLimitError("x").retry_after is None
