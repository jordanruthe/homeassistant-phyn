"""Unit tests for coordinator AuthenticationError verification and logging (issue #75).

Verifies that:
- When a poll raises AuthenticationError, the coordinator logs the underlying
  error at WARNING and attempts a fresh SRP login (allow_refresh=False).
- If fresh SRP succeeds, the failure is treated as a transient RequestError so
  polling continues instead of triggering a false Reconfigure prompt.
- If fresh SRP fails with RequestError (Cognito unreachable), it is likewise
  treated as transient.
- If fresh SRP fails with AuthenticationError (genuinely bad credentials),
  ConfigEntryAuthFailed is raised immediately without incrementing the state
  failure counter.
- Alert endpoints (get_active_summary / get_latest) route AuthenticationError
  through the same handler instead of leaking raw AuthenticationError.
"""
from __future__ import annotations

import inspect
import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

pytest.importorskip("homeassistant", reason="homeassistant package required")
pytest.importorskip("aiophyn", reason="aiophyn package required")

from aiophyn.api import API
from aiophyn.errors import AuthenticationError, RequestError
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import UpdateFailed

from custom_components.phyn.update_coordinator import (
    STATE_FETCH_FAILURE_THRESHOLD,
    PhynDataUpdateCoordinator,
)


def _make_coordinator(device_mock=None, *, auth_side_effect=None):
    """Build a minimal coordinator with an async_authenticate mock."""
    hass = MagicMock()
    hass.async_create_task = MagicMock()

    api_client = MagicMock()
    api_client.alert.get_active_summary = AsyncMock(return_value={})
    api_client.alert.get_latest = AsyncMock(return_value=[])
    api_client.async_authenticate = AsyncMock(side_effect=auth_side_effect)
    api_client.username = "test@example.com"
    api_client.mqtt.topics = []
    api_client.mqtt.is_connected = MagicMock(return_value=True)

    config_entry = MagicMock()
    config_entry.entry_id = "test-entry"

    with patch.object(
        PhynDataUpdateCoordinator.__bases__[0], "__init__", return_value=None
    ):
        coordinator = PhynDataUpdateCoordinator.__new__(PhynDataUpdateCoordinator)
        coordinator.hass = hass
        coordinator.api_client = api_client
        coordinator.config_entry = config_entry
        coordinator._devices = []
        coordinator._alert_active_summary = {}
        coordinator._alert_latest_by_home = {}
        coordinator._alert_initial_fetch_done = False
        coordinator._mqtt_down_cycles = 0
        coordinator._reload_in_progress = False
        coordinator._state_fetch_failures = 0
        coordinator._state_fetch_succeeded = True
        coordinator.logger = MagicMock()
        coordinator.name = "test-coordinator"
        coordinator.update_interval = None
        coordinator._listeners = {}
        coordinator._unsub_refresh = None

    if device_mock is not None:
        coordinator._devices = [device_mock]

    return coordinator


def _device(exc=None, *, alert_types=None):
    device = MagicMock()
    device.home_id = "home1"
    device.ALERT_EVENT_TYPES = list(alert_types or [])
    if exc is not None:
        device.async_update_data = AsyncMock(side_effect=exc)
    else:
        device.async_update_data = AsyncMock(return_value=None)
    return device


