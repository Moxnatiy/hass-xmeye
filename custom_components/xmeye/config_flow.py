"""Config and options flow for the XMeye integration."""

from __future__ import annotations

import logging
from html import escape
from typing import Any

import voluptuous as vol
from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.const import (
    CONF_HOST,
    CONF_PASSWORD,
    CONF_PORT,
    CONF_USERNAME,
)
from homeassistant.core import callback
from homeassistant.helpers.selector import (
    BooleanSelector,
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

from .const import (
    CONF_CHANNELS,
    CONF_DEFAULT_LIVE_STREAM,
    CONF_DEFAULT_PLAYER,
    CONF_ENABLE_PANEL,
    CONF_LOGIN_METHOD,
    CONF_MAX_CONNECTIONS,
    CONF_RTSP_PORT,
    CONF_SCAN_INTERVAL,
    CONF_SNAPSHOT_STREAM,
    CONF_STREAM,
    CONF_USE_RTSP,
    DEFAULT_PORT,
    DEFAULT_RTSP_PORT,
    DEFAULT_SCAN_INTERVAL,
    DEFAULT_USERNAME,
    DOMAIN,
    LOGIN_ENCRYPTED,
    LOGIN_METHODS,
    LOGIN_PLAIN,
    MAX_MAX_CONNECTIONS,
    MAX_SCAN_INTERVAL,
    MIN_MAX_CONNECTIONS,
    MIN_SCAN_INTERVAL,
    PLAYER_NATIVE,
    PLAYER_OPTIONS,
    STREAM_MAIN,
    STREAM_SUB,
)
from .xmeyelib import LoginCheck, LoginFailed, Ret, XmeyeClient, XmeyeError, check_logins

_LOGGER = logging.getLogger(__name__)

STEP_USER_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_HOST): TextSelector(
            TextSelectorConfig(type=TextSelectorType.TEXT, autocomplete="off")
        ),
        vol.Required(CONF_USERNAME, default=DEFAULT_USERNAME): TextSelector(
            TextSelectorConfig(type=TextSelectorType.TEXT, autocomplete="username")
        ),
        vol.Required(CONF_PASSWORD, default=""): TextSelector(
            TextSelectorConfig(type=TextSelectorType.PASSWORD, autocomplete="current-password")
        ),
        vol.Optional(CONF_PORT, default=DEFAULT_PORT): NumberSelector(
            NumberSelectorConfig(min=1, max=65535, mode=NumberSelectorMode.BOX)
        ),
        vol.Optional(CONF_RTSP_PORT, default=DEFAULT_RTSP_PORT): NumberSelector(
            NumberSelectorConfig(min=1, max=65535, mode=NumberSelectorMode.BOX)
        ),
    }
)


async def _async_probe(data: dict[str, Any]) -> dict[str, Any]:
    """Connect and gather what is needed for the title and unique id."""
    client = XmeyeClient(
        data[CONF_HOST],
        username=data[CONF_USERNAME],
        password=data[CONF_PASSWORD],
        port=int(data[CONF_PORT]),
        login_method=LOGIN_METHODS.get(data.get(CONF_LOGIN_METHOD, "")),
    )
    try:
        await client.login()
        info = await client.device_info()
        channels = await client.channel_statuses()
    finally:
        await client.close()
    return {
        "serial": info.serial_number,
        "model": info.hardware,
        "channels": [c.index for c in channels if c.online] or [0],
        "channel_count": info.channels,
    }


def _why_nothing_works(checks: dict[str, LoginCheck]) -> str:
    """The error for the first step when neither way in worked."""
    answered = [c for c in checks.values() if c.ret is not None and not c.skipped]
    # an answer other than "wrong algorithm" is the recorder judging the credentials
    if any(c.ret not in (None, Ret.ALGORITHM_ERROR) for c in answered):
        return "invalid_auth"
    if answered:
        return "login_unsupported"
    return "cannot_connect"


