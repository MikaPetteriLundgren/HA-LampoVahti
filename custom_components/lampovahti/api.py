"""Client for the LämpöVahti external API (docs/DESIGN.md §2, §5.1).

Must not import Home Assistant (docs/DESIGN.md §5.1). The integration passes in the
shared aiohttp session from `async_get_clientsession(hass)`.

The API key is sent only to the scheme, host and port of `base_url`: `next` links are
checked before they are followed, and redirects are never followed, because aiohttp
would forward the `X-API-Key` header to the redirect target.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from http import HTTPStatus
import logging
from typing import Any

import aiohttp
from yarl import URL

from .const import DEFAULT_BASE_URL, REQUEST_TIMEOUT_SECONDS
from .models import ConsumptionRow, Location

_LOGGER = logging.getLogger(__name__)

LOCATIONS_PATH = "v1/locations/"
CONSUMPTIONS_PATH = "v1/consumptions/"
API_KEY_HEADER = "X-API-Key"


class LampoVahtiError(Exception):
    """Base class for all LämpöVahti API errors."""


class LampoVahtiAuthError(LampoVahtiError):
    """The API key was rejected (HTTP 401 or 403)."""


class LampoVahtiRateLimitError(LampoVahtiError):
    """Too many requests (HTTP 429)."""

    def __init__(self, message: str, retry_after: float | None = None) -> None:
        """Store how many seconds to wait, if the API said so."""
        super().__init__(message)
        self.retry_after = retry_after


class LampoVahtiConnectionError(LampoVahtiError):
    """Timeout, connection failure or a server error (HTTP 5xx)."""


class LampoVahtiResponseError(LampoVahtiError):
    """The API answered with something this client does not understand."""


class LampoVahtiClient:
    """Async client for the LämpöVahti external API."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        api_key: str,
        base_url: str = DEFAULT_BASE_URL,
    ) -> None:
        """Create a client. `base_url` is the API root, e.g. DEFAULT_BASE_URL."""
        self._session = session
        self._api_key = api_key
        base = URL(base_url)
        self._base_url = (
            base if base.path.endswith("/") else base.with_path(f"{base.path}/")
        )
        self._timeout = aiohttp.ClientTimeout(total=REQUEST_TIMEOUT_SECONDS)

    async def async_get_locations(self) -> list[Location]:
        """Return every location the API key can see."""
        items = await self._get_all(self._base_url.join(URL(LOCATIONS_PATH)), {})
        return _parse_all(items, Location.from_api, "location")

    async def async_get_consumptions(
        self,
        *,
        location_id: int,
        start: datetime | None = None,
        end: datetime | None = None,
        modified_since: datetime | None = None,
    ) -> list[ConsumptionRow]:
        """Return the hourly rows of one location, in API order.

        Pass `modified_since`, or both `start` and `end` (`end` exclusive). Times must
        be timezone-aware.
        """
        if modified_since is None and (start is None or end is None):
            raise ValueError("pass modified_since, or both start and end")
        params: dict[str, str] = {"location_id": str(location_id)}
        for name, value in (
            ("start", start),
            ("end", end),
            ("modified_since", modified_since),
        ):
            if value is not None:
                params[name] = format_timestamp(value)
        items = await self._get_all(self._base_url.join(URL(CONSUMPTIONS_PATH)), params)
        return _parse_all(items, ConsumptionRow.from_api, "consumption row")

    async def _get_all(
        self, url: URL, params: Mapping[str, str]
    ) -> list[Mapping[str, Any]]:
        """Fetch every page, following `next` links that stay on the API host."""
        results: list[Mapping[str, Any]] = []
        next_url: URL | None = url.update_query(params)
        seen: set[URL] = set()
        while next_url is not None:
            if next_url in seen:
                raise LampoVahtiResponseError(
                    "the API returned the same page link twice"
                )
            seen.add(next_url)
            page = await self._get_json(next_url)
            page_results, link = _parse_envelope(page)
            results.extend(page_results)
            next_url = None if link is None else self._checked_next(next_url, link)
        return results

    def _checked_next(self, current: URL, link: str) -> URL:
        target = URL(link)
        if not target.is_absolute():
            target = current.join(target)
        if (target.scheme, target.host, target.port) != (
            self._base_url.scheme,
            self._base_url.host,
            self._base_url.port,
        ):
            raise LampoVahtiResponseError(
                f"refusing to follow a page link to another host: {target.host}"
            )
        return target

    async def _get_json(self, url: URL) -> Any:
        _LOGGER.debug("GET %s", url)
        try:
            async with self._session.get(
                url,
                headers={API_KEY_HEADER: self._api_key, "Accept": "application/json"},
                timeout=self._timeout,
                allow_redirects=False,
            ) as response:
                _raise_for_status(response)
                try:
                    return await response.json(content_type=None)
                except ValueError as err:
                    raise LampoVahtiResponseError(
                        "the API returned invalid JSON"
                    ) from err
        except TimeoutError as err:
            raise LampoVahtiConnectionError("the API did not answer in time") from err
        except aiohttp.ClientError as err:
            raise LampoVahtiConnectionError(
                f"could not connect to the API: {type(err).__name__}"
            ) from err


