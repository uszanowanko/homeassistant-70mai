"""Login deviceType option and the session-slot diagnostic."""
from __future__ import annotations

from unittest.mock import patch

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType

import client70mai.client as client70mai_client

from custom_components.mai70.const import CONF_LOGIN_CHANNEL, CONF_LOGIN_DEVICE_TYPE

from .conftest import FakeMaiClient, setup_integration


@pytest.fixture(autouse=True)
def restore_channel():
    original = client70mai_client.CHANNEL_ID
    yield
    client70mai_client.CHANNEL_ID = original


async def test_default_login_uses_android_device_type(
    hass: HomeAssistant, fake_client: FakeMaiClient, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("INFO")
    await setup_integration(hass, fake_client)
    assert fake_client.login_device_types == [3]
    assert "deviceType=3, channel=3001013: this session is in userToken " in caplog.text
    assert "token\"" not in caplog.text


async def test_option_sets_login_device_type(
    hass: HomeAssistant, fake_client: FakeMaiClient, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("INFO")
    fake_client.token_field = "userToken2"
    await setup_integration(hass, fake_client, {CONF_LOGIN_DEVICE_TYPE: 2})
    assert fake_client.login_device_types == [2]
    assert "deviceType=2, channel=3001013: this session is in userToken2 " in caplog.text


async def test_user_info_failure_does_not_break_setup(
    hass: HomeAssistant, fake_client: FakeMaiClient
) -> None:
    fake_client.token_field = None
    await setup_integration(hass, fake_client)
    assert hass.states.get("device_tracker.car") is not None


async def test_options_flow_changes_type_and_logs_in_again(
    hass: HomeAssistant, fake_client: FakeMaiClient
) -> None:
    entry = await setup_integration(hass, fake_client)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] is FlowResultType.FORM
    with patch("custom_components.mai70.MaiClient", return_value=fake_client):
        fake_client.token = None
        result = await hass.config_entries.options.async_configure(
            result["flow_id"],
            {CONF_LOGIN_DEVICE_TYPE: "1", CONF_LOGIN_CHANNEL: "2001003"},
        )
        await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options == {CONF_LOGIN_DEVICE_TYPE: 1, CONF_LOGIN_CHANNEL: 2001003}
    assert client70mai_client.CHANNEL_ID == 2001003
    assert fake_client.login_device_types == [3, 1]


async def test_option_sets_login_channel(
    hass: HomeAssistant, fake_client: FakeMaiClient, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("INFO")
    await setup_integration(
        hass, fake_client, {CONF_LOGIN_DEVICE_TYPE: 2, CONF_LOGIN_CHANNEL: 2001003}
    )
    assert client70mai_client.CHANNEL_ID == 2001003
    assert "deviceType=2, channel=2001003: this session is in userToken " in caplog.text
