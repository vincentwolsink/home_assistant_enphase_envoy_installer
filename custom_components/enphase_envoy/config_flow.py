"""Config flow for Enphase Envoy integration."""

from __future__ import annotations

import contextlib
import logging
from typing import Any

import httpx
import voluptuous as vol
from homeassistant.components import zeroconf
from homeassistant.config_entries import ConfigEntry, ConfigFlow, OptionsFlowWithReload
from homeassistant.const import (
    CONF_HOST,
    CONF_NAME,
    CONF_PASSWORD,
    CONF_TOKEN,
    CONF_USERNAME,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.data_entry_flow import FlowResult, section
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.storage import Store
from homeassistant.util.network import is_ipv4_address, is_ipv6_address

from .const import (
    CONF_SERIAL,
    CONF_TOKEN_SOURCE,
    DEFAULT_GETDATA_TIMEOUT,
    DEFAULT_REALTIME_UPDATE_THROTTLE,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    ENABLE_ADDITIONAL_METRICS,
    STORAGE_KEY,
    STORAGE_VERSION,
)
from .envoy_endpoints import ENVOY_ENDPOINTS
from .envoy_reader import EnlightenError, EnvoyError, EnvoyReader, ManualTokenError

_LOGGER = logging.getLogger(__name__)

ENVOY = "Envoy"
ADVANCED_OPTIONS = "advanced_options"
REACHABILITY_TIMEOUT = 3
TOKEN_SOURCES = ["entrez", "enlighten", "manual"]


async def _async_check_host_is_envoy(
    hass: HomeAssistant, host: str, expected_serial: str
) -> bool:
    """Check if host is reachable and is the expected Envoy by verifying its serial."""
    try:
        async with httpx.AsyncClient(
            verify=False, timeout=REACHABILITY_TIMEOUT
        ) as client:
            response = await client.get(f"https://{host}/info.xml")
            if response.status_code >= 500:
                return False
            if "<sn>" in response.text:
                serial = response.text.split("<sn>")[1].split("</sn>")[0]
                return serial == expected_serial
            return False
    except httpx.HTTPError:
        return False


async def validate_input(hass: HomeAssistant, data: dict[str, Any]) -> EnvoyReader:
    """Validate the user input allows us to connect."""
    envoy_reader = EnvoyReader(
        data[CONF_HOST],
        enlighten_user=data.get(CONF_USERNAME),
        enlighten_pass=data.get(CONF_PASSWORD),
        inverters=False,
        enlighten_serial_num=data[CONF_SERIAL],
        token_source=data[ADVANCED_OPTIONS][CONF_TOKEN_SOURCE],
        manual_token=data[ADVANCED_OPTIONS].get(CONF_TOKEN),
    )

    try:
        await envoy_reader.get_data()
    except ManualTokenError as err:
        raise InvalidToken from err
    except EnlightenError as err:
        raise InvalidAuth from err
    except (EnvoyError, httpx.ConnectError) as err:
        raise CannotConnect from err

    return envoy_reader


class ConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle a config flow for Enphase Envoy."""

    VERSION = 1

    def __init__(self):
        """Initialize an envoy flow."""
        self.ip_address = None
        self._current_entry = None

    @callback
    def _async_generate_schema(self):
        """Generate schema."""
        schema = {}
        default_data = {}

        if self.ip_address:
            default_data[CONF_HOST] = self.ip_address
        if self._current_entry:
            default_data[CONF_HOST] = self._current_entry.data.get(CONF_HOST)
            default_data[CONF_SERIAL] = self._current_entry.data.get(CONF_SERIAL)
            default_data[CONF_USERNAME] = self._current_entry.data.get(CONF_USERNAME)
            default_data[CONF_PASSWORD] = self._current_entry.data.get(CONF_PASSWORD)
            default_data[CONF_TOKEN_SOURCE] = self._current_entry.data.get(
                CONF_TOKEN_SOURCE
            )
            default_data[CONF_TOKEN] = self._current_entry.data.get(CONF_TOKEN)

        schema[vol.Required(CONF_HOST, default=default_data.get(CONF_HOST))] = str
        schema[vol.Required(CONF_SERIAL, default=default_data.get(CONF_SERIAL))] = str
        # Credentials are not needed when a token is supplied manually.
        schema[
            vol.Optional(
                CONF_USERNAME,
                description={"suggested_value": default_data.get(CONF_USERNAME)},
            )
        ] = str
        schema[
            vol.Optional(
                CONF_PASSWORD,
                description={"suggested_value": default_data.get(CONF_PASSWORD)},
            )
        ] = str
        schema[vol.Required(ADVANCED_OPTIONS)] = section(
            vol.Schema(
                {
                    vol.Required(
                        CONF_TOKEN_SOURCE,
                        default=default_data.get(CONF_TOKEN_SOURCE, "entrez"),
                    ): vol.In(TOKEN_SOURCES),
                    vol.Optional(
                        CONF_TOKEN,
                        description={"suggested_value": default_data.get(CONF_TOKEN)},
                    ): str,
                }
            ),
            {"collapsed": True},
        )

        return vol.Schema(schema)

    @callback
    def _async_current_hosts(self):
        """Return a set of hosts."""
        return {
            entry.data[CONF_HOST]
            for entry in self._async_current_entries(include_ignore=False)
            if CONF_HOST in entry.data
        }

    async def async_step_zeroconf(
        self, discovery_info: zeroconf.ZeroconfServiceInfo
    ) -> FlowResult:
        """Handle a flow initialized by zeroconf discovery."""
        serial = discovery_info.properties["serialnum"]
        await self.async_set_unique_id(serial)
        self.ip_address = discovery_info.host

        for entry in self._async_current_entries(include_ignore=False):
            if entry.unique_id == self.unique_id:
                if entry.data[CONF_HOST] != self.ip_address:
                    """Update current host ip to new discovered one if same ip version"""
                    if (
                        (
                            is_ipv4_address(entry.data[CONF_HOST])
                            and is_ipv4_address(self.ip_address)
                        )
                        or (
                            is_ipv6_address(entry.data[CONF_HOST])
                            and is_ipv6_address(self.ip_address)
                        )
                    ) and not await _async_check_host_is_envoy(
                        self.hass, entry.data[CONF_HOST], serial
                    ):
                        self.hass.config_entries.async_update_entry(
                            entry,
                            data={**entry.data, CONF_HOST: self.ip_address},
                        )
                        self.hass.async_create_task(
                            self.hass.config_entries.async_reload(entry.entry_id),
                            f"config entry reload {entry.title} {entry.domain} {entry.entry_id}",
                        )

                return self.async_abort(reason="already_configured")
            elif (
                entry.unique_id is None
                and CONF_HOST in entry.data
                and entry.data[CONF_HOST] == self.ip_address
            ):
                title = f"{ENVOY} {serial}" if entry.title == ENVOY else ENVOY
                self.hass.config_entries.async_update_entry(
                    entry, title=title, unique_id=serial
                )
                self.hass.async_create_task(
                    self.hass.config_entries.async_reload(entry.entry_id)
                )
                return self.async_abort(reason="already_configured")

        return await self.async_step_user()

    async def async_step_reauth(self, user_input):
        """Handle configuration by re-auth."""
        self._current_entry = self.hass.config_entries.async_get_entry(
            self.context["entry_id"]
        )
        return await self.async_step_user()

    async def async_step_reconfigure(self, user_input):
        self._current_entry = self.hass.config_entries.async_get_entry(
            self.context["entry_id"]
        )
        return await self.async_step_user()

    def _async_envoy_name(self) -> str:
        """Return the name of the envoy."""
        if self.unique_id:
            return f"{ENVOY} {self.unique_id}"
        return ENVOY

    async def _async_set_unique_id_from_envoy(self, envoy_reader: EnvoyReader) -> bool:
        """Set the unique id by fetching it from the envoy."""
        serial = None
        with contextlib.suppress(httpx.HTTPError):
            serial = await envoy_reader.get_full_serial_number()
        if serial:
            await self.async_set_unique_id(serial)
            return True
        return False

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Handle the initial step."""
        errors = {}

        if user_input is not None:
            if (
                not self._current_entry
                and user_input[CONF_HOST] in self._async_current_hosts()
            ):
                return self.async_abort(reason="already_configured")
            advanced = user_input[ADVANCED_OPTIONS]
            if advanced.get(CONF_TOKEN):
                advanced[CONF_TOKEN] = advanced[CONF_TOKEN].strip()
            try:
                if advanced[CONF_TOKEN_SOURCE] == "manual":
                    if not advanced.get(CONF_TOKEN):
                        raise TokenRequired
                elif not user_input.get(CONF_USERNAME) or not user_input.get(
                    CONF_PASSWORD
                ):
                    raise CredentialsRequired
                envoy_reader = await validate_input(self.hass, user_input)
            except TokenRequired:
                errors["base"] = "token_required"
            except CredentialsRequired:
                errors["base"] = "credentials_required"
            except InvalidToken:
                errors["base"] = "invalid_token"
            except CannotConnect:
                errors["base"] = "cannot_connect"
            except InvalidAuth:
                errors["base"] = "invalid_auth"
            except Exception:  # pylint: disable=broad-except
                _LOGGER.exception("Unexpected exception")
                errors["base"] = "unknown"
            else:
                data = user_input.copy()
                data[CONF_NAME] = self._async_envoy_name()

                advanced_options = data.pop(ADVANCED_OPTIONS)
                data[CONF_TOKEN_SOURCE] = advanced_options[CONF_TOKEN_SOURCE]
                if data[CONF_TOKEN_SOURCE] == "manual":
                    data[CONF_TOKEN] = advanced_options[CONF_TOKEN]

                if self._current_entry:
                    # Remove saved token to prevent it being used after reconfire
                    store = Store(
                        self.hass,
                        STORAGE_VERSION,
                        f"{STORAGE_KEY}.{self._current_entry.entry_id}",
                    )
                    await store.async_remove()

                    return self.async_update_reload_and_abort(
                        self._current_entry,
                        data=data,
                    )

                if not self.unique_id and await self._async_set_unique_id_from_envoy(
                    envoy_reader
                ):
                    data[CONF_NAME] = self._async_envoy_name()

                if self.unique_id:
                    self._abort_if_unique_id_configured({CONF_HOST: data[CONF_HOST]})

                return self.async_create_entry(title=data[CONF_NAME], data=data)

        if self.unique_id:
            self.context["title_placeholders"] = {
                CONF_SERIAL: self.unique_id,
                CONF_HOST: self.ip_address,
            }
        return self.async_show_form(
            step_id="user",
            data_schema=self._async_generate_schema(),
            errors=errors,
        )

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry):
        return EnvoyOptionsFlowHandler()