def _check_placeholders(checks: dict[str, LoginCheck]) -> dict[str, str]:
    """What the login step says about each way in: a green or a red box.

    The box is Home Assistant's own ``ha-alert``, which its markdown lets
    through. It comes in as a placeholder because translations may not carry
    HTML; the recorder's words inside it are escaped.
    """
    placeholders = {}
    for name, method in LOGIN_METHODS.items():
        check = checks[method]
        if check.ok:
            # the box's own icon already says whether it worked
            state, text = "success", f"{round(check.seconds * 1000)} ms"
        else:
            state, text = "error", check.error
        placeholders[f"{name}_result"] = (
            f'<ha-alert alert-type="{state}">{escape(text)}</ha-alert>'
        )
    return placeholders


class XmeyeConfigFlow(ConfigFlow, domain=DOMAIN):
    """Adding a recorder."""

    VERSION = 1

    def __init__(self) -> None:
        self._reauth_entry: ConfigEntry | None = None
        self._data: dict[str, Any] = {}
        self._checks: dict[str, LoginCheck] = {}

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Where the recorder is and who logs in; then both ways in are tried."""
        errors: dict[str, str] = {}

        if user_input is not None:
            data = {
                CONF_HOST: user_input[CONF_HOST],
                CONF_USERNAME: user_input[CONF_USERNAME],
                CONF_PASSWORD: user_input[CONF_PASSWORD],
                CONF_PORT: int(user_input.get(CONF_PORT, DEFAULT_PORT)),
                CONF_RTSP_PORT: int(user_input.get(CONF_RTSP_PORT, DEFAULT_RTSP_PORT)),
            }
            try:
                checks = await check_logins(
                    data[CONF_HOST],
                    data[CONF_USERNAME],
                    data[CONF_PASSWORD],
                    port=data[CONF_PORT],
                )
            except Exception:  # noqa: BLE001
                _LOGGER.exception("Unexpected error while trying to log in")
                errors["base"] = "unknown"
            else:
                for check in checks.values():
                    _LOGGER.debug("Login check on %s: %s", data[CONF_HOST], check)
                if any(c.ok for c in checks.values()):
                    self._data = data
                    self._checks = checks
                    return await self.async_step_login()
                errors["base"] = _why_nothing_works(checks)

        return self.async_show_form(
            step_id="user",
            data_schema=self.add_suggested_values_to_schema(
                STEP_USER_SCHEMA, user_input or {}
            ),
            errors=errors,
        )

    async def async_step_login(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Both ways in, as they fared, and the choice between them.

        A way that failed stays on the list, in red with the reason, because
        knowing that the recorder refuses one is worth seeing; it just cannot
        be chosen.
        """
        errors: dict[str, str] = {}
        checks = self._checks

        if user_input is not None:
            choice = user_input[CONF_LOGIN_METHOD]
            if not checks[LOGIN_METHODS[choice]].ok:
                errors[CONF_LOGIN_METHOD] = "login_method_failed"
            else:
                data = {**self._data, CONF_LOGIN_METHOD: choice}
                try:
                    probe = await _async_probe(data)
                except LoginFailed:
                    errors["base"] = "invalid_auth"
                except XmeyeError:
                    errors["base"] = "cannot_connect"
                except Exception:  # noqa: BLE001
                    _LOGGER.exception("Unexpected error while connecting")
                    errors["base"] = "unknown"
                else:
                    # The serial number is steadier than an IP, which DHCP may change.
                    unique = probe["serial"] or f"{data[CONF_HOST]}:{data[CONF_PORT]}"
                    await self.async_set_unique_id(unique)
                    self._abort_if_unique_id_configured(updates=data)
                    return self.async_create_entry(
                        title=probe["model"] or data[CONF_HOST],
                        data=data,
                        options={CONF_CHANNELS: probe["channels"]},
                    )

        # Encrypted when it works: the plain login sends a hash that is as good
        # as the password, readable by anyone on the network.
        default = LOGIN_ENCRYPTED if checks[LOGIN_METHODS[LOGIN_ENCRYPTED]].ok else LOGIN_PLAIN
        schema = vol.Schema(
            {
                vol.Required(CONF_LOGIN_METHOD, default=default): SelectSelector(
                    SelectSelectorConfig(
                        options=list(LOGIN_METHODS),
                        mode=SelectSelectorMode.LIST,
                        translation_key=CONF_LOGIN_METHOD,
                    )
                )
            }
        )
        return self.async_show_form(
            step_id="login",
            data_schema=self.add_suggested_values_to_schema(schema, user_input or {}),
            errors=errors,
            description_placeholders={
                "host": self._data[CONF_HOST],
                **_check_placeholders(checks),
            },
        )

    async def async_step_reauth(
        self, entry_data: dict[str, Any]
    ) -> ConfigFlowResult:
        self._reauth_entry = self.hass.config_entries.async_get_entry(
            self.context["entry_id"]
        )
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Recorder passwords change more often than anything else."""
        errors: dict[str, str] = {}
        entry = self._reauth_entry
        assert entry is not None

        if user_input is not None:
            data = {**entry.data, CONF_PASSWORD: user_input[CONF_PASSWORD]}
            try:
                await _async_probe(data)
            except LoginFailed:
                errors["base"] = "invalid_auth"
            except XmeyeError:
                errors["base"] = "cannot_connect"
            else:
                return self.async_update_reload_and_abort(entry, data=data)

        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_PASSWORD): TextSelector(
                        TextSelectorConfig(type=TextSelectorType.PASSWORD)
                    )
                }
            ),
            errors=errors,
            description_placeholders={"host": entry.data[CONF_HOST]},
        )

    @staticmethod
    @callback
    def async_get_options_flow(entry: ConfigEntry) -> XmeyeOptionsFlow:
        return XmeyeOptionsFlow()


class XmeyeOptionsFlow(OptionsFlow):
    """What to show and how often to poll."""

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        entry = self.config_entry
        coordinator = self.hass.data.get(DOMAIN, {}).get(entry.entry_id)

        if user_input is not None:
            # TCPMaxConn lives on the recorder, not in the entry. Only write it
            # back when it actually changed, and never let a failed write block
            # saving the rest of the options.
            wanted = int(user_input[CONF_MAX_CONNECTIONS])
            if coordinator is not None and wanted != await self._current_max_connections(
                coordinator
            ):
                await self._write_max_connections(coordinator, wanted)
            return self.async_create_entry(
                data={
                    CONF_CHANNELS: [int(c) for c in user_input[CONF_CHANNELS]],
                    CONF_STREAM: user_input[CONF_STREAM],
                    CONF_SNAPSHOT_STREAM: user_input[CONF_SNAPSHOT_STREAM],
                    CONF_DEFAULT_PLAYER: user_input[CONF_DEFAULT_PLAYER],
                    CONF_DEFAULT_LIVE_STREAM: user_input[CONF_DEFAULT_LIVE_STREAM],
                    CONF_SCAN_INTERVAL: int(user_input[CONF_SCAN_INTERVAL]),
                    CONF_USE_RTSP: user_input[CONF_USE_RTSP],
                    CONF_ENABLE_PANEL: user_input[CONF_ENABLE_PANEL],
                    CONF_MAX_CONNECTIONS: wanted,
                }
            )

        channel_options = self._channel_options(coordinator)
        options = entry.options
        current_max = await self._current_max_connections(coordinator)

        schema = vol.Schema(
            {
                vol.Required(
                    CONF_CHANNELS,
                    default=[str(c) for c in options.get(CONF_CHANNELS, [0])],
                ): SelectSelector(
                    SelectSelectorConfig(
                        options=channel_options,
                        multiple=True,
                        mode=SelectSelectorMode.LIST,
                    )
                ),
                vol.Required(
                    CONF_STREAM, default=options.get(CONF_STREAM, STREAM_SUB)
                ): SelectSelector(
                    SelectSelectorConfig(
                        options=[STREAM_MAIN, STREAM_SUB],
                        translation_key="stream",
                    )
                ),
                vol.Required(
                    CONF_SNAPSHOT_STREAM,
                    default=options.get(CONF_SNAPSHOT_STREAM, STREAM_MAIN),
                ): SelectSelector(
                    SelectSelectorConfig(
                        options=[STREAM_MAIN, STREAM_SUB],
                        translation_key="stream",
                    )
                ),
                vol.Required(
                    CONF_DEFAULT_PLAYER,
                    default=options.get(CONF_DEFAULT_PLAYER, PLAYER_NATIVE),
                ): SelectSelector(
                    SelectSelectorConfig(
                        options=PLAYER_OPTIONS,
                        translation_key="player",
                    )
                ),
                vol.Required(
                    CONF_DEFAULT_LIVE_STREAM,
                    default=options.get(CONF_DEFAULT_LIVE_STREAM, STREAM_SUB),
                ): SelectSelector(
                    SelectSelectorConfig(
                        options=[STREAM_MAIN, STREAM_SUB],
                        translation_key="stream",
                    )
                ),
                vol.Required(
                    CONF_SCAN_INTERVAL,
                    default=options.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL),
                ): NumberSelector(
                    NumberSelectorConfig(
                        min=MIN_SCAN_INTERVAL,
                        max=MAX_SCAN_INTERVAL,
                        step=5,
                        unit_of_measurement="s",
                        mode=NumberSelectorMode.SLIDER,
                    )
                ),
                vol.Required(
                    CONF_MAX_CONNECTIONS, default=current_max
                ): NumberSelector(
                    NumberSelectorConfig(
                        min=MIN_MAX_CONNECTIONS,
                        max=MAX_MAX_CONNECTIONS,
                        step=1,
                        mode=NumberSelectorMode.BOX,
                    )
                ),
                vol.Required(
                    CONF_USE_RTSP, default=options.get(CONF_USE_RTSP, True)
                ): BooleanSelector(),
                vol.Required(
                    CONF_ENABLE_PANEL, default=options.get(CONF_ENABLE_PANEL, True)
                ): BooleanSelector(),
            }
        )
        return self.async_show_form(step_id="init", data_schema=schema)

    async def _current_max_connections(self, coordinator: Any) -> int:
        """Read TCPMaxConn from the recorder, falling back to the default."""
        if coordinator is None:
            return 10
        try:
            async with coordinator.lock:
                net = await coordinator.client.get_config("NetWork.NetCommon")
        except XmeyeError as err:
            _LOGGER.debug("Could not read TCPMaxConn: %s", err)
            return 10
        return int(net.get("TCPMaxConn", 10)) if isinstance(net, dict) else 10

    async def _write_max_connections(self, coordinator: Any, value: int) -> None:
        """Write TCPMaxConn back, sending the whole section as the firmware wants."""
        try:
            async with coordinator.lock:
                net = await coordinator.client.get_config("NetWork.NetCommon")
                if not isinstance(net, dict):
                    return
                net["TCPMaxConn"] = value
                await coordinator.client.set_config("NetWork.NetCommon", net)
        except XmeyeError as err:
            # Not fatal: the other options still save, and the user sees the old
            # value next time rather than a broken flow.
            _LOGGER.warning("Could not set TCPMaxConn to %s: %s", value, err)

    @staticmethod
    def _channel_options(coordinator: Any) -> list[SelectOptionDict]:
        """List the channels, marking their connection state."""
        if coordinator is None or not coordinator.data:
            return [SelectOptionDict(value="0", label="Channel 1")]

        options: list[SelectOptionDict] = []
        for channel in coordinator.data.channels:
            if not channel.configured:
                continue
            name = coordinator.data.channel_name(channel.index)
            mark = "" if channel.online else " (offline)"
            options.append(
                SelectOptionDict(
                    value=str(channel.index), label=f"{channel.index + 1}. {name}{mark}"
                )
            )
        return options or [SelectOptionDict(value="0", label="Channel 1")]
