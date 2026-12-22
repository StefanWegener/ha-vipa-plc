"""Tests for the immediate state feedback in switch.py."""
import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.exceptions import HomeAssistantError

from custom_components.vipa_plc import switch as switch_mod
from custom_components.vipa_plc.plc_client import PLCCommunicationError
from custom_components.vipa_plc.switch import VipaSwitch

ON, OFF, STATE = "DB12,X6.0", "DB12,X6.1", "DB2,X5.0"


@pytest.fixture()
def timer():
    with patch.object(switch_mod, "async_call_later") as later:
        yield later


def _make(plc_state: bool | None = False, feedback: bool = True):
    """Switch with a simulated PLC; plc['state'] is what the next refresh returns."""
    plc = {"state": plc_state, "follows": True, "pulses": [], "active": 0, "overlap": False}
    coordinator = MagicMock(data={STATE: plc_state})

    async def refresh():
        coordinator.data = {STATE: plc["state"]}

    coordinator.async_refresh = AsyncMock(side_effect=refresh)
    hass = MagicMock()

    async def job(fn, *args):
        plc["active"] += 1
        plc["overlap"] |= plc["active"] > 1
        await asyncio.sleep(0)
        plc["active"] -= 1
        return fn(*args)

    hass.async_add_executor_job.side_effect = job
    client = MagicMock()

    def pulse(address, _duration):
        plc["pulses"].append(address)
        if plc["follows"]:
            plc["state"] = address == ON

    client.pulse_bool.side_effect = pulse
    cfg = {"id": "s1", "entity_name": "Licht", "address_on": ON, "address_off": OFF}
    if feedback:
        cfg["address_state"] = STATE
    s = VipaSwitch(coordinator, client, MagicMock(entry_id="e1", title="PLC"), cfg)
    s.hass = hass
    written: list = []
    s.async_write_ha_state = lambda: written.append(s.is_on)
    return s, plc, client, written


def test_state_is_shown_before_the_pulse_ends(timer) -> None:
    s, plc, client, written = _make()
    client.pulse_bool.side_effect = lambda *_: (written.append("pulse"), plc.update(state=True))
    asyncio.run(s.async_turn_on())
    assert written[:2] == [True, "pulse"]
    assert s.is_on is True and s._pending is None
    timer.return_value.assert_called_once()  # timeout cancelled after confirmation
    s.coordinator.async_request_refresh.assert_not_called()


def test_old_poll_during_pulse_does_not_flip_back(timer) -> None:
    s, _, client, written = _make()
    client.pulse_bool.side_effect = lambda *_: s._handle_coordinator_update()
    asyncio.run(s.async_turn_on())
    assert False not in written


def test_real_state_returns_when_plc_never_confirms(timer) -> None:
    s, plc, _, _ = _make()
    plc["follows"] = False
    asyncio.run(s.async_turn_on())
    assert s.is_on is True
    timer.call_args.args[2](None)
    assert s.is_on is False


def test_failed_write_restores_state(timer) -> None:
    s, _, client, _ = _make()
    client.pulse_bool.side_effect = PLCCommunicationError("weg")
    with pytest.raises(HomeAssistantError):
        asyncio.run(s.async_turn_on())
    assert s.is_on is False


def test_quick_on_off_ends_off_without_overlap(timer) -> None:
    s, plc, _, _ = _make()

    async def both():
        await asyncio.gather(s.async_turn_on(), s.async_turn_off())

    asyncio.run(both())
    assert plc["pulses"] == [ON, OFF] and not plc["overlap"]
    assert s.is_on is False and s._pending is None


def test_without_feedback_address(timer) -> None:
    s, _, _, _ = _make(feedback=False)
    asyncio.run(s.async_turn_on())
    assert s.is_on is True
    asyncio.run(s.async_turn_off())
    assert s.is_on is False
    s.coordinator.async_refresh.assert_not_called()
