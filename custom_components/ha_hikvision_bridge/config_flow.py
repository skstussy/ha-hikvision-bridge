from __future__ import annotations

import asyncio
import xml.etree.ElementTree as ET

import voluptuous as vol
from aiohttp import ClientError
from homeassistant import config_entries
from homeassistant.core import callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .const import (
    CONF_CHANNEL_ZERO,
    CONF_FULLSCREEN_HD,
    CONF_DEBUG_CATEGORIES,
    CONF_DEBUG_ENABLED,
    CONF_HOST,
    CONF_PASSWORD,
    CONF_PLAYBACK_CLOCK,
    CONF_PORT,
    CONF_PTZ_CONTROL_PATH,
    CONF_USE_HTTPS,
    CONF_USERNAME,
    CONF_VERIFY_SSL,
    DEFAULT_DEBUG_CATEGORIES,
    DEFAULT_PORT_HTTP,
    DEFAULT_PORT_HTTPS,
    DEFAULT_USE_HTTPS,
    DEFAULT_VERIFY_SSL,
    DOMAIN,
)
from .digest import DigestAuth
from .helpers import registered_recorder_serial, safe_find_text, url_host


def _normalize_categories(raw_value) -> list[str]:
    if isinstance(raw_value, str):
        values = [item.strip().lower() for item in raw_value.split(",")]
    elif isinstance(raw_value, (list, tuple, set)):
        values = [str(item).strip().lower() for item in raw_value]
    else:
        values = []
    return [item for item in values if item]


def _build_connection_schema(defaults: dict | None = None) -> vol.Schema:
    defaults = defaults or {}
    use_https_default = defaults.get(CONF_USE_HTTPS, DEFAULT_USE_HTTPS)
    default_port = defaults.get(
        CONF_PORT,
        DEFAULT_PORT_HTTPS if use_https_default else DEFAULT_PORT_HTTP,
    )
    schema_dict = {
        vol.Required(CONF_HOST, default=defaults.get(CONF_HOST, "")): str,
        vol.Required(CONF_PORT, default=default_port): vol.All(int, vol.Range(min=1, max=65535)),
        vol.Required(CONF_USERNAME, default=defaults.get(CONF_USERNAME, "")): str,
        vol.Required(CONF_PASSWORD, default=defaults.get(CONF_PASSWORD, "")): str,
        vol.Optional(CONF_USE_HTTPS, default=use_https_default): bool,
        vol.Optional(
            CONF_VERIFY_SSL,
            default=defaults.get(CONF_VERIFY_SSL, DEFAULT_VERIFY_SSL),
        ): bool,
    }
    return vol.Schema(schema_dict)


class HikvisionFlow(config_entries.ConfigFlow, domain=DOMAIN):
    VERSION = 1

    @staticmethod
    @callback
    def async_get_options_flow(config_entry):
        return HikvisionOptionsFlow()

    async def async_step_user(self, user_input=None):
        errors = {}
        if user_input is not None:
            serial = await self._test_connection(user_input)
            if serial:
                if any(e.data.get("recorder_serial") == serial for e in self._async_current_entries()):
                    return self.async_abort(reason="already_configured")
                await self.async_set_unique_id(
                    f"{url_host(user_input[CONF_HOST]).lower()}:{user_input[CONF_PORT]}"
                )
                self._abort_if_unique_id_configured()
                connection_data = {
                    "recorder_serial": serial,
                    CONF_HOST: user_input[CONF_HOST],
                    CONF_PORT: user_input[CONF_PORT],
                    CONF_USERNAME: user_input[CONF_USERNAME],
                    CONF_PASSWORD: user_input[CONF_PASSWORD],
                    CONF_USE_HTTPS: user_input[CONF_USE_HTTPS],
                    CONF_VERIFY_SSL: user_input[CONF_VERIFY_SSL],
                }
                return self.async_create_entry(
                    title=f"Hikvision DVR ({user_input[CONF_HOST]})",
                    data=connection_data,
                    options={},
                )
            errors["base"] = "cannot_connect"

        return self.async_show_form(
            step_id="user",
            data_schema=_build_connection_schema(user_input or {}),
            errors=errors,
        )

    def _registered_serial(self, entry):
        devices = dr.async_entries_for_config_entry(dr.async_get(self.hass), entry.entry_id)
        return registered_recorder_serial(devices, entry)

    async def async_step_reconfigure(self, user_input=None):
        entry = self._get_reconfigure_entry()
        errors = {}

        if user_input is not None:
            connection_input = {
                CONF_HOST: user_input[CONF_HOST],
                CONF_PORT: user_input[CONF_PORT],
                CONF_USERNAME: user_input[CONF_USERNAME],
                CONF_PASSWORD: user_input[CONF_PASSWORD],
                CONF_USE_HTTPS: user_input[CONF_USE_HTTPS],
                CONF_VERIFY_SSL: user_input[CONF_VERIFY_SSL],
            }
            serial = await self._test_connection(connection_input)
            if serial:
                active = self.hass.data.get(DOMAIN, {}).get(entry.entry_id)
                previous = entry.data.get("recorder_serial")
                if not previous and active and active.data:
                    previous = active.data.get("nvr", {}).get("serial_number")
                if not previous:
                    try:
                        previous = self._registered_serial(entry)
                    except ValueError:
                        return self.async_abort(reason="wrong_recorder")
                if not previous:
                    old = _build_connection_schema(dict(entry.data))({})
                    # Querying the candidate twice is not independent evidence.
                    if url_host(old[CONF_HOST]).lower() != url_host(connection_input[CONF_HOST]).lower():
                        previous = await self._test_connection(old)
                if not previous:
                    # Ask for independent evidence without revealing the new device's serial.
                    previous = user_input.get("recorder_serial", "").strip()
                    if not previous:
                        return self.async_show_form(
                            step_id="reconfigure",
                            data_schema=_build_connection_schema(connection_input).extend(
                                {vol.Required("recorder_serial"): str}
                            ),
                            errors={"base": "identity_unverified"},
                        )
                if serial != previous:
                    return self.async_abort(reason="wrong_recorder")
                uid = f"{url_host(connection_input[CONF_HOST]).lower()}:{connection_input[CONF_PORT]}"
                if any(
                    e.entry_id != entry.entry_id
                    and (e.unique_id == uid or e.data.get("recorder_serial") == serial)
                    for e in self._async_current_entries()
                ):
                    return self.async_abort(reason="already_configured")
                connection_input["recorder_serial"] = serial
                self.hass.config_entries.async_update_entry(
                    entry,
                    data=connection_input,
                    unique_id=uid,
                    options={
                        key: value for key, value in entry.options.items() if key != CONF_PTZ_CONTROL_PATH
                    },
                    title=f"Hikvision DVR ({user_input[CONF_HOST]})",
                )
                try:
                    loaded = await self.hass.config_entries.async_reload(entry.entry_id)
                except Exception:
                    return self.async_abort(reason="reload_failed")
                if not loaded:
                    return self.async_abort(reason="reload_failed")
                return self.async_abort(reason="reconfigure_successful")
            errors["base"] = "cannot_connect"
        defaults = dict(entry.data)
        return self.async_show_form(
            step_id="reconfigure",
            data_schema=_build_connection_schema(defaults),
            errors=errors,
        )

    async def _test_connection(self, data):
        session = async_get_clientsession(self.hass)
        digest = DigestAuth(data[CONF_USERNAME], data[CONF_PASSWORD])
        scheme = "https" if data[CONF_USE_HTTPS] else "http"
        path = "/ISAPI/System/deviceInfo?JumpChildDev=true"
        url = f"{scheme}://{url_host(data[CONF_HOST])}:{data[CONF_PORT]}{path}"
        headers = {"Content-Type": "application/xml"}

        try:
            async with asyncio.timeout(15):
                for attempt in range(2):
                    async with session.get(
                        url, headers=headers, ssl=data[CONF_VERIFY_SSL], allow_redirects=False
                    ) as response:
                        if response.status == 401 and attempt == 0:
                            digest.parse(response.headers.get("WWW-Authenticate", ""))
                            headers["Authorization"] = digest.build("GET", path)
                            continue
                        if response.status != 200 or "Authorization" not in headers:
                            return None
                        xml = ET.fromstring(await response.read())
                        if xml.tag.split("}")[-1] != "DeviceInfo":
                            return None
                        return safe_find_text(xml, "serialNumber")
        except (ClientError, TimeoutError, ValueError, ET.ParseError):
            return None
        return None


