"""The informational meter-change repair issue (docs/DESIGN.md §4.4)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from freezegun.api import FrozenDateTimeFactory
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir
import pytest
from pytest_homeassistant_custom_component.test_util.aiohttp import (
    AiohttpClientMocker,
)

from custom_components.lampovahti.const import DOMAIN

from .common import ALL_PUBLISHED, async_setup_location
from .fake_api import FakeApi

pytestmark = pytest.mark.usefixtures(
    "recorder_mock", "enable_custom_integrations", "no_backfill_pause"
)

PACKAGE = Path(__file__).parent.parent / "custom_components" / "lampovahti"


def _our_issues(hass: HomeAssistant) -> list[ir.IssueEntry]:
    return [i for (d, _), i in ir.async_get(hass).issues.items() if d == DOMAIN]


async def test_meter_change_raises_an_informational_issue(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    aioclient_mock: AiohttpClientMocker,
    week_rows: list[dict[str, Any]],
) -> None:
    await hass.config.async_set_time_zone("Europe/Helsinki")
    changed = week_rows[:120] + [
        r | {"serial_number": "NEW0001"} for r in week_rows[120:]
    ]
    FakeApi(aioclient_mock, changed)
    freezer.move_to(ALL_PUBLISHED)
    entry = await async_setup_location(hass)

    issues = _our_issues(hass)
    assert len(issues) == 1
    issue = issues[0]
    assert issue.translation_key == "meter_changed"
    assert not issue.is_fixable
    assert issue.is_persistent
    assert issue.severity is ir.IssueSeverity.WARNING
    # The row dated 21 Nov 00:00 UTC is the hour 23:00-00:00 UTC, 01:00 in Helsinki.
    assert issue.translation_placeholders == {
        "location": "Kotitalo",
        "hour": "2026-11-21 01:00",
    }
    assert entry.runtime_data.data.meter_changes[0].date.isoformat() == (
        "2026-11-21T00:00:00+00:00"
    )

    # Issues of other entries and other integrations are left alone.
    for domain, issue_id in ((DOMAIN, "meter_changed_other_1"), ("other", "x")):
        ir.async_create_issue(
            hass,
            domain,
            issue_id,
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key="meter_changed",
        )
    await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()
    assert set(ir.async_get(hass).issues) == {
        (DOMAIN, "meter_changed_other_1"),
        ("other", "x"),
    }


async def test_no_issue_without_a_meter_change(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    aioclient_mock: AiohttpClientMocker,
    week_rows: list[dict[str, Any]],
) -> None:
    FakeApi(aioclient_mock, week_rows)
    freezer.move_to(ALL_PUBLISHED)
    await async_setup_location(hass)
    assert _our_issues(hass) == []


def test_issue_text_exists_with_its_placeholders() -> None:
    for name in ("strings.json", "translations/en.json", "translations/fi.json"):
        issue = json.loads((PACKAGE / name).read_text(encoding="utf-8"))["issues"][
            "meter_changed"
        ]
        for text in (issue["title"], issue["description"]):
            assert "{location}" in text, name
        assert "{hour}" in issue["description"], name
