"""Config flow error handling: rejected credentials vs. connection problems."""
import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

pytest.importorskip("homeassistant", reason="homeassistant package required")
pytest.importorskip("aiophyn", reason="aiophyn package required")

from aiophyn.errors import AuthenticationError, RequestError

from custom_components.phyn import config_flow
from custom_components.phyn.config_flow import ConfigFlow

CREDS = {"username": "test@example.com", "password": "pw"}
HOMES = [{"id": "h1", "name": "Home", "devices": [{"device_id": "d1", "product_code": "PP1"}]}]


@pytest.fixture
def get_api():
    """Patch aiophyn login; by default login and the homes fetch succeed."""
    api = MagicMock()
    api.home.get_homes = AsyncMock(return_value=HOMES)
    with (
        patch.object(config_flow, "async_get_clientsession"),
        patch.object(config_flow, "async_get_api", AsyncMock(return_value=api)) as mock,
    ):
        yield mock


def _flow(source):
    flow = ConfigFlow()
    flow.hass = MagicMock()
    flow.context = {"source": source, "entry_id": "entry1"}
    entry = MagicMock(entry_id="entry1", data={**CREDS, "device_ids": ["d1"]})
    flow.hass.config_entries.async_get_known_entry.return_value = entry
    return flow


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("source", "step"),
    [("user", "async_step_user"), ("reauth", "async_step_reauth_confirm")],
)
@pytest.mark.parametrize(
    ("error", "expected"),
    [(AuthenticationError("bad"), "invalid_auth"), (RequestError("down"), "cannot_connect")],
)
async def test_login_errors(get_api, source, step, error, expected):
    get_api.side_effect = error
    result = await getattr(_flow(source), step)(CREDS)
    assert result["type"] == "form"
    assert result["errors"] == {"base": expected}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("source", "step"),
    [("user", "async_step_user"), ("reauth", "async_step_reauth_confirm")],
)
async def test_homes_fetch_failure_is_cannot_connect(get_api, source, step):
    get_api.return_value.home.get_homes.side_effect = RequestError("down")
    result = await getattr(_flow(source), step)(CREDS)
    assert result["errors"] == {"base": "cannot_connect"}


@pytest.mark.asyncio
async def test_reconfigure_with_rejected_credentials_can_reauth(get_api):
    """The redirect to the login form must also be submittable."""
    flow = _flow("reconfigure")
    get_api.side_effect = AuthenticationError("bad")
    result = await flow.async_step_reconfigure()
    assert result["step_id"] == "reauth_confirm"

    get_api.side_effect = None
    result = await flow.async_step_reauth_confirm(CREDS)
    assert result["type"] == "abort"
    assert result["reason"] == "reconfigure_successful"
    flow.hass.config_entries.async_schedule_reload.assert_called_once_with("entry1")


@pytest.mark.asyncio
async def test_reconfigure_when_offline_aborts(get_api):
    """An outage must not ask the user for a new password."""
    get_api.side_effect = RequestError("down")
    result = await _flow("reconfigure").async_step_reconfigure()
    assert result["type"] == "abort"
    assert result["reason"] == "cannot_connect"
