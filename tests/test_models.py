"""Tests for models.py: parsing API payloads into dataclasses (no Home Assistant)."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest

from custom_components.lampovahti.models import (
    ConsumptionRow,
    Location,
    parse_timestamp,
)

from .conftest import load_json_fixture


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("2026-11-17T21:00:00Z", datetime(2026, 11, 17, 21, tzinfo=UTC)),
        ("2026-11-17T21:00:00+00:00", datetime(2026, 11, 17, 21, tzinfo=UTC)),
        ("2026-11-17T23:00:00+02:00", datetime(2026, 11, 17, 21, tzinfo=UTC)),
        (
            "2026-11-23T10:15:25.786388Z",
            datetime(2026, 11, 23, 10, 15, 25, 786388, tzinfo=UTC),
        ),
    ],
)
def test_parse_timestamp_returns_utc(value: str, expected: datetime) -> None:
    parsed = parse_timestamp(value)
    assert parsed == expected
    assert parsed.tzinfo is UTC


@pytest.mark.parametrize("value", ["2026-11-17T21:00:00", "yesterday", "", 1700000000])
def test_parse_timestamp_rejects_naive_and_garbage(value: object) -> None:
    with pytest.raises((TypeError, ValueError), match=r"."):
        parse_timestamp(value)


def test_week_rows_parse(week_rows: list[dict[str, Any]]) -> None:
    rows = [ConsumptionRow.from_api(r) for r in week_rows]
    assert len(rows) == 178
    first = rows[0]
    assert first == ConsumptionRow(
        location_id=1001,
        date=datetime(2026, 11, 16, 0, tzinfo=UTC),
        consumption=2000,
        reading_total=19352000.0,
        flow_temperature=68.8,
        return_temperature=68.21,
        flow=2.078,
        serial_number="TEST00000001",
        status="read",
        modified_at=datetime(2026, 11, 16, 3, 15, 42, 714048, tzinfo=UTC),
    )
    assert all(r.date.tzinfo is UTC for r in rows)


def test_row_nullable_fields(week_rows: list[dict[str, Any]]) -> None:
    data = week_rows[0] | {
        "reading_total": None,
        "flow_temperature": None,
        "return_temperature": None,
        "flow": None,
        "modified_at": None,
        "status": "estimated",
        "serial_number": "",
    }
    row = ConsumptionRow.from_api(data)
    assert row.reading_total is None
    assert row.flow_temperature is None
    assert row.return_temperature is None
    assert row.flow is None
    assert row.modified_at is None
    assert row.status == "estimated"
    assert row.serial_number == ""


def test_row_accepts_integral_numbers_in_either_type(
    week_rows: list[dict[str, Any]],
) -> None:
    data = week_rows[0] | {"location_id": 1001.0, "consumption": 2000.0, "flow": 2}
    row = ConsumptionRow.from_api(data)
    assert row.location_id == 1001
    assert isinstance(row.location_id, int)
    assert row.consumption == 2000
    assert isinstance(row.consumption, int)
    assert row.flow == 2.0
    assert isinstance(row.flow, float)


@pytest.mark.parametrize(
    "change",
    [
        {"consumption": "2000"},
        {"consumption": 1500.5},
        {"consumption": True},
        {"consumption": None},
        {"location_id": "1001"},
        {"reading_total": "19352000"},
        {"reading_total": False},
        {"flow": "2.0"},
        {"serial_number": None},
        {"status": 1},
        {"date": "not a date"},
        {"date": "2026-11-16T00:00:00"},
        {"modified_at": "not a date"},
    ],
)
def test_row_rejects_wrong_types(
    week_rows: list[dict[str, Any]], change: dict[str, Any]
) -> None:
    with pytest.raises((TypeError, ValueError), match=r"."):
        ConsumptionRow.from_api(week_rows[0] | change)


@pytest.mark.parametrize(
    "field",
    [
        "location_id",
        "date",
        "consumption",
        "reading_total",
        "flow_temperature",
        "return_temperature",
        "flow",
        "serial_number",
        "status",
        "modified_at",
    ],
)
def test_row_rejects_missing_field(week_rows: list[dict[str, Any]], field: str) -> None:
    data = dict(week_rows[0])
    del data[field]
    with pytest.raises(ValueError, match=field):
        ConsumptionRow.from_api(data)


def test_locations_parse() -> None:
    payload = load_json_fixture("locations_multiple.json")
    locations = [Location.from_api(item) for item in payload["results"]]
    assert locations == [
        Location(1001, "Kotitalo", "Testikatu 1", "00000", "Testikylä"),
        Location(1002, "Kesämökki", "Testitie 2", "00000", "Testikylä"),
    ]


def test_location_optional_fields_may_be_missing_or_null() -> None:
    assert Location.from_api({"id": 7, "name": "Mökki", "city": None}) == Location(
        7, "Mökki"
    )


@pytest.mark.parametrize(
    "data",
    [
        {"name": "No id"},
        {"id": 7},
        {"id": "7", "name": "Text id"},
        {"id": 7, "name": None},
        {"id": 7, "name": "Bad address", "address": 12},
    ],
)
def test_location_rejects_malformed(data: dict[str, Any]) -> None:
    with pytest.raises((TypeError, ValueError), match=r"."):
        Location.from_api(data)
