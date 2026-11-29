"""Data models for the LämpöVahti API.

Must not import Home Assistant (docs/DESIGN.md §5.1). Parsing raises TypeError for a
field of the wrong type and ValueError for a missing field or a bad value; the API
client turns both into LampoVahtiResponseError.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Self

STATUS_READ = "read"


def parse_timestamp(value: object) -> datetime:
    """Parse an API timestamp into a timezone-aware UTC datetime.

    Accepts both `Z` and numeric offsets such as `+00:00`. Naive values are rejected:
    the API documents every timestamp as UTC, so a missing offset means a schema change.
    """
    if not isinstance(value, str):
        raise TypeError(f"timestamp must be a string, got {type(value).__name__}")
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        raise ValueError(f"timestamp has no UTC offset: {value!r}")
    return parsed.astimezone(UTC)


def _require(data: Mapping[str, Any], key: str) -> Any:
    try:
        return data[key]
    except KeyError:
        raise ValueError(f"missing field {key!r}") from None


def _int(data: Mapping[str, Any], key: str) -> int:
    value = _require(data, key)
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise TypeError(f"{key!r} must be a number, got {value!r}")
    if value != int(value):
        raise ValueError(f"{key!r} must be a whole number, got {value!r}")
    return int(value)


def _optional_float(data: Mapping[str, Any], key: str) -> float | None:
    value = _require(data, key)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise TypeError(f"{key!r} must be a number or null, got {value!r}")
    return float(value)


def _str(data: Mapping[str, Any], key: str) -> str:
    value = _require(data, key)
    if not isinstance(value, str):
        raise TypeError(f"{key!r} must be a string, got {value!r}")
    return value


def _optional_str(data: Mapping[str, Any], key: str) -> str | None:
    value = data.get(key)
    if value is None:
        return None
    if not isinstance(value, str):
        raise TypeError(f"{key!r} must be a string or null, got {value!r}")
    return value


@dataclass(frozen=True, slots=True)
class Location:
    """A location (metering point) the API key can see."""

    id: int
    name: str
    address: str | None = None
    postal_code: str | None = None
    city: str | None = None

    @classmethod
    def from_api(cls, data: Mapping[str, Any]) -> Self:
        """Build from one item of `GET /v1/locations/`."""
        return cls(
            id=_int(data, "id"),
            name=_str(data, "name"),
            address=_optional_str(data, "address"),
            postal_code=_optional_str(data, "postal_code"),
            city=_optional_str(data, "city"),
        )


@dataclass(frozen=True, slots=True)
class ConsumptionRow:
    """One hourly row of `GET /v1/consumptions/` (DESIGN.md §2).

    `date` is the END of the hour the row describes (§3.1). Energy values are in Wh.
    """

    location_id: int
    date: datetime
    consumption: int
    reading_total: float | None
    flow_temperature: float | None
    return_temperature: float | None
    flow: float | None
    serial_number: str
    status: str
    modified_at: datetime | None

    @classmethod
    def from_api(cls, data: Mapping[str, Any]) -> Self:
        """Build from one item of the `results` list."""
        modified_at = _require(data, "modified_at")
        return cls(
            location_id=_int(data, "location_id"),
            date=parse_timestamp(_require(data, "date")),
            consumption=_int(data, "consumption"),
            reading_total=_optional_float(data, "reading_total"),
            flow_temperature=_optional_float(data, "flow_temperature"),
            return_temperature=_optional_float(data, "return_temperature"),
            flow=_optional_float(data, "flow"),
            serial_number=_str(data, "serial_number"),
            status=_str(data, "status"),
            modified_at=None if modified_at is None else parse_timestamp(modified_at),
        )