class HikvisionOptionsFlow(config_entries.OptionsFlowWithReload):
    async def async_step_init(self, user_input=None):
        if user_input is not None:
            categories = _normalize_categories(user_input.get(CONF_DEBUG_CATEGORIES, ""))
            return self.async_create_entry(
                title="",
                data={
                    **self.config_entry.options,
                    **{
                        field: user_input.get(field, self.config_entry.options.get(field, "")).strip()
                        for field in ("ffmpeg_path", "model_source", "classifier_model_source")
                    },
                    CONF_CHANNEL_ZERO: bool(user_input.get(CONF_CHANNEL_ZERO, False)),
                    CONF_FULLSCREEN_HD: bool(user_input.get(CONF_FULLSCREEN_HD, self.config_entry.options.get(CONF_FULLSCREEN_HD, False))),
                    CONF_PLAYBACK_CLOCK: user_input.get(
                        CONF_PLAYBACK_CLOCK, self.config_entry.options.get(CONF_PLAYBACK_CLOCK, "auto")
                    ),
                    CONF_DEBUG_ENABLED: bool(user_input.get(CONF_DEBUG_ENABLED, False)),
                    CONF_DEBUG_CATEGORIES: categories,
                },
            )

        current_categories = _normalize_categories(
            self.config_entry.options.get(CONF_DEBUG_CATEGORIES, list(DEFAULT_DEBUG_CATEGORIES))
        ) or list(DEFAULT_DEBUG_CATEGORIES)
        schema = vol.Schema(
            {
                **{
                    vol.Optional(field, default=self.config_entry.options.get(field, "")): str
                    for field in ("ffmpeg_path", "model_source", "classifier_model_source")
                },
                vol.Optional(
                    CONF_PLAYBACK_CLOCK, default=self.config_entry.options.get(CONF_PLAYBACK_CLOCK, "auto")
                ): vol.In({"auto": "Automatic", "local": "Recorder local time (Home Assistant zone)", "utc": "UTC"}),
                vol.Optional(
                    CONF_CHANNEL_ZERO,
                    default=self.config_entry.options.get(CONF_CHANNEL_ZERO, False),
                ): bool,
                vol.Optional(
                    CONF_FULLSCREEN_HD,
                    default=self.config_entry.options.get(CONF_FULLSCREEN_HD, False),
                ): bool,
                vol.Optional(
                    CONF_DEBUG_ENABLED,
                    default=self.config_entry.options.get(CONF_DEBUG_ENABLED, False),
                ): bool,
                vol.Optional(
                    CONF_DEBUG_CATEGORIES,
                    default=", ".join(current_categories),
                ): str,
            }
        )
        return self.async_show_form(step_id="init", data_schema=schema)
