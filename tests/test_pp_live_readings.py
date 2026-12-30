"""Unit tests for PhynPlusDevice.current_psi and .temperature.

The REST get_state() payload has no live reading ("v") for these, only a
summary ("mean", "min", "max", ...) that can be hours old. It must not be
reported as the current value.
"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

pytest.importorskip("homeassistant", reason="homeassistant package required")
pytest.importorskip("aiophyn", reason="aiophyn package required")

from custom_components.phyn.devices.pp import PhynPlusDevice
from custom_components.phyn.entities.base import PhynPressureSensor, PhynTemperatureSensor

REST_STATE = {
    "pressure": {"max": 71.67, "mean": 62.705, "min": 45.46, "ts": 1},
    "temperature": {"max": 65.04, "mean": 60.55, "min": 56.96, "ts": 1},
}
REALTIME = {"sensor_data": {"pressure": {"v": 49.123}, "temperature": {"v": 60.017}}}


def _make_device() -> PhynPlusDevice:
    coordinator = MagicMock()
    coordinator._alert_active_summary = {}
    coordinator._alert_latest_by_home = {}
    device = PhynPlusDevice(coordinator, "home1", "device1", "PP2")
    device.entities = []
    return device


def _sensor_values(device):
    return (
        PhynPressureSensor(device, "pressure", "Pressure").native_value,
        PhynTemperatureSensor(device, "temperature", "Temperature").native_value,
    )


def test_no_state_is_unknown():
    assert _sensor_values(_make_device()) == (None, None)


def test_rest_summary_is_unknown():
    device = _make_device()
    device._device_state.update(REST_STATE)
    assert _sensor_values(device) == (None, None)


def test_realtime_reading_then_rest_refresh():
    device = _make_device()
    device._device_state.update(REST_STATE)
    asyncio.run(device.on_device_update("device1", REALTIME))
    assert (device.current_psi, device.temperature) == (49.12, 60.02)
    assert _sensor_values(device) == (49.1, 60.0)

    device._device_state.update(REST_STATE)
    assert _sensor_values(device) == (None, None)