class EnvoyOptionsFlowHandler(OptionsFlowWithReload):
    """Envoy config flow options handler."""

    async def async_step_init(self, _user_input=None):
        """Manage the options."""
        return await self.async_step_user()

    async def async_step_user(self, user_input=None):
        """Handle a flow initialized by the user."""

        if user_input is not None:
            data = user_input.copy()
            metered_options = data.pop("metered_options", {})
            for key in (
                "enable_realtime_updates",
                "disable_negative_production",
                "realtime_update_throttle",
                ENABLE_ADDITIONAL_METRICS,
            ):
                if key in metered_options:
                    data[key] = metered_options[key]
            return self.async_create_entry(title="", data=data)

        optional_endpoints = {
            f"endpoint_{key}": key
            for key, endpoint in ENVOY_ENDPOINTS.items()
            if endpoint["optional"]
        }
        disabled_endpoints = [
            ep
            for ep in self.config_entry.options.get("disabled_endpoints", [])
            if ep in optional_endpoints
        ]

        schema = {
            vol.Optional(
                "time_between_update",
                default=self.config_entry.options.get(
                    "time_between_update", DEFAULT_SCAN_INTERVAL
                ),
            ): vol.All(vol.Coerce(int), vol.Range(min=5)),
            vol.Optional(
                "getdata_timeout",
                default=self.config_entry.options.get(
                    "getdata_timeout", DEFAULT_GETDATA_TIMEOUT
                ),
            ): vol.All(vol.Coerce(int), vol.Range(min=30)),
            vol.Optional("metered_options"): section(
                vol.Schema(
                    {
                        vol.Optional(
                            "enable_realtime_updates",
                            default=self.config_entry.options.get(
                                "enable_realtime_updates", False
                            ),
                        ): bool,
                        vol.Optional(
                            "disable_negative_production",
                            default=self.config_entry.options.get(
                                "disable_negative_production", False
                            ),
                        ): bool,
                        vol.Optional(
                            "realtime_update_throttle",
                            default=self.config_entry.options.get(
                                "realtime_update_throttle",
                                DEFAULT_REALTIME_UPDATE_THROTTLE,
                            ),
                        ): vol.All(vol.Coerce(int), vol.Range(min=0)),
                        vol.Optional(
                            ENABLE_ADDITIONAL_METRICS,
                            default=self.config_entry.options.get(
                                ENABLE_ADDITIONAL_METRICS, False
                            ),
                        ): bool,
                    }
                ),
                {"collapsed": False},
            ),
            vol.Optional(
                "enable_pcu_comm_check",
                default=self.config_entry.options.get("enable_pcu_comm_check", False),
            ): bool,
            vol.Optional(
                "devstatus_device_data",
                default=self.config_entry.options.get("devstatus_device_data", False),
            ): bool,
            vol.Optional(
                "lifetime_production_correction",
                default=self.config_entry.options.get(
                    "lifetime_production_correction", 0
                ),
            ): vol.All(vol.Coerce(int)),
            vol.Optional(
                "disabled_endpoints",
                description={"suggested_value": disabled_endpoints},
            ): cv.multi_select(optional_endpoints),
        }
        return self.async_show_form(step_id="user", data_schema=vol.Schema(schema))


class CannotConnect(HomeAssistantError):
    """Error to indicate we cannot connect."""


class InvalidAuth(HomeAssistantError):
    """Error to indicate there is invalid auth."""


class InvalidToken(HomeAssistantError):
    """Error to indicate the manually supplied token is not usable."""


class TokenRequired(HomeAssistantError):
    """Error to indicate the manual token source was chosen without a token."""


class CredentialsRequired(HomeAssistantError):
    """Error to indicate a cloud token source was chosen without credentials."""
