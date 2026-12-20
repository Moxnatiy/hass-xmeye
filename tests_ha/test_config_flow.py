"""Adding a recorder: both ways in are tried, and the user picks one that works.

No network: the checks and the probe are replaced by what a recorder would
have answered.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest
from custom_components.xmeye.const import CONF_LOGIN_METHOD, DOMAIN
from custom_components.xmeye.xmeyelib import LoginCheck, auth
from homeassistant import config_entries
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import ConfigEntryNotReady
from pytest_homeassistant_custom_component.common import MockConfigEntry

USER_INPUT = {
    "host": "192.0.2.10",
    "username": "admin",
    "password": "secret",
    "port": 34567,
    "rtsp_port": 554,
}
PROBE = {"serial": "sn-1", "model": "NBD8008R-U", "channels": [0], "channel_count": 8}

BOTH = {
    "plain": LoginCheck("plain", True, 100, seconds=0.031),
    "rsa": LoginCheck("rsa", True, 100, seconds=0.084),
}
RSA_ONLY = {
    "plain": LoginCheck("plain", False, 124, "Ret=124: Encryption algorithm error (Login)"),
    "rsa": LoginCheck("rsa", True, 100, seconds=0.084),
}
OLD = {
    "plain": LoginCheck("plain", True, 100, seconds=0.031),
    "rsa": LoginCheck("rsa", False, None, "192.0.2.10 offers no usable RSA key: <b>NONE</b>"),
}
WRONG_PASSWORD = {
    "plain": LoginCheck("plain", False, 203, "Ret=203: Wrong password (Login)"),
    "rsa": LoginCheck("rsa", False, None, "Not tried", skipped=True),
}
REFUSES_BOTH = {
    "plain": LoginCheck("plain", False, 124, "Ret=124"),
    "rsa": LoginCheck("rsa", False, None, "offers no usable RSA key"),
}
UNREACHABLE = {
    "plain": LoginCheck("plain", False, None, "Could not connect"),
    "rsa": LoginCheck("rsa", False, None, "Could not connect"),
}


async def _start(hass: HomeAssistant, checks: dict) -> dict:
    with patch(
        "custom_components.xmeye.config_flow.check_logins", AsyncMock(return_value=checks)
    ):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": config_entries.SOURCE_USER}
        )
        return await hass.config_entries.flow.async_configure(result["flow_id"], USER_INPUT)


async def _choose(hass: HomeAssistant, flow_id: str, method: str, probe: AsyncMock) -> dict:
    with (
        patch("custom_components.xmeye.config_flow._async_probe", probe),
        patch("custom_components.xmeye.async_setup_entry", AsyncMock(return_value=True)),
    ):
        return await hass.config_entries.flow.async_configure(
            flow_id, {CONF_LOGIN_METHOD: method}
        )


def _default(result: dict) -> str:
    field = result["data_schema"].schema
    key = next(k for k in field if str(k) == CONF_LOGIN_METHOD)
    return key.default()


async def test_both_work_both_green_and_encrypted_is_the_default(hass: HomeAssistant) -> None:
    result = await _start(hass, BOTH)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "login"
    placeholders = result["description_placeholders"]
    assert 'alert-type="success"' in placeholders["encrypted_result"]
    assert 'alert-type="success"' in placeholders["plain_result"]
    assert "84 ms" in placeholders["encrypted_result"]
    assert _default(result) == "encrypted"

    probe = AsyncMock(return_value=PROBE)
    done = await _choose(hass, result["flow_id"], "encrypted", probe)
    assert done["type"] is FlowResultType.CREATE_ENTRY
    assert done["data"][CONF_LOGIN_METHOD] == "encrypted"
    assert done["data"]["password"] == "secret"
    # the entry's own probe already logs in the chosen way
    assert probe.await_args.args[0][CONF_LOGIN_METHOD] == "encrypted"


async def test_a_way_that_failed_is_red_and_cannot_be_chosen(hass: HomeAssistant) -> None:
    result = await _start(hass, RSA_ONLY)
    placeholders = result["description_placeholders"]
    assert 'alert-type="error"' in placeholders["plain_result"]
    assert "Ret=124" in placeholders["plain_result"]
    assert 'alert-type="success"' in placeholders["encrypted_result"]

    probe = AsyncMock(return_value=PROBE)
    refused = await _choose(hass, result["flow_id"], "plain", probe)
    assert refused["type"] is FlowResultType.FORM
    assert refused["errors"] == {CONF_LOGIN_METHOD: "login_method_failed"}
    probe.assert_not_awaited()

    done = await _choose(hass, refused["flow_id"], "encrypted", probe)
    assert done["type"] is FlowResultType.CREATE_ENTRY
    assert done["data"][CONF_LOGIN_METHOD] == "encrypted"


async def test_an_old_recorder_defaults_to_plain(hass: HomeAssistant) -> None:
    result = await _start(hass, OLD)
    assert _default(result) == "plain"
    # what the recorder said is shown, never interpreted as markup
    assert "<b>" not in result["description_placeholders"]["encrypted_result"]
    assert "&lt;b&gt;" in result["description_placeholders"]["encrypted_result"]


@pytest.mark.parametrize(
    ("checks", "error"),
    [
        (WRONG_PASSWORD, "invalid_auth"),
        (REFUSES_BOTH, "login_unsupported"),
        (UNREACHABLE, "cannot_connect"),
    ],
)
async def test_when_nothing_works_the_first_step_says_why(
    hass: HomeAssistant, checks: dict, error: str
) -> None:
    result = await _start(hass, checks)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "user"
    assert result["errors"] == {"base": error}


async def test_the_entry_makes_every_connection_use_its_way_in(hass: HomeAssistant) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={**USER_INPUT, CONF_LOGIN_METHOD: "encrypted"},
        unique_id="sn-1",
    )
    entry.add_to_hass(hass)
    seen = {}

    async def create_client(hass, data):
        seen["method"] = auth._preferred.get((data["host"], data["port"]))  # noqa: SLF001
        raise ConfigEntryNotReady("stop here")

    with patch("custom_components.xmeye.async_create_client", create_client):
        await hass.config_entries.async_setup(entry.entry_id)
    assert seen["method"] == "rsa"
    auth.forget(USER_INPUT["host"], USER_INPUT["port"])
