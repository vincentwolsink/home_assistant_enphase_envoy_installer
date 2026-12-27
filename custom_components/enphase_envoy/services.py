"""Actions of the Enphase Envoy integration."""

from __future__ import annotations

import voluptuous as vol
from homeassistant.core import (
    HomeAssistant,
    ServiceCall,
    ServiceResponse,
    SupportsResponse,
    callback,
)
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator

from .const import COORDINATOR, DOMAIN, READER
from .envoy_reader import EnvoyReader
from .helpers import async_set_dpel, envoy_command_errors

ATTR_CONFIG_ENTRY_ID = "config_entry_id"

BASE_SCHEMA = vol.Schema({vol.Optional(ATTR_CONFIG_ENTRY_ID): cv.string})
ENABLE_DPEL_SCHEMA = BASE_SCHEMA.extend(
    {
        vol.Required("watt"): vol.All(vol.Coerce(float), vol.Range(min=0)),
        vol.Optional("slew_rate"): vol.All(
            vol.Coerce(float), vol.Range(min=0, min_included=False)
        ),
        vol.Optional("export_limit", default=True): cv.boolean,
    }
)
SET_GRID_PROFILE_SCHEMA = BASE_SCHEMA.extend({vol.Required("profile"): cv.string})
UPLOAD_GRID_PROFILE_SCHEMA = BASE_SCHEMA.extend({vol.Required("file"): cv.string})


@callback
def _get_envoy(call: ServiceCall) -> tuple[DataUpdateCoordinator, EnvoyReader]:
    """Return the coordinator and reader of the Envoy an action is meant for."""
    envoys = call.hass.data.get(DOMAIN, {})
    entry_id = call.data.get(ATTR_CONFIG_ENTRY_ID)
    if entry_id is None:
        if len(envoys) > 1:
            raise ServiceValidationError(
                f"Several Envoys are configured, set {ATTR_CONFIG_ENTRY_ID}"
            )
        entry_id = next(iter(envoys), None)

    if entry_id not in envoys:
        raise ServiceValidationError("The Envoy is not configured or not loaded")

    return envoys[entry_id][COORDINATOR], envoys[entry_id][READER]


async def _async_enable_dpel(call: ServiceCall) -> None:
    coordinator, reader = _get_envoy(call)
    await async_set_dpel(
        coordinator,
        reader,
        enable=True,
        watt=call.data["watt"],
        slew=call.data.get("slew_rate"),
        export_limit=call.data["export_limit"],
    )


async def _async_disable_dpel(call: ServiceCall) -> None:
    coordinator, reader = _get_envoy(call)
    await async_set_dpel(coordinator, reader, enable=False)


async def _async_get_grid_profiles(call: ServiceCall) -> ServiceResponse:
    coordinator, _ = _get_envoy(call)
    return {
        "selected_profile": coordinator.data.get("grid_profile"),
        "available_profiles": [
            profile["profile_id"]
            for profile in coordinator.data.get("grid_profiles_available") or []
        ],
    }


async def _async_set_grid_profile(call: ServiceCall) -> None:
    coordinator, reader = _get_envoy(call)
    with envoy_command_errors():
        await reader.set_grid_profile(call.data["profile"])
    await coordinator.async_request_refresh()


async def _async_upload_grid_profile(call: ServiceCall) -> None:
    coordinator, reader = _get_envoy(call)
    with envoy_command_errors():
        await reader.upload_grid_profile(call.data["file"])
    await coordinator.async_request_refresh()


@callback
def async_setup_services(hass: HomeAssistant) -> None:
    """Register the actions, once for all Envoys."""
    for name, handler, schema in (
        ("enable_dpel", _async_enable_dpel, ENABLE_DPEL_SCHEMA),
        ("disable_dpel", _async_disable_dpel, BASE_SCHEMA),
        ("set_grid_profile", _async_set_grid_profile, SET_GRID_PROFILE_SCHEMA),
        ("upload_grid_profile", _async_upload_grid_profile, UPLOAD_GRID_PROFILE_SCHEMA),
    ):
        hass.services.async_register(DOMAIN, name, handler, schema=schema)

    hass.services.async_register(
        DOMAIN,
        "get_grid_profiles",
        _async_get_grid_profiles,
        schema=BASE_SCHEMA,
        supports_response=SupportsResponse.ONLY,
    )
