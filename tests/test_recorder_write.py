"""Writing statistics waits until they are really written (docs/DESIGN.md §5.2).

The coordinator advances its cursor and reads earlier sums right after a write, so the
write must not return early. These tests hold the recorder thread at chosen points with
events, so the timing that once made a coordinator test flaky (2026-11-29) is
reproduced every time instead of now and then.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Generator
from datetime import UTC, datetime, timedelta
import threading
from typing import Any
from unittest.mock import patch

from homeassistant.components.recorder import Recorder, statistics as recorder_stats
from homeassistant.components.recorder.models import StatisticData
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.recorder import get_instance
import pytest

from custom_components.lampovahti import statistics as lv_stats
from custom_components.lampovahti.statistics import (
    WRITE_CHECKS,
    async_get_sums,
    async_write_statistics,
    statistic_id,
    statistic_metadata,
)

STAT_ID = statistic_id(1001)
METADATA = statistic_metadata(1001, "Kotitalo")
FIRST_HOUR = datetime(2026, 11, 20, tzinfo=UTC)
STATISTICS = [
    StatisticData(start=FIRST_HOUR + timedelta(hours=i), state=100.0 + i, sum=float(i))
    for i in range(5)
]
TIMEOUT = 10  # seconds; only reached if a test is about to fail

pytestmark = pytest.mark.usefixtures("recorder_mock")


async def _written(hass: HomeAssistant) -> dict[datetime, float]:
    return await async_get_sums(hass, STAT_ID, FIRST_HOUR)


def _expected() -> dict[datetime, float]:
    return {s["start"]: s["sum"] for s in STATISTICS}


class _HeldImport:
    """Holds the recorder thread inside `import_statistics` until released."""

    def __init__(self) -> None:
        self.started = threading.Event()
        self.release = threading.Event()
        self._original = recorder_stats.import_statistics

    def __call__(self, *args: Any, **kwargs: Any) -> bool:
        self.started.set()
        self.release.wait(TIMEOUT)
        return self._original(*args, **kwargs)


@pytest.fixture
def held_import() -> Generator[_HeldImport]:
    """The import starts, then waits for `release`; queueing returns once it runs."""
    held = _HeldImport()
    original_add = lv_stats.async_add_external_statistics

    def add_and_wait_until_running(*args: Any) -> None:
        original_add(*args)
        # Block until the recorder thread has taken the import off its queue: the
        # queue is now empty while the import is still running.
        assert held.started.wait(TIMEOUT)

    with (
        patch.object(recorder_stats, "import_statistics", held),
        patch.object(
            lv_stats, "async_add_external_statistics", add_and_wait_until_running
        ),
    ):
        yield held
    held.release.set()


async def _still_waiting(task: asyncio.Task[Any]) -> bool:
    for _ in range(20):
        await asyncio.sleep(0)
    return not task.done()


async def test_block_till_done_does_not_wait_for_a_running_import(
    hass: HomeAssistant, held_import: _HeldImport
) -> None:
    """Why `Recorder.async_block_till_done` is not used (§5.2).

    If Home Assistant changes this, the workaround is no longer needed, but it is
    still correct.
    """
    lv_stats.async_add_external_statistics(hass, METADATA, STATISTICS)
    recorder: Recorder = get_instance(hass)
    assert recorder.async_get_commit_future() is None  # "nothing pending"
    held_import.release.set()


async def test_write_waits_for_an_import_already_running(
    hass: HomeAssistant, held_import: _HeldImport
) -> None:
    task = hass.async_create_task(async_write_statistics(hass, METADATA, STATISTICS))
    assert await _still_waiting(task)

    held_import.release.set()
    await asyncio.wait_for(task, TIMEOUT)
    assert await _written(hass) == _expected()


async def test_write_waits_for_an_import_the_recorder_retries(
    hass: HomeAssistant,
) -> None:
    """A temporary database error makes the recorder re-queue the import (§5.2)."""
    original = recorder_stats.import_statistics
    calls = 0

    def fail_once(*args: Any, **kwargs: Any) -> bool:
        nonlocal calls
        calls += 1
        return False if calls == 1 else original(*args, **kwargs)

    with patch.object(recorder_stats, "import_statistics", fail_once):
        await async_write_statistics(hass, METADATA, STATISTICS)
    assert calls == 2
    assert await _written(hass) == _expected()


@pytest.mark.parametrize(
    "lose",
    [
        pytest.param(lambda stats: [], id="nothing written"),
        pytest.param(lambda stats: stats[:-1], id="newest hour missing"),
        pytest.param(
            lambda stats: [*stats[:-1], stats[-1] | {"sum": stats[-1]["sum"] - 1}],
            id="different sum",
        ),
    ],
)
async def test_write_fails_if_the_hours_cannot_be_read_back(
    hass: HomeAssistant,
    lose: Callable[[list[StatisticData]], list[StatisticData]],
) -> None:
    """Then the coordinator keeps its cursor and the next poll repeats the write."""
    original = recorder_stats.import_statistics
    checks = 0
    original_sync = lv_stats.async_recorder_synchronized

    async def counting_sync(hass: HomeAssistant) -> None:
        nonlocal checks
        checks += 1
        await original_sync(hass)

    def lossy(instance: Any, metadata: Any, statistics: Any, table: Any) -> bool:
        return original(instance, metadata, lose(list(statistics)), table)

    with (
        patch.object(recorder_stats, "import_statistics", lossy),
        patch.object(lv_stats, "async_recorder_synchronized", counting_sync),
        pytest.raises(HomeAssistantError, match="has not written 5 hours"),
    ):
        await async_write_statistics(hass, METADATA, STATISTICS)
    assert checks == WRITE_CHECKS


async def test_nothing_to_write_does_not_touch_the_recorder(
    hass: HomeAssistant,
) -> None:
    with patch.object(lv_stats, "async_add_external_statistics") as add:
        await async_write_statistics(hass, METADATA, [])
    add.assert_not_called()