class TestCoordinatorAuthRecovery:
    def test_real_aiophyn_async_authenticate_is_detected_as_coroutine(self):
        """Guard that inspect.iscoroutinefunction recognizes a real aiophyn API method."""
        api = API.__new__(API)
        assert inspect.iscoroutinefunction(api.async_authenticate)

    @pytest.mark.asyncio
    async def test_device_auth_error_recovered_when_fresh_srp_succeeds(self):
        """Transient API 401/403 where fresh SRP succeeds must not trigger reauth."""
        coord = _make_coordinator(
            _device(AuthenticationError("Unauthorized requesting https://api.phyn.com/x")),
            auth_side_effect=None,
        )

        with patch("custom_components.phyn.update_coordinator.LOGGER") as mock_logger:
            await coord._async_update_data()

        coord.api_client.async_authenticate.assert_awaited_once_with(allow_refresh=False)
        assert coord._state_fetch_failures == 1
        assert any(
            "Unauthorized requesting https://api.phyn.com/x" in str(c)
            for c in mock_logger.warning.call_args_list
        )

        # Next poll with fresh token succeeds and resets the transient counter.
        coord._devices = [_device()]
        await coord._async_update_data()
        assert coord._state_fetch_failures == 0

    @pytest.mark.asyncio
    async def test_device_auth_error_raises_config_entry_auth_failed_when_srp_fails(self):
        """If fresh SRP also fails with AuthenticationError, raise ConfigEntryAuthFailed."""
        coord = _make_coordinator(
            _device(AuthenticationError("Unauthorized requesting https://api.phyn.com/x")),
            auth_side_effect=AuthenticationError("Unable to authenticate with Phyn"),
        )

        with patch("custom_components.phyn.update_coordinator.LOGGER") as mock_logger:
            with pytest.raises(ConfigEntryAuthFailed):
                await coord._async_update_data()

        coord.api_client.async_authenticate.assert_awaited_once_with(allow_refresh=False)
        assert coord._state_fetch_failures == 0
        warning_text = " ".join(str(c) for c in mock_logger.warning.call_args_list)
        assert "Unauthorized requesting https://api.phyn.com/x" in warning_text
        assert "Unable to authenticate with Phyn" in warning_text

    @pytest.mark.asyncio
    async def test_device_auth_error_treated_as_transient_when_cognito_unreachable(self):
        """A RequestError while verifying credentials must not trigger false reauth."""
        coord = _make_coordinator(
            _device(AuthenticationError("Unauthorized")),
            auth_side_effect=RequestError("Could not reach Cognito"),
        )

        await coord._async_update_data()

        coord.api_client.async_authenticate.assert_awaited_once_with(allow_refresh=False)
        assert coord._state_fetch_failures == 1

    @pytest.mark.asyncio
    async def test_persistent_api_auth_error_with_valid_srp_raises_update_failed(self):
        """Repeated transient API 401/403 while SRP succeeds hits UpdateFailed, not reauth."""
        coord = _make_coordinator(
            _device(AuthenticationError("Unauthorized")),
            auth_side_effect=None,
        )

        for _ in range(STATE_FETCH_FAILURE_THRESHOLD - 1):
            await coord._async_update_data()

        with pytest.raises(UpdateFailed):
            await coord._async_update_data()

    @pytest.mark.asyncio
    async def test_alert_summary_auth_error_triggers_reauth_when_srp_fails(self):
        """get_active_summary AuthenticationError must not leak raw AuthenticationError."""
        dev = _device(alert_types=["leak"])
        coord = _make_coordinator(
            dev,
            auth_side_effect=AuthenticationError("bad password"),
        )
        coord.api_client.alert.get_active_summary = AsyncMock(
            side_effect=AuthenticationError("Unauthorized summary")
        )

        with pytest.raises(ConfigEntryAuthFailed):
            await coord._async_update_data()

        coord.api_client.async_authenticate.assert_awaited_once_with(allow_refresh=False)
        dev.async_update_data.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_alert_summary_auth_error_treated_as_transient_when_srp_succeeds(self):
        """Transient auth error on get_active_summary skips rest of poll and preserves seed flag."""
        dev = _device(alert_types=["leak"])
        coord = _make_coordinator(dev, auth_side_effect=None)
        coord.api_client.alert.get_active_summary = AsyncMock(
            side_effect=AuthenticationError("Unauthorized summary")
        )

        await coord._async_update_data()

        assert coord._state_fetch_failures == 1
        assert coord._alert_initial_fetch_done is False
        coord.api_client.alert.get_latest.assert_not_awaited()
        dev.async_update_data.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_alert_latest_auth_error_triggers_reauth_when_srp_fails(self):
        """get_latest AuthenticationError must route through _async_handle_auth_error."""
        dev = _device(alert_types=["leak"])
        coord = _make_coordinator(
            dev,
            auth_side_effect=AuthenticationError("bad password"),
        )
        coord.api_client.alert.get_latest = AsyncMock(
            side_effect=AuthenticationError("Unauthorized latest")
        )

        with pytest.raises(ConfigEntryAuthFailed):
            await coord._async_update_data()

        coord.api_client.async_authenticate.assert_awaited_once_with(allow_refresh=False)
        dev.async_update_data.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_alert_latest_auth_error_treated_as_transient_when_srp_succeeds(self):
        """Transient auth error on get_latest preserves initial-fetch flag and skips devices."""
        dev = _device(alert_types=["leak"])
        coord = _make_coordinator(dev, auth_side_effect=None)
        coord.api_client.alert.get_latest = AsyncMock(
            side_effect=AuthenticationError("Unauthorized latest")
        )

        await coord._async_update_data()

        assert coord._state_fetch_failures == 1
        assert coord._alert_initial_fetch_done is False
        dev.async_update_data.assert_not_awaited()