def format_timestamp(value: datetime) -> str:
    """Format a timezone-aware time as UTC ISO 8601 with `Z`, keeping microseconds."""
    if value.tzinfo is None:
        raise ValueError("times sent to the API must be timezone-aware")
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _raise_for_status(response: aiohttp.ClientResponse) -> None:
    status = response.status
    if HTTPStatus.OK <= status < HTTPStatus.MULTIPLE_CHOICES:
        return
    if status in (HTTPStatus.UNAUTHORIZED, HTTPStatus.FORBIDDEN):
        raise LampoVahtiAuthError(f"the API rejected the API key (HTTP {status})")
    if status == HTTPStatus.TOO_MANY_REQUESTS:
        retry_after = parse_retry_after(response.headers.get("Retry-After"))
        raise LampoVahtiRateLimitError(
            "the API rate limit was exceeded (HTTP 429)", retry_after
        )
    if status >= HTTPStatus.INTERNAL_SERVER_ERROR:
        raise LampoVahtiConnectionError(f"the API had a server error (HTTP {status})")
    raise LampoVahtiResponseError(f"unexpected answer from the API (HTTP {status})")


def parse_retry_after(value: str | None, now: datetime | None = None) -> float | None:
    """Seconds to wait from a `Retry-After` header: delta-seconds or an HTTP date."""
    if value is None:
        return None
    value = value.strip()
    if value.isdigit():
        return float(value)
    try:
        when = parsedate_to_datetime(value)
    except TypeError, ValueError:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    seconds = (when - (now or datetime.now(UTC))).total_seconds()
    return max(seconds, 0.0)


def _parse_envelope(page: Any) -> tuple[list[Mapping[str, Any]], str | None]:
    if not isinstance(page, dict):
        raise LampoVahtiResponseError("the API answer is not a JSON object")
    results = page.get("results")
    link = page.get("next")
    if not isinstance(results, list) or not all(isinstance(r, dict) for r in results):
        raise LampoVahtiResponseError("the API answer has no valid 'results' list")
    if link is not None and not isinstance(link, str):
        raise LampoVahtiResponseError("the API answer has an invalid 'next' link")
    return results, link or None


def _parse_all[T](
    items: list[Mapping[str, Any]],
    parse: Callable[[Mapping[str, Any]], T],
    what: str,
) -> list[T]:
    parsed = []
    for index, item in enumerate(items):
        try:
            parsed.append(parse(item))
        except (TypeError, ValueError) as err:
            raise LampoVahtiResponseError(
                f"the API returned a {what} that cannot be read (item {index}): {err}"
            ) from err
    return parsed
