"""Unit tests for concurrent device refreshes in the coordinator."""
from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

pytest.importorskip("homeassistant", reason="homeassistant package required")
pytest.importorskip("aiophyn", reason="aiophyn package required")

from aiophyn.errors import AuthenticationError, RequestError

from custom_components.phyn import update_coordinator
from custom_components.phyn.update_coordinator import (
    MAX_CONCURRENT_DEVICE_UPDATES,
    PhynDataUpdateCoordinator,
)


def _make_coordinator(devices):
    """Build a coordinator without running DataUpdateCoordinator.__init__."""
    api_client = MagicMock()
    api_client.username = "test@example.com"
    api_client.alert.get_active_summary = AsyncMock(return_value={})
    api_client.alert.get_latest = AsyncMock(return_value=[])
    api_client.mqtt.topics = []
    with patch.object(
        PhynDataUpdateCoordinator.__bases__[0], "__init__", return_value=None
    ):
        coordinator = PhynDataUpdateCoordinator(MagicMock(), api_client, MagicMock())
    coordinator._devices = devices
    coordinator._state_fetch_succeeded = True
    return coordinator


def _device(update):
    device = MagicMock()
    device.home_id = "home1"
    device.ALERT_EVENT_TYPES = []
    device.async_update_data = AsyncMock(side_effect=update)
    return device


async def test_updates_overlap_up_to_the_limit():
    """Devices refresh in parallel, never more than the limit at once."""
    running = peak = 0

    async def update():
        nonlocal running, peak
        running += 1
        peak = max(peak, running)
        await asyncio.sleep(0.01)
        running -= 1

    devices = [_device(update) for _ in range(MAX_CONCURRENT_DEVICE_UPDATES * 2)]
    await _make_coordinator(devices)._async_update_data()

    assert peak == MAX_CONCURRENT_DEVICE_UPDATES
    for device in devices:
        device.async_update_data.assert_awaited_once()


async def test_one_failure_does_not_stop_other_devices():
    """The other devices still refresh, and the poll counts as one failure."""
    devices = [_device(RequestError("blip")), _device(None), _device(None)]
    coordinator = _make_coordinator(devices)

    await coordinator._async_update_data()

    assert coordinator._state_fetch_failures == 1
    for device in devices:
        device.async_update_data.assert_awaited_once()


async def test_auth_failure_on_every_device_verifies_login_once():
    """An expired session must not cause one login attempt per device."""
    coordinator = _make_coordinator(
        [_device(AuthenticationError("expired")) for _ in range(4)]
    )
    coordinator._async_handle_auth_error = AsyncMock(return_value=RequestError("x"))

    await coordinator._async_update_data()

    coordinator._async_handle_auth_error.assert_awaited_once()


async def test_unexpected_error_still_propagates():
    """Errors the coordinator doesn't handle are raised, as before."""
    coordinator = _make_coordinator([_device(None), _device(ValueError("bug"))])
    with pytest.raises(ValueError, match="bug"):
        await coordinator._async_update_data()


async def test_queueing_does_not_count_towards_timeout(monkeypatch):
    """A device waiting for a slot must not time out before it starts."""
    real_timeout = asyncio.timeout
    monkeypatch.setattr(update_coordinator, "timeout", lambda _: real_timeout(0.2))
    monkeypatch.setattr(update_coordinator, "MAX_CONCURRENT_DEVICE_UPDATES", 1)

    async def update():
        await asyncio.sleep(0.08)

    # Runs for ~0.4s in total, twice the per-device timeout.
    await _make_coordinator([_device(update) for _ in range(5)])._async_update_data()


async def test_cancellation_stops_device_updates():
    """Cancelling the poll cancels the refreshes still in flight."""
    cancelled = 0

    async def update():
        nonlocal cancelled
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            cancelled += 1
            raise

    coordinator = _make_coordinator([_device(update) for _ in range(3)])
    task = asyncio.create_task(coordinator._async_update_data())
    await asyncio.sleep(0.01)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert cancelled == 3
