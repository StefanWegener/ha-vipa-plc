"""Tests for the time-based travel in cover.py (hold mode)."""
import asyncio
from unittest.mock import MagicMock, patch

import pytest

from custom_components.vipa_plc import cover as cover_mod
from custom_components.vipa_plc.cover import END_POSITION_OVERRUN, VipaCover

OPEN, CLOSE = "DB12,X23.6", "DB12,X23.7"


def _make_cover(position: int | None) -> tuple[VipaCover, list, list]:
    client = MagicMock()
    writes: list[tuple[str, bool]] = []
    client.write_bool.side_effect = lambda addr, val: writes.append((addr, val))

    hass = MagicMock()

    async def run_job(fn, *args):
        return fn(*args)

    hass.async_add_executor_job.side_effect = run_job
    tasks: list = []
    hass.async_create_task.side_effect = lambda coro: tasks.append(coro) or MagicMock(done=lambda: True)

    entry = MagicMock(entry_id="e1", title="PLC")
    cfg = {
        "id": "c1", "entity_name": "Rollo", "address_open": OPEN, "address_close": CLOSE,
        "hold_mode": True, "travel_time_down": 18.0, "travel_time_up": 19.0,
    }
    c = VipaCover(client, entry, cfg)
    c.hass = hass
    c.async_write_ha_state = MagicMock()
    c._current_position = position
    return c, writes, tasks


async def _run(c: VipaCover, tasks: list, call) -> float:
    """Execute the command and its travel task; return the total hold time."""
    slept: list[float] = []

    async def fake_sleep(s):
        slept.append(s)

    with patch.object(cover_mod.asyncio, "sleep", fake_sleep):
        await call()
        for t in tasks:
            await t
    return sum(slept)


@pytest.mark.parametrize("start", [20, 50])
def test_open_from_intermediate_holds_longer_than_computed(start):
    c, writes, tasks = _make_cover(start)
    held = asyncio.run(_run(c, tasks, c.async_open_cover))
    expected = 19.0 * ((100 - start) / 100 + END_POSITION_OVERRUN)
    assert held == pytest.approx(expected)
    assert c.current_cover_position == 100
    assert writes[-2:] == [(OPEN, False), (CLOSE, False)]  # bits released


def test_open_when_already_open_runs_full_travel_and_releases():
    c, writes, tasks = _make_cover(100)
    held = asyncio.run(_run(c, tasks, c.async_open_cover))
    assert held == pytest.approx(19.0 * (1 + END_POSITION_OVERRUN))
    assert writes[-1] == (CLOSE, False) and (OPEN, False) in writes[-2:]


def test_intermediate_target_has_no_overrun():
    c, writes, tasks = _make_cover(100)
    held = asyncio.run(_run(c, tasks, lambda: c.async_set_cover_position(position=20)))
    assert held == pytest.approx(18.0 * 0.8)
    assert c.current_cover_position == 20
    assert writes[-2:] == [(OPEN, False), (CLOSE, False)]
