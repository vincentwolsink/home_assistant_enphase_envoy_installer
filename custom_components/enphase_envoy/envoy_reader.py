"""Module to read production and consumption values from an Enphase Envoy on the local network."""

import asyncio
import copy
import datetime
import ipaddress
import json
import logging
import re
import time
from functools import cache
from json.decoder import JSONDecodeError
from typing import ClassVar

import httpx
import jwt
import xmltodict
from jsonpath import JSONPath

from .envoy_endpoints import (
    ENDPOINT_URL_INSTALLER_AGF_SET_PROFILE,
    ENDPOINT_URL_INSTALLER_AGF_UPLOAD_PROFILE,
    ENDPOINT_URL_MOD_POWER,
    ENDPOINT_URL_STREAM,
    ENVOY_ENDPOINTS,
)

ENVOY_MODEL_M = "Metered"
ENVOY_MODEL_S = "Standard"

# paths used for fetching enlighten token through envoy
ENTREZ_LOGIN_URL = "https://entrez.enphaseenergy.com/login"
ENTREZ_TOKEN_URL = "https://entrez.enphaseenergy.com/entrez_tokens"

ENLIGHTEN_LOGIN_URL = "https://enlighten.enphaseenergy.com/login/login.json"
ENLIGHTEN_TOKEN_URL = "https://entrez.enphaseenergy.com/tokens"

ENDPOINT_URL_CHECK_JWT = "https://{}/auth/check_jwt"

# Number of consecutive failed fetches an endpoint tolerates while keeping
# the previous value, before the update cycle is aborted (so entities
# report unavailable instead of serving stale data indefinitely).
MAX_ENDPOINT_FAILURES = 3

# Retry interval for the background token refresh loop when a refresh fails.
TOKEN_REFRESH_RETRY_SECONDS = 60

# DPEL settings that are used until the Envoy reported a value, or until a
# value was sent to it. The slew rate default depends on the installed capacity.
DPEL_DEFAULTS = {
    "enable": False,
    "export_limit": False,
    "limit_value_W": 0.0,
    "slew_rate": None,
    "enable_dynamic_limiting": False,
}

_LOGGER = logging.getLogger(__name__)


# The set of paths is small and fixed, while parsing an expression is far more
# expensive than evaluating it. JSONPath resets its state on every parse() call.
@cache
def compile_jsonpath(path):
    return JSONPath(path)


def parse_devstatus(data):
    pcu_data = {
        "sn": "serialNumber",
        "type": "devType",
        "last_reading": "reportDate",
        "temperature": "temperature",
        "dc_voltage": "dcVoltageINmV",
        "dc_current": "dcCurrentINmA",
        "ac_voltage": "acVoltageINmV",
        "ac_power": "acPowerINmW",
        "gone": "communicating",
    }
    device_type = {1: "pcu", 12: "nsrb"}

    idd = []
    for itemtype, content in data.items():
        if itemtype == "pcu":
            dataset = pcu_data
        else:
            continue

        fields = content.get("fields", {})
        values = content.get("values", [])
        field_map = {key: fields.index(field) for key, field in dataset.items()}

        for valueset in values:
            device_data = {}
            for field, index in field_map.items():
                value = valueset[index]

                _LOGGER.debug(f"Found device status field {field}: {value}")
                if dataset[field].endswith(("mA", "mV", "mHz")):
                    device_data[field] = int(value) / 1000
                elif field == "type":
                    device_data[field] = device_type.get(value, value)
                elif field == "gone":
                    device_data[field] = not value
                else:
                    device_data[field] = value
            idd.append(device_data)

    return idd


def parse_devicedata(data):
    pcu_data = {
        "type": "devName",
        "sn": "sn",
        "active": "active",
        "watts": "channels[0].watts.now",
        "watts_max": "channels[0].watts.max",
        "watt_hours_today": "channels[0].wattHours.today",
        "watt_hours_yesterday": "channels[0].wattHours.yesterday",
        "watt_hours_week": "channels[0].wattHours.week",
        "ac_voltage": "channels[0].lastReading.acVoltageINmV",
        "ac_frequency": "channels[0].lastReading.acFrequencyINmHz",
        "ac_current": "channels[0].lastReading.acCurrentInmA",
        "dc_voltage": "channels[0].lastReading.dcVoltageINmV",
        "dc_current": "channels[0].lastReading.dcCurrentINmA",
        "temperature": "channels[0].lastReading.channelTemp",
        "rssi": "channels[0].lastReading.rssi",
        "issi": "channels[0].lastReading.issi",
        "lifetime_power": "channels[0].lifetime.joulesProduced",
        "conversion_error": "channels[0].lastReading.pwrConvErrSecs",
        "conversion_error_cycles": "channels[0].lastReading.pwrConvMaxErrCycles",
        "gone": "modGone",
        "last_reading": "channels[0].lastReading.endDate",
        "last_reading_interval": "channels[0].lastReading.duration",
    }
    nsrb_data = {
        "type": "devName",
        "sn": "sn",
        "active": "active",
        "temperature": "channels[0].lastReading.temperature",
        "frequency": "channels[0].lastReading.freqInmHz",
        "state_change_count": "channels[0].lastReading.stateChngCnt",
        "voltage_l1": "channels[0].lastReading.[voltRmsL1,VrmsL1N]",
        "voltage_l2": "channels[0].lastReading.[voltRmsL2,VrmsL2N]",
        "voltage_l3": "channels[0].lastReading.[voltRmsL3,VrmsL3N]",
        "gone": "modGone",
        "last_reading": "channels[0].lastReading.endDate",
    }

    idd = []
    for device in data.values():
        if isinstance(device, dict) and device.get("active") is True:
            if device.get("devName") == "pcu":
                dataset = pcu_data
            elif device.get("devName") == "nsrb":
                dataset = nsrb_data
            else:
                continue

            device_data = {}
            for field, path in dataset.items():
                result = compile_jsonpath(path).parse(device)
                if result:
                    value = result[0]
                    _LOGGER.debug(f"Found device data field {field}: {value}")
                    if path.endswith(("mA", "mV", "mHz")) or field.startswith(
                        "voltage_"
                    ):
                        device_data[field] = int(value) / 1000
                    elif path.endswith("joulesProduced"):
                        device_data[field] = int(value) * 0.000277778
                    else:
                        device_data[field] = value
            idd.append(device_data)

    return idd


def merge_metersdata(data1=None, data2=None):
    data1 = data1 if data1 is not None else []
    data2 = data2 if data2 is not None else []
    for el2 in data2:
        for el1 in data1:
            if el1["eid"] == el2["eid"]:
                el1.update(el2)
                break
        else:
            data1.append(el2)

    return data1


def read_file_as_bytes(filename):
    with open(filename, "rb") as f:
        return f.read()


class EnvoyReaderError(Exception):
    pass


class EnlightenError(EnvoyReaderError):
    pass


class ManualTokenError(EnlightenError):
    """The manually supplied token is invalid or expired."""


class EnvoyError(EnvoyReaderError):
    pass


class FileData:
    def __init__(self, file):
        self.file = file

        if file.endswith(".json"):
            self.content_type = "application/json"
            with open(file) as json_file:
                self.json_data = json.load(json_file)
                _LOGGER.debug(f"File '{file}' JSON data: {self.json_data}")
        elif file.endswith(".xml"):
            self.content_type = "application/xml"
            with open(file) as xml_file:
                self.text = xml_file.read()
                _LOGGER.debug(f"File '{file}' text: {self.text}")

    @property
    def status_code(self):
        return 200

    @property
    def headers(self):
        return {"content-type": self.content_type}

    @property
    def url(self):
        return self.Url(self.file)

    def json(self):
        return self.json_data

    class Url:
        def __init__(self, url):
            self.url = url

        @property
        def path(self):
            return self.url.split("/")[-1]


class StreamData:
    class PhaseData:
        def __init__(self, phase_data):
            # https://en.wikipedia.org/wiki/AC_power explains the terms/units
            self.watts = phase_data["p"]  # wNow, active/real power, W
            self.amps = phase_data["i"]  # rmsCurrent, A
            self.volt_ampere = phase_data["s"]  # apparent_power, VA
            self.volt = phase_data["v"]  # rmsVoltage, V
            self.pf = phase_data["pf"]  # pwrFactor, PF
            self.hz = phase_data["f"]  # Frequency, Hz
            self.var = phase_data["q"]  # Reactive power, var (volt ampere reactive)

        def __str__(self):
            desc = "<Phase %s watts, %s volt, %s amps, %s va, %s hz, %s pf, %s var />"
            return desc % (
                self.watts,
                self.volt,
                self.amps,
                self.volt_ampere,
                self.hz,
                self.pf,
                self.var,
            )

    def __init__(self, data):
        self.production = {}
        self.consumption = {}
        self.net_consumption = {}

        phase_mapping = {"ph-a": "l1", "ph-b": "l2", "ph-c": "l3"}
        for data_key, attr in {
            "production": "production",
            "total-consumption": "consumption",
            "net-consumption": "net_consumption",
        }.items():
            for phase_key, phase in phase_mapping.items():
                if not data.get(data_key, {}).get(phase_key, False):
                    continue
                getattr(self, attr)[phase] = self.PhaseData(data[data_key][phase_key])

    def __str__(self):
        production = {k: str(v) for k, v in self.production.items()}
        consumption = {k: str(v) for k, v in self.consumption.items()}
        net_consumption = {k: str(v) for k, v in self.net_consumption.items()}
        return (
            f"<StreamData production={production}, "
            f"consumption={consumption}, "
            f"net_consumption={net_consumption} />"
        )


def _async_get_property(key):
    async def get(self):
        return self.data.get(key)

    return get


def envoy_property(*a, **kw):
    endpoint = kw.pop("required_endpoint", None)

    def prop(f):
        EnvoyData._envoy_properties[f.__name__] = endpoint
        return property(f)

    if endpoint is not None or len(a) == 0:
        return prop
    return prop(*a)


def path_by_token(owner, installer=None):
    def path(cls):
        if (
            cls.reader.token_type == "installer"
            and not cls.reader.disable_installer_account_use
            and installer
        ):
            return installer
        return owner

    return property(path)


class EnvoyData:
    """Functions in this class will provide getters and setters for data to be provided"""

    _envoy_properties: ClassVar[dict] = {}

    def __new__(cls, *a, **kw):
        cls._attributes = []
        for attr in dir(cls):
            if attr.endswith("_value"):
                cls._attributes.append(attr[:-6])

            elif isinstance(getattr(cls, attr), property) and (
                attr in cls._envoy_properties
            ):
                cls._attributes.append(attr)

        return object.__new__(cls)

    def __init__(self, reader):
        self.reader = reader
        self.data = {}
        # Raw /ivp/meters and /ivp/meters/readings responses. Kept apart from
        # self.data, where "endpoint_meters_readings" holds the merged list.
        self._raw_meters = {}
        self.initial_update_finished = False
        self._required_endpoints = None
        super(object, self).__init__()

    def set_endpoint_data(self, endpoint, response):
        """Called by EnvoyReader.update_endpoints when a response is successfull"""
        if response.status_code != 200:
            # It is a server error, do not store endpoint_data
            return

        content_type = response.headers.get("content-type", "application/json")
        path = response.url.path

        if endpoint == "endpoint_device_data":
            self.data[endpoint] = parse_devicedata(response.json())
        elif endpoint == "endpoint_devstatus":
            self.data[endpoint] = parse_devstatus(response.json())
        elif content_type in ("text/xml", "application/xml") or path.endswith(".xml"):
            self.data[endpoint] = xmltodict.parse(response.text)
        elif content_type == "application/json" or path.endswith(".json"):
            self.data[endpoint] = response.json()
        else:
            self.data[endpoint] = response.text

        if endpoint in ["endpoint_meters", "endpoint_meters_readings"]:
            # Rebuild the merged list from both raw responses, so each meter keeps
            # its "state" from /ivp/meters whichever endpoint was fetched last.
            self._raw_meters[endpoint] = self.data[endpoint]
            self.data["endpoint_meters_readings"] = merge_metersdata(
                copy.deepcopy(self._raw_meters.get("endpoint_meters", [])),
                copy.deepcopy(self._raw_meters.get("endpoint_meters_readings", [])),
            )

        _LOGGER.debug("Endpoint '%s' data: %s", endpoint, self.data[endpoint])

    @property
    def required_endpoints(self):
        """Method that will return all endpoints which are defined in the _value parameters."""
        if self._required_endpoints is not None:  # return cached value
            return self._required_endpoints

        endpoints = []
        endpoints.append(self.reader.device_data_endpoint)

        # Loop through all local attributes, and return unique first required jsonpath attribute.
        for attr in dir(self):
            if attr.endswith("_value") and isinstance(
                (path := getattr(self, attr)), (str, list, tuple)
            ):
                paths = path if isinstance(path, (list, tuple)) else [path]
                if self.initial_update_finished and all(
                    self._resolve_path(p) is None for p in paths
                ):
                    # Check if the paths resolve; if none of them resolve to
                    # a value, we skip this attribute for the endpoints
                    continue

                # Register the endpoint of every candidate, so fallback
                # sources are fetched too.
                for p in paths:
                    endpoints.append(p.split(".", 1)[0])
                continue  # discovered, so continue

            if attr in self._envoy_properties and isinstance(
                self._envoy_properties[attr], (str, list)
            ):
                value = getattr(self, attr)
                if self.initial_update_finished and value in (None, [], {}):
                    # When the value is None or empty list or dict,
                    # then the endpoint is useless for this token,
                    # so do not require it.
                    continue

                attr_values = self._envoy_properties[attr]
                if not isinstance(attr_values, list):
                    attr_values = [attr_values]

                endpoints.extend(attr_values)

        endpoints = set(endpoints)

        if self.initial_update_finished:
            # Save the list in memory, as we should not evaluate this list again.
            # If the list needs re-evaluation, then reload the plugin.
            self._required_endpoints = endpoints

        return endpoints

    @property
    def all_values(self):
        """A special property attribute, that will return all dynamic fields."""
        result = {}
        for attr in self._attributes:
            result[attr] = self.get(attr)

        return result

    def _resolve_path(self, path, default=None):
        _LOGGER.debug("Resolving jsonpath %s", path)

        result = compile_jsonpath(path).parse(self.data)
        if not result:
            _LOGGER.debug("the configured path %s did not return anything!", path)
            return default

        if len(result) == 1 and isinstance(result, list):
            result = result[0]

        return result

    def _path_to_dict(self, paths, keyfield):
        if not isinstance(paths, list):
            paths = [paths]

        new_dict = {}
        for path in paths:
            data = self._resolve_path(path, default=[])
            if not isinstance(data, list):
                data = [data]
            for d in data:
                key = d.get(keyfield)
                new_dict.setdefault(key, d).update(**d)

        return new_dict

    def get(self, name):
        result = None
        if hasattr(type(self), attr := f"{name}_value"):
            paths = getattr(self, attr)
            if isinstance(paths, (list, tuple)):
                # Ordered fallback candidates: first path that resolves
                # to a value wins (e.g. CT metering, else inverters).
                for path in paths:
                    result = self._resolve_path(path)
                    if result is not None:
                        break
            else:
                result = self._resolve_path(paths)
        elif name in self._envoy_properties:
            result = getattr(self, name)
        else:
            _LOGGER.debug("Attribute %s unknown", name)

        _LOGGER.debug(f"EnvoyData.get({name}) -> {result}")
        return result


class EnvoyStandard(EnvoyData):
    """This entity should only hold jsonpath queries on how to fetch the data"""

    envoy_pn_value = "endpoint_info.envoy_info.device.pn"
    has_integrated_meter_value = (
        "endpoint_info.envoy_info.device.imeter"  # true/false value
    )
    envoy_software_value = "endpoint_info.envoy_info.device.software"
    serial_number_value = "endpoint_info.envoy_info.device.sn"
    grid_profile_value = "endpoint_installer_agf.selected_profile"
    grid_profiles_available_value = "endpoint_installer_agf.profiles"
    polling_interval_value = "endpoint_peb_newscan.newDeviceScan.polling-period-secs"

    @envoy_property()
    def envoy_info(self):
        return {
            "pn": self.get("envoy_pn"),
            "software": self.get("envoy_software"),
            "model": getattr(self, "ALIAS", self.__class__.__name__[5:]),
        }

    production_value = "endpoint_production_v1.wattsNow"
    daily_production_value = "endpoint_production_v1.wattHoursToday"
    _lifetime_production_path = "endpoint_production_v1.wattHoursLifetime"

    pvlimit_enable_value = "endpoint_pvlimit.enable"
    pvlimit_pct_value = "endpoint_pvlimit.pv_limit_pct"

    @envoy_property(required_endpoint="endpoint_production_v1")
    def lifetime_production(self):
        lifetime_production = self._resolve_path(self._lifetime_production_path)
        if lifetime_production is not None:
            return lifetime_production + self.reader.lifetime_production_correction

    @envoy_property(required_endpoint="endpoint_production_power")
    def production_power(self):
        """Return production power status reported by Envoy"""
        force_off = self._resolve_path("endpoint_production_power.powerForcedOff")
        if force_off is not None:
            return not force_off

    @envoy_property(required_endpoint="endpoint_mod")
    def inverter_ctrl_eids(self):
        """Return the control eids of the microinverters, keyed by serial number.

        The Envoy lists all devices it knows on the /ivp/mod endpoint. Every
        device has a control eid, which is needed to address that device
        individually.
        """
        return self._path_to_dict(
            "endpoint_mod.devlist[?(@.id.devtype=='pcu')].id", "serialnum"
        )

    @envoy_property()
    def inverter_power(self):
        """Return the power state of the microinverters, keyed by serial number.

        The Envoy reports the power mode per device, so this is not read from
        an endpoint, but collected by the reader (see update_inverter_power).
        """
        return self.reader.inverter_power

    @envoy_property(required_endpoint="endpoint_ensemble_inventory")
    def grid_status(self):
        grid_status = self._resolve_path(
            "endpoint_ensemble_inventory.[?(@.type=='ENPOWER')].devices[0].mains_oper_state"
        )
        if grid_status is not None:
            return grid_status == "closed"

    @envoy_property(required_endpoint="endpoint_production_inverters")
    def inverter_production(self):
        return self._path_to_dict(
            "endpoint_production_inverters.[?(@.devType==1)]", "serialNumber"
        )

    pcu_availability_value = "endpoint_pcu_comm_check"

    @envoy_property(required_endpoint="endpoint_inventory")
    def inverter_info(self):
        return self._path_to_dict(
            "endpoint_inventory.[?(@.type=='PCU')].devices[?(@.dev_type==1)]",
            "serial_num",
        )

    @envoy_property(required_endpoint="endpoint_inventory")
    def relay_info(self):
        return self._path_to_dict(
            "endpoint_inventory.[?(@.type=='NSRB')].devices[?(@.dev_type==12)]",
            "serial_num",
        )

    @envoy_property()
    def inverter_device_data(self):
        return self._path_to_dict(
            f"{self.reader.device_data_endpoint}.[?(@.type=='pcu')]", "sn"
        )

    @envoy_property()
    def relay_device_data(self):
        return self._path_to_dict(
            f"{self.reader.device_data_endpoint}.[?(@.type=='nsrb')]", "sn"
        )

    @envoy_property(required_endpoint="endpoint_ensemble_inventory")
    def batteries(self):
        battery_data = self._resolve_path("endpoint_ensemble_inventory[0].devices")

        if isinstance(battery_data, list) and len(battery_data) > 0:
            battery_dict = {}
            for item in battery_data:
                if "last_rpt_date" in item:
                    item["report_date"] = time.strftime(
                        "%Y-%m-%d %H:%M:%S", time.localtime(item["last_rpt_date"])
                    )
                if "encharge_capacity" in item and "percentFull" in item:
                    item["encharge_available_energy"] = item["encharge_capacity"] * (
                        item["percentFull"] / 100
                    )
                battery_dict[item["serial_num"]] = item

            return battery_dict

    @envoy_property(required_endpoint="endpoint_ensemble_power")
    def batteries_power(self):
        return self._path_to_dict("endpoint_ensemble_power.devices:", "serial_num")

    @envoy_property(required_endpoint="endpoint_ensemble_power")
    def agg_batteries_power(self):
        batteries_data = self._resolve_path("endpoint_ensemble_power.devices:")
        if batteries_data:
            return int(sum(batt["real_power_mw"] for batt in batteries_data) / 1000)

    agg_batteries_capacity_value = (
        "endpoint_ensemble_secctrl.Enc_max_available_capacity"
    )
    agg_batteries_soc_value = "endpoint_ensemble_secctrl.ENC_agg_soc"
    agg_batteries_available_energy_value = (
        "endpoint_ensemble_secctrl.ENC_agg_avail_energy"
    )

    tariff_value = "endpoint_admin_tariff.tariff"
    storage_mode_value = "endpoint_admin_tariff.tariff.storage_settings.mode"
    storage_reserved_soc_value = (
        "endpoint_admin_tariff.tariff.storage_settings.reserved_soc"
    )
    storage_very_low_soc_value = (
        "endpoint_admin_tariff.tariff.storage_settings.very_low_soc"
    )
    storage_charge_from_grid_value = (
        "endpoint_admin_tariff.tariff.storage_settings.charge_from_grid"
    )

    @envoy_property
    def token_type(self):
        return self.reader.token_type


class EnvoyMetered(EnvoyStandard):
    """
    Same as EnvoyStandard, but should also have some voltage and frequency sensors,
    from the wire(s) that power the envoy
    """

    def __new__(cls, *a, **kw):
        # Add phase CT consumption value attributes, as production values
        # are fetched from inverters, but a CT _could_ be installed for consumption
        for attr, path in {
            "consumption": ".wNow",
            "daily_consumption": ".whToday",
            "lifetime_consumption": ".whLifetime",
        }.items():
            ct_path = cls._consumption_ct
            setattr(cls, f"{attr}_value", ct_path + path)

            for i, phase in enumerate(["l1", "l2", "l3"]):
                full_path = f"{ct_path}.lines[{i}]{path}"
                setattr(cls, f"{attr}_{phase}_value", full_path)

        for attr, path in {
            "net_consumption": ".wNow",
            "daily_net_consumption": ".whToday",
            "lifetime_net_consumption": ".whLifetime",
        }.items():
            ct_path = cls._net_consumption_ct
            setattr(cls, f"{attr}_value", ct_path + path)

            for i, phase in enumerate(["l1", "l2", "l3"]):
                full_path = f"{ct_path}.lines[{i}]{path}"
                setattr(cls, f"{attr}_{phase}_value", full_path)

        return EnvoyStandard.__new__(cls)

    production_value = (
        "endpoint_production_json.production[?(@.type=='inverters')].wNow"
    )
    daily_production_value = "endpoint_pdm_energy.production.pcu.wattHoursToday"
    _lifetime_production_path = (
        "endpoint_production_json.production[?(@.type=='inverters')].whLifetime"
    )

    @envoy_property(required_endpoint="endpoint_production_json")
    def lifetime_production(self):
        lifetime_production = self._resolve_path(self._lifetime_production_path)
        if lifetime_production is not None:
            return lifetime_production + self.reader.lifetime_production_correction

    _production_ct = (
        "endpoint_production_json.production[?(@.type=='eim' and @.activeCount > 0)]"
    )
    _consumption_ct = "endpoint_production_json.consumption[?(@.measurementType == 'total-consumption' and @.activeCount > 0)]"
    _net_consumption_ct = "endpoint_production_json.consumption[?(@.measurementType == 'net-consumption' and @.activeCount > 0)]"

    # Every CT measures the same grid voltage, so read it from the production
    # CT when present, otherwise from a consumption CT (e.g. when the
    # production meter is disabled).
    _voltage_cts = (_production_ct, _net_consumption_ct, _consumption_ct)
    voltage_value: ClassVar[list] = [f"{ct}.rmsVoltage" for ct in _voltage_cts]


# Per-phase voltage with the same fallback. Set on the class itself and not in
# __new__, so EnvoyMeteredWithCT's own (production report) paths keep priority.
for _i, _phase in enumerate(["l1", "l2", "l3"]):
    setattr(
        EnvoyMetered,
        f"voltage_{_phase}_value",
        [f"{ct}.lines[{_i}].rmsVoltage" for ct in EnvoyMetered._voltage_cts],
    )


class EnvoyMeteredWithCT(EnvoyMetered):
    """Adds CT based sensors, like current usage per phase"""

    ALIAS = "Metered (with CT)"

    def __new__(cls, reader, **kw):
        # Add phase CT production value attributes, as this class is
        # chosen when one production CT is enabled.
        for attr, path in {
            "production": ".currW",
            "lifetime_production": ".whDlvdCum",
            "voltage": ".rmsVoltage",
            "ampere": ".rmsCurrent",
            "apparent_power": ".apprntPwr",
            "power_factor": ".pwrFactor",
            "reactive_power": ".reactPwr",
            "frequency": ".freqHz",
        }.items():
            ct_path = "endpoint_production_report"
            setattr(cls, f"{attr}_value", f"{ct_path}.cumulative{path}")

            # Also create paths for all phases.
            for i, phase in enumerate(["l1", "l2", "l3"]):
                full_path = f"{ct_path}.lines[{i}]{path}"
                setattr(cls, f"{attr}_{phase}_value", full_path)

        # Fall back to non-CT (inverter based) sources when the CT values
        # are unavailable, e.g. when the production CT stopped reporting
        # or was removed after detection. Note: the inverter lifetime
        # fallback is the raw value (no lifetime_production_correction).
        for attr, fallback_path in {
            "production": "endpoint_production_json.production[?(@.type=='inverters')].wNow",
            "lifetime_production": "endpoint_production_json.production[?(@.type=='inverters')].whLifetime",
        }.items():
            setattr(
                cls,
                f"{attr}_value",
                [getattr(cls, f"{attr}_value"), fallback_path],
            )

        for i, phase in enumerate(["l1", "l2", "l3"]):
            setattr(
                cls,
                f"daily_production_{phase}_value",
                f"endpoint_production_json.production[?(@.type=='eim')].lines[{i}].whToday",
            )
            setattr(
                cls,
                f"lifetime_net_production_{phase}_value",
                f"endpoint_meters_readings.[?(@.measurementType == 'net-consumption' and @.state == 'enabled' and @.phaseCount > {i})].channels[{i}].actEnergyRcvd",
            )
            setattr(
                cls,
                f"lifetime_batteries_charged_{phase}_value",
                f"endpoint_meters_readings.[?(@.measurementType == 'storage' and @.state == 'enabled' and @.phaseCount > {i})].channels[{i}].actEnergyRcvd",
            )
            setattr(
                cls,
                f"lifetime_batteries_discharged_{phase}_value",
                f"endpoint_meters_readings.[?(@.measurementType == 'storage' and @.state == 'enabled' and @.phaseCount > {i})].channels[{i}].actEnergyDlvd",
            )

        return EnvoyMetered.__new__(cls)

    @envoy_property(required_endpoint=["endpoint_meters", "endpoint_meters_readings"])
    def meters_readings(self):
        return self._resolve_path("endpoint_meters_readings")

    daily_production_value: ClassVar[list] = [
        "endpoint_production_json.production[?(@.type=='eim')].whToday",
        "endpoint_pdm_energy.production.pcu.wattHoursToday",
    ]
    lifetime_net_production_value = "endpoint_meters_readings.[?(@.measurementType == 'net-consumption' and @.state == 'enabled')].actEnergyRcvd"

    lifetime_batteries_charged_value = "endpoint_meters_readings.[?(@.measurementType == 'storage' and @.state == 'enabled')].actEnergyRcvd"
    lifetime_batteries_discharged_value = "endpoint_meters_readings.[?(@.measurementType == 'storage' and @.state == 'enabled')].actEnergyDlvd"

    @envoy_property(required_endpoint="endpoint_dpel")
    def dpel_enabled(self):
        return bool(self.reader.dpel_settings["enable"])

    @envoy_property(required_endpoint="endpoint_dpel")
    def dpel_limit(self):
        return self.reader.dpel_settings["limit_value_W"]

    @envoy_property(required_endpoint="endpoint_dpel")
    def dpel_mode(self):
        return "Export" if self.reader.dpel_settings["export_limit"] else "Production"


class EnvoyReader:
    """Instance of EnvoyReader"""

    # P for production data only (ie. Envoy model C, s/w >= R3.9)
    # PC for production and consumption data (ie. Envoy model S)

    def __init__(
        self,
        host,
        inverters=False,
        async_client=None,
        enlighten_user=None,
        enlighten_pass=None,
        commissioned=False,
        enlighten_serial_num=None,
        token_refresh_buffer_seconds=0,
        store=None,
        disable_negative_production=False,
        disabled_endpoints=None,
        lifetime_production_correction=0,
        device_data_endpoint="endpoint_device_data",
        token_source=None,
        manual_token=None,
    ):
        """Init the EnvoyReader."""
        self.host = host.lower()
        self.get_inverters = inverters
        self.endpoint_type = None
        self.serial_number_last_six = None

        self.url_last_queried = {}
        self.fetch_task = None
        self._auth_lock = asyncio.Lock()

        self._async_client = async_client
        self._authorization_header = None
        self._cookies = None
        # Token the current session cookies were minted for; used to avoid
        # re-minting a session on every poll cycle.
        self._cookies_token = ""
        # HTTP status of the last token check against the Envoy.
        self._jwt_check_status = None
        self.enlighten_user = enlighten_user
        self.enlighten_pass = enlighten_pass
        self.commissioned = commissioned
        self.enlighten_serial_num = enlighten_serial_num
        self.token_refresh_buffer_seconds = token_refresh_buffer_seconds
        self.token_type = None
        self.token_source = token_source
        self.manual_token = manual_token

        self.data: EnvoyData = EnvoyStandard(self)
        self.required_endpoints = set()  # in case we would need it..
        self.disabled_endpoints = disabled_endpoints or []
        self.lifetime_production_correction = lifetime_production_correction
        self.device_data_endpoint = device_data_endpoint

        # Power state of the microinverters, keyed by serial number.
        self.inverter_power = {}

        self.uri_registry = {}
        for key, endpoint in ENVOY_ENDPOINTS.items():
            self.register_url(f"endpoint_{key}", **endpoint)

        # If IPv6 address then enclose host in brackets
        try:
            ipv6 = ipaddress.IPv6Address(self.host)
            self.host = f"[{ipv6}]"
        except ipaddress.AddressValueError:
            pass

        self.disable_negative_production = disable_negative_production
        self.disable_installer_account_use = False

        self.is_receiving_realtime_data = False

        # Per-CT-type detection, set by detect_model() from /ivp/meters.
        self.production_ct_enabled = False
        self.consumption_ct_enabled = False

        self._store = store
        self._store_data = {}
        self._store_update_pending = False

        # A DPEL change is a read-modify-write of all settings, so changes
        # must not overlap.
        self._dpel_lock = asyncio.Lock()

    def register_url(
        self,
        attr,
        url,
        cache=10,
        installer_required=False,
        optional=False,
        critical=True,
    ):
        self.uri_registry[attr] = {
            "url": url,
            "cache_time": cache,
            "last_fetch": 0,
            "installer_required": installer_required,
            "optional": optional,
            "critical": critical,
            "failures": 0,
        }
        setattr(self, attr, None)
        return self.uri_registry[attr]

    def _clear_endpoint_cache(self, attr):
        if attr not in self.uri_registry:
            return

        # Setting last_fetch to 0 ensures it will be fetched upon next run
        self.uri_registry[attr]["last_fetch"] = 0

    @property
    def _token(self):
        return self._store_data.get("token", "")

    @_token.setter
    def _token(self, token_value):
        self._store_data["token"] = token_value
        self._store_update_pending = True

    def _auth_log_context(self):
        """Describe the auth sent with a request, without credential values."""
        header = "bearer" if self._authorization_header else "none"
        cookies = list(self._cookies) if self._cookies else []
        return f"(auth header: {header}, cookies: {cookies})"

    async def _sync_store(self, load=False):
        if (self._store and not self._store_data) or load:
            self._store_data = await self._store.async_load() or {}

        if self._store and self._store_update_pending:
            self._store_update_pending = False
            await self._store.async_save(self._store_data)

    @property
    def async_client(self):
        """Return the httpx client."""
        return self._async_client or httpx.AsyncClient(verify=False)

    async def _update_endpoint(self, attr, url, only_on_success=False):
        """Update a property from an endpoint."""
        if url.startswith("https://"):
            formatted_url = url.format(self.host)
            response = await self._async_fetch_with_retry(
                formatted_url, follow_redirects=False
            )
            if not only_on_success or response.status_code == 200:
                setattr(self, attr, response)
        else:
            data = FileData(url)
            setattr(self, attr, data)

    async def _async_fetch_with_retry(self, url, **kwargs):
        """Fetch the url, retrying once on a 401 after refreshing auth.

        Transport errors are not retried here: the endpoint failure is
        counted per cycle and retried on the next update run instead.
        """
        _LOGGER.debug(
            "HTTP GET Attempt #1: %s %s",
            url,
            self._auth_log_context(),
        )
        async with self.async_client as client:
            resp = await client.get(
                url,
                headers=self._authorization_header,
                cookies=self._cookies,
                timeout=30,
                **kwargs,
            )
            if resp.status_code != 401:
                _LOGGER.debug("Fetched from %s: %s: %s", url, resp, resp.text)
                return resp

            _LOGGER.debug("Received 401 from Envoy; refreshing auth and retrying")
            await self._renew_session()

            _LOGGER.debug(
                "HTTP GET Attempt #2: %s %s",
                url,
                self._auth_log_context(),
            )
            async with self.async_client as client:
                resp = await client.get(
                    url,
                    headers=self._authorization_header,
                    cookies=self._cookies,
                    timeout=30,
                    **kwargs,
                )
                _LOGGER.debug("Fetched from %s: %s: %s", url, resp, resp.text)
                return resp

    async def _renew_session(self):
        """Replace a session that was rejected by the Envoy.

        Serialized with the other authentication flows, so the token and
        cookies are never refreshed concurrently.
        """
        async with self._auth_lock:
            # Fall back to a fresh enphase token when the session can't be
            # restored with the current one.
            if not await self._refresh_token_cookies(force=True):
                await self._get_enphase_token()

    async def _async_write(self, send, url, **kwargs):
        """Change a setting on the Envoy, and raise when it was not accepted.

        :param send: self._async_post or self._async_put
        """
        resp = await send(url, **kwargs)
        if resp.status_code == 401:
            _LOGGER.debug("Received 401 from Envoy; refreshing auth and retrying")
            await self._renew_session()
            resp = await send(url, **kwargs)

        if not 200 <= resp.status_code < 300:
            raise EnvoyError(
                f"The Envoy did not accept the change on {url}: "
                f"HTTP {resp.status_code} {resp.text[:200]}".rstrip()
            )
        return resp

    def _require_endpoint(self, endpoint):
        """Raise when a setting is not available on this Envoy or account."""
        if getattr(self, endpoint) is None:
            raise EnvoyError(
                f"{endpoint} is not available on this Envoy or with this account"
            )

    async def _async_post(self, url, data=None, **kwargs):
        _LOGGER.debug("HTTP POST Attempt: %s", url)
        _LOGGER.debug("HTTP POST Data: %s", data)
        try:
            async with self.async_client as client:
                resp = await client.post(
                    url,
                    headers=self._authorization_header,
                    cookies=self._cookies,
                    data=data,
                    timeout=30,
                    **kwargs,
                )
                _LOGGER.debug("HTTP POST %s: %s: %s", url, resp, resp.text)
                _LOGGER.debug("HTTP POST cookies received: %s", list(resp.cookies))
                return resp
        except httpx.TransportError as e:
            _LOGGER.debug("TransportError: %s", e)
            raise

    async def _async_put(self, url, data, **kwargs):
        _LOGGER.debug("HTTP PUT Attempt: %s %s", url, self._auth_log_context())
        _LOGGER.debug("HTTP PUT Data: %s", data)
        try:
            async with self.async_client as client:
                resp = await client.put(
                    url,
                    headers=self._authorization_header,
                    cookies=self._cookies,
                    json=data,
                    timeout=30,
                    **kwargs,
                )
                _LOGGER.debug("HTTP PUT %s: %s: %s", url, resp, resp.text)
                return resp
        except httpx.TransportError as e:
            _LOGGER.debug("TransportError: %s", e)
            raise

    async def _fetch_entrez_token(self):
        """
        Try to fetch the token json from Entrez
        :return:
        """
        _LOGGER.debug("Fetching Entrez token")
        async with self.async_client as client:
            # login to Enlighten
            payload_login = {
                "username": self.enlighten_user,
                "password": self.enlighten_pass,
            }
            login_resp = await client.post(
                ENTREZ_LOGIN_URL, data=payload_login, timeout=30
            )
            if login_resp.status_code >= 400:
                raise EnlightenError("Could not authenticate via Entrez")

            # now that we're in a logged in session, we can request the installer token
            payload_token = {
                "serialNum": self.enlighten_serial_num,
            }
            token_resp = await client.post(
                ENTREZ_TOKEN_URL,
                data=payload_token,
                timeout=30,
                cookies=login_resp.cookies,
            )
            if token_resp.status_code != 200:
                raise EnlightenError("Could not get Entrez token")

            match = re.search(
                r"<textarea[^>]*>(.*?)</textarea>", token_resp.text, re.DOTALL
            )
            if match:
                token = match.group(1).strip()
                if token.startswith("Error"):
                    raise EnlightenError("Could not get Entrez token")
            else:
                raise EnlightenError("Could not get Entrez token")

            return token

    async def _fetch_enlighten_token(self):
        """
        Try to fetch the token json from Enlighten API
        :return:
        """
        _LOGGER.debug("Fetching Enlighten token")
        async with self.async_client as client:
            # login to Enlighten
            payload_login = {
                "user[email]": self.enlighten_user,
                "user[password]": self.enlighten_pass,
            }
            resp = await client.post(
                ENLIGHTEN_LOGIN_URL, data=payload_login, timeout=30
            )
            if resp.status_code >= 400:
                raise EnlightenError("Could not authenticate via Enlighten")

            # now that we're in a logged in session, we can request the installer token
            login_data = resp.json()
            payload_token = {
                "session_id": login_data["session_id"],
                "serial_num": self.enlighten_serial_num,
                "username": self.enlighten_user,
            }
            resp = await client.post(
                ENLIGHTEN_TOKEN_URL, json=payload_token, timeout=30
            )
            if resp.status_code != 200:
                raise EnlightenError("Could not get Enlighten token")
            return resp.text

    async def _get_enphase_token(self):
        if self.token_source == "manual":
            await self._use_manual_token()
            return

        if self.token_source == "enlighten":
            self._token = await self._fetch_enlighten_token()
            _LOGGER.debug("Received Enlighten token")
        else:
            self._token = await self._fetch_entrez_token()
            _LOGGER.debug("Received Entrez token")

        if self._is_enphase_token_expired(self._token):
            raise EnlightenError("Just received token already expired")

        if self.token_type != "installer":
            _LOGGER.warning(
                "Received token is of type %s, disabling installer account usage",
                self.token_type,
            )
            self.disable_installer_account_use = True

        if self._is_enphase_token_expired(self._token):
            raise EnlightenError("Just received token already expired")

        # this is normally owner or installer
        _LOGGER.debug("TOKEN TYPE: %s", self.token_type)

        await self._refresh_token_cookies()

    async def _use_manual_token(self):
        """Use the token supplied by the user; it cannot be refreshed."""
        if not self.manual_token:
            raise ManualTokenError("No token supplied")
        try:
            expired = self._is_enphase_token_expired(
                self.manual_token, use_buffer=False
            )
        except (EnlightenError, KeyError, TypeError, ValueError, OverflowError) as err:
            # Undecodable token, or a missing / non-numeric "exp" claim.
            raise ManualTokenError("Supplied token is not a valid token") from err
        if expired:
            raise ManualTokenError("Supplied token has expired")

        self._token = self.manual_token
        if self.token_type != "installer":
            self.disable_installer_account_use = True
        _LOGGER.debug("Using manually supplied token of type %s", self.token_type)

        if not await self._refresh_token_cookies(force=True):
            self._raise_manual_token_check_failure()

    def _raise_manual_token_check_failure(self):
        """Classify a failed Envoy check of the manually supplied token."""
        if self._jwt_check_status in (401, 403):
            raise ManualTokenError("Supplied token was rejected by the Envoy")
        raise EnvoyError(f"Envoy token check failed with HTTP {self._jwt_check_status}")

    async def _refresh_token_cookies(self, force=False):
        """
        Refresh the client's cookie with the token (if valid)

        :param force: mint a new session even if cookies exist for this
            token (used when a request was rejected with 401)
        :returns True if cookie refreshed, False if it couldn't be
        """
        if not force and self._cookies_token == self._token:
            # Cookies were already minted for this exact token. Minting a new
            # Envoy session on every poll cycle is wasteful and can invalidate
            # other active sessions (e.g. the realtime stream) on firmwares
            # that limit concurrent sessions per user.
            _LOGGER.debug("Session cookies already present for this token")
            return True

        # Create HTTP Header
        self._authorization_header = {"Authorization": "Bearer " + self._token}

        # Fetch the Enphase Token status from the local Envoy
        token_validation = await self._async_post(
            ENDPOINT_URL_CHECK_JWT.format(self.host)
        )
        self._jwt_check_status = token_validation.status_code

        if token_validation.status_code == 200:
            # set the cookies for future clients
            self._cookies = token_validation.cookies
            self._cookies_token = self._token

            # search for all cookies with session in the name (sessionId, session_id, etc)
            session_cookies = [k for k in self._cookies if "session" in k.lower()]
            if len(session_cookies) > 0:
                # We have a session id, so let's drop the auth header
                # to prevent any lookups for authentication (if any)
                _LOGGER.debug(
                    "We got a session cookie (%s), empty the auth header",
                    ",".join(session_cookies),
                )
                self._authorization_header = {}
            return True

        # token not valid if we get here
        return False

    def _is_enphase_token_expired(self, token, use_buffer=True):
        try:
            decode = jwt.decode(
                token, options={"verify_signature": False}, algorithms="ES256"
            )
        except jwt.exceptions.DecodeError:
            raise EnlightenError("Invalid token received")

        if decode.get("enphaseUser", None) is not None:
            self.token_type = decode["enphaseUser"]  # owner or installer
            _LOGGER.debug("TOKEN TYPE: %s", self.token_type)

        exp_epoch = decode["exp"]
        # allow a buffer so we can try and grab it sooner
        if use_buffer:
            exp_epoch -= self.token_refresh_buffer_seconds
        exp_time = datetime.datetime.fromtimestamp(exp_epoch, tz=datetime.UTC)
        if datetime.datetime.now(tz=datetime.UTC) < exp_time:
            _LOGGER.debug("Token expires at: %s", exp_time)
            return False
        else:
            _LOGGER.debug("Token expired on: %s", exp_time)
            return True

    def _seconds_until_token_refresh(self):
        """Seconds until the token crosses its proactive refresh threshold."""
        decode = jwt.decode(
            self._token, options={"verify_signature": False}, algorithms="ES256"
        )
        return decode["exp"] - self.token_refresh_buffer_seconds - time.time()

    async def recover_stream_session(self):
        """Re-authenticate after the realtime stream was rejected (HTTP 401).

        Forces a fresh Envoy session; falls back to a full cloud token fetch
        when the current token itself is refused by the Envoy. Never raises:
        the stream loop will simply retry and report again if it keeps
        failing.
        """
        # Intentionally broad: a background recovery path must not take
        # down the stream loop with an unexpected error.
        try:
            await self._renew_session()
        except Exception as e:  # noqa: BLE001
            _LOGGER.error("Stream re-authentication failed: %s", e)

    async def init_authentication(self):
        # Serialize authentication: the realtime stream task, the update
        # coordinator and the background token refresh loop share this
        # reader and must never refresh the token or cookies concurrently.
        async with self._auth_lock:
            _LOGGER.debug("Checking token")
            # Check if a token has already been retrieved
            if self._token == "":
                _LOGGER.debug("Found empty token")
                await self._get_enphase_token()
            elif self.token_source == "manual" and self._token != self.manual_token:
                # A cached token from an earlier configuration must never
                # override the token the user supplied.
                _LOGGER.debug("Cached token differs from supplied token")
                await self._get_enphase_token()
            else:
                _LOGGER.debug("Token is populated")
                if self._is_enphase_token_expired(self._token, use_buffer=False):
                    _LOGGER.debug("Found Expired token - Retrieving new token")
                    await self._get_enphase_token()
                else:
                    # Token is still valid (the background refresh loop keeps
                    # it fresh); just refresh the session cookies.
                    if (
                        not await self._refresh_token_cookies()
                        and self.token_source == "manual"
                    ):
                        self._raise_manual_token_check_failure()

    async def _token_refresh_step(self):
        """One iteration of the proactive refresh loop.

        Returns the number of seconds to wait before checking again.
        """
        async with self._auth_lock:
            if not self._token or self._is_enphase_token_expired(self._token):
                await self._get_enphase_token()
            return max(self._seconds_until_token_refresh(), 1)

    async def run_token_refresh_loop(self):
        """Keep the Enphase token fresh, independent of the data polling.

        Runs as a background task: when a refresh fails, data polling
        continues on the current cookies and the refresh is retried.
        A manually supplied token cannot be refreshed, so there is no loop.
        """
        if self.token_source == "manual":
            return
        while True:
            try:
                delay = await self._token_refresh_step()
            except asyncio.CancelledError:
                raise
            # Intentionally broad: this background loop must survive any
            # error and keep retrying; polling continues meanwhile.
            except Exception as e:  # noqa: BLE001
                _LOGGER.warning(
                    "Proactive token refresh failed (%s), retrying in %s seconds",
                    e,
                    TOKEN_REFRESH_RETRY_SECONDS,
                )
                delay = TOKEN_REFRESH_RETRY_SECONDS
            await asyncio.sleep(delay)

    def _process_stream_line(self, line, meter_callback):
        """Parse one SSE line from /stream/meter and dispatch the reading."""
        line = line.rstrip("\r")
        if not line.startswith("data:"):
            return

        payload = line[5:].strip()
        try:
            reading = json.loads(payload)
        except JSONDecodeError:
            _LOGGER.debug("Unable to decode json line: %s", payload)
            return

        if meter_callback:
            try:
                meter_callback(StreamData(reading))
            except Exception:
                _LOGGER.exception("Unable to execute callback")
                raise
        else:
            print(StreamData(reading))

    async def stream_reader(self, meter_callback=None):
        # First, login, etc, make sure we have a token.
        try:
            await self.init_authentication()
        except ManualTokenError as e:
            # Only the user can supply a new token, and that reloads the entry.
            _LOGGER.warning("Realtime stream authentication failed: %s", e)
            return False
        # Intentionally broad: a temporary authentication failure must not
        # permanently stop the realtime updates.
        except Exception as e:  # noqa: BLE001
            _LOGGER.warning(
                "Realtime stream authentication failed (%s), reconnecting", e
            )
            return True

        if not self.is_metering_enabled or self.endpoint_type != ENVOY_MODEL_M:
            _LOGGER.debug(
                "Metering is not enabled or endpoint type '%s' not supported",
                self.endpoint_type,
            )
            return False

        # Now we're either authenticated, or execution stopped.
        url = ENDPOINT_URL_STREAM.format(self.host)
        _LOGGER.debug("Connecting to %s", url)

        # Use a dedicated client with timeouts appropriate for SSE streaming.
        # The Envoy normally sends data every few seconds; 60s without any
        # bytes means the connection is stale and should be recycled.
        stream_timeout = httpx.Timeout(connect=10.0, read=60.0, write=10.0, pool=10.0)
        stream_client = httpx.AsyncClient(verify=False, timeout=stream_timeout)

        try:
            _LOGGER.debug(
                "HTTP GET stream: %s %s",
                url,
                self._auth_log_context(),
            )
            async with stream_client.stream(
                "GET",
                url,
                headers=self._authorization_header,
                cookies=self._cookies,
            ) as response:
                if response.status_code == 404:
                    await response.aread()
                    _LOGGER.warning(
                        "Could not load the stream, HTTP 404: %s",
                        response.text,
                    )
                    # Endpoint does not exist on this Envoy: stop reconnection.
                    return False

                if response.status_code == 401:
                    await response.aread()
                    _LOGGER.warning(
                        "The Envoy rejected the realtime stream session "
                        "(HTTP 401); re-authenticating and reconnecting"
                    )
                    await self.recover_stream_session()
                    # Session was rejected, not the stream itself: retry.
                    return True

                if response.status_code != 200:
                    await response.aread()
                    _LOGGER.warning(
                        "Error while fetching meter stream; HTTP %s: %s",
                        response.status_code,
                        response.text,
                    )
                    return True  # keep retrying.

                self.is_receiving_realtime_data = True
                _LOGGER.info("Connected to /stream/meter, receiving realtime data")

                buffer = ""
                async for chunk in response.aiter_text():
                    # TCP chunks are not line-aligned: a single event can be
                    # split across chunks, or several events can arrive in
                    # one chunk. Buffer and split on newlines instead of
                    # requiring every chunk to start with "data:".
                    buffer += chunk
                    while "\n" in buffer:
                        line, buffer = buffer.split("\n", 1)
                        self._process_stream_line(line, meter_callback)
                # Flush any trailing event without a final newline
                self._process_stream_line(buffer, meter_callback)

            return True
        except httpx.ReadTimeout:
            _LOGGER.warning(
                "Stream read timeout — no data received for %.0fs, reconnecting",
                stream_timeout.read,
            )
        except httpx.HTTPError as e:
            # Routine disconnects (Envoy reboot, network blip); recovered by
            # the reconnect loop in __init__.py, so no traceback needed.
            _LOGGER.warning("Realtime data connection lost (%s), reconnecting", e)
        except Exception:
            _LOGGER.exception("Unexpected realtime data error")
        finally:
            _LOGGER.debug("Stopped reading realtime data")
            self.is_receiving_realtime_data = False
            await stream_client.aclose()

        # A dropped connection is recoverable: keep reconnecting.
        return True

    async def update_endpoints(self, endpoints=None):
        """Update one or more endpoints, and set the appropriate class attribute.

        If no endpoint provided, then it will determine the endpoints based on the EnvoyData class.
        If a endpoint is provided, it needs to be a list of registered endpoints"""
        if endpoints is None:
            endpoints = self.data.required_endpoints | self.required_endpoints

        _LOGGER.debug("Updating endpoints %s", endpoints)
        for endpoint in endpoints:
            endpoint_settings = self.uri_registry.get(endpoint)

            _LOGGER.debug("VALIDATING ENDPOINT %s", endpoint)
            if endpoint_settings is None:
                _LOGGER.error("No settings found for uri %s", endpoint)
                continue

            if endpoint_settings["optional"] and endpoint in self.disabled_endpoints:
                _LOGGER.debug(
                    "Skipping update of disabled %s: %s",
                    endpoint,
                    endpoint_settings["url"],
                )
                continue

            if endpoint_settings["installer_required"] and (
                self.token_type != "installer" or self.disable_installer_account_use
            ):
                _LOGGER.debug(
                    "Skipping installer endpoint %s (got token %s and "
                    "disabled installer use: %s)",
                    endpoint,
                    self.token_type,
                    self.disable_installer_account_use,
                )
                continue

            endpoint_settings.setdefault("last_fetch", 0)
            time_since_last_fetch = time.time() - endpoint_settings["last_fetch"]
            if time_since_last_fetch > endpoint_settings["cache_time"]:
                _LOGGER.debug(
                    "UPDATING ENDPOINT %s: %s", endpoint, endpoint_settings["url"]
                )
                endpoint_settings["last_fetch"] = time.time()
                try:
                    await self._update_endpoint(
                        attr=endpoint,
                        url=endpoint_settings["url"],
                    )
                except httpx.HTTPError as err:
                    failures = endpoint_settings.get("failures", 0) + 1
                    endpoint_settings["failures"] = failures
                    # Make sure a failing endpoint is retried on the next
                    # cycle instead of waiting for its cache time.
                    endpoint_settings["last_fetch"] = 0

                    if failures < MAX_ENDPOINT_FAILURES:
                        # Temporary failure; keep serving the previous value
                        # and continue with the next endpoint.
                        _LOGGER.warning(
                            "Error updating endpoint %s (%s), keeping previous value: %s",
                            endpoint,
                            endpoint_settings["url"],
                            err,
                        )
                        continue

                    if not endpoint_settings["critical"]:
                        # The values of this endpoint do not depend on a
                        # successful fetch, so the other entities must not
                        # suffer from it. Report it once.
                        _LOGGER.log(
                            logging.WARNING
                            if failures == MAX_ENDPOINT_FAILURES
                            else logging.DEBUG,
                            "Endpoint %s failed %s times in a row, continuing without it: %s",
                            endpoint,
                            failures,
                            err,
                        )
                        continue

                    # Persistent failure; abort the update so entities report
                    # unavailable instead of stale data indefinitely.
                    _LOGGER.warning(
                        "Endpoint %s failed %s times in a row, giving up this cycle",
                        endpoint,
                        failures,
                    )
                    raise
                else:
                    endpoint_settings["failures"] = 0
                _LOGGER.debug(
                    "FETCHING ENDPOINT %s TOOK %.4f seconds",
                    endpoint,
                    time.time() - endpoint_settings["last_fetch"],
                )
            else:
                _LOGGER.debug(
                    "Skipping update of %s: last fetch: %s, cache time: %s",
                    endpoint,
                    endpoint_settings["last_fetch"],
                    endpoint_settings["cache_time"],
                )

            if self.data:
                self.data.set_endpoint_data(endpoint, getattr(self, endpoint))

    async def get_data(self, get_inverters=True):
        """
        Fetch data from the endpoint and if inverters selected default
        to fetching inverter data.
        """
        await self.init_authentication()

        if not self.endpoint_type:
            await self.detect_model()

        if not self.get_inverters or not get_inverters:
            return

        # Fetch inverter status and stuff, raise exception if unauthorized.
        await self.update_endpoints()  # fetch all remaining endpoints

        # The power state of the microinverters is reported per device,
        # so it needs a request per microinverter.
        await self.update_inverter_power()

        # Set boolean that initial update has completed. This will cause
        # the dataclass to all None results, and possibly discarding some
        # endpoints to be polled.
        self.data.initial_update_finished = True

        if self.endpoint_meters and self.endpoint_meters.status_code == 401:
            self.endpoint_meters.raise_for_status()

    @property
    def all_values(self):
        def iter():
            for key, val in self.data.all_values.items():
                if key.startswith("production"):
                    yield key, self.process_production_value(val)
                else:
                    yield key, val

        return dict(iter())

    @property
    def is_metering_enabled(self):
        """Realtime metering is available when any CT type is installed."""
        return self.production_ct_enabled or self.consumption_ct_enabled

    @property
    def supports_dpel(self):
        """DPEL (Dynamic PEL) is only available on a metered Envoy with a CT.

        The Envoy only reports the DPEL values once DPEL has been enabled,
        so the availability of the DPEL controls is based on the detected
        Envoy model instead of the reported values.
        """
        return isinstance(self.data, EnvoyMeteredWithCT)

    async def detect_model(self):
        """Method to determine if the Envoy supports consumption values or only production."""
        # Fetch required endpoints for model detection
        await self.update_endpoints(["endpoint_info", "endpoint_meters"])

        if (
            self.endpoint_info
            and self.endpoint_info.status_code == 200
            and self.data._resolve_path("endpoint_info.envoy_info.device.imeter")
            == "true"
        ):
            self.endpoint_type = ENVOY_MODEL_M

            # It is a metered Envoy; detect each CT type separately, so CT
            # endpoints and realtime metering are only used for the types
            # that are actually installed.
            meters = self.data._resolve_path("endpoint_meters", default=[])
            if not isinstance(meters, list):
                meters = [meters]

            def _enabled(measurement_types):
                return any(
                    m.get("state") == "enabled"
                    and m.get("measurementType") in measurement_types
                    for m in meters
                    if isinstance(m, dict)
                )

            self.production_ct_enabled = _enabled({"production"})
            # Installing a consumption CT provides both total-consumption
            # and net-consumption meters.
            self.consumption_ct_enabled = _enabled(
                {"total-consumption", "net-consumption"}
            )

            if self.production_ct_enabled:
                self.data = EnvoyMeteredWithCT(self)
            else:
                self.data = EnvoyMetered(self)

        else:
            await self.update_endpoints(["endpoint_production_v1"])
            if (
                self.endpoint_production_v1
                and self.endpoint_production_v1.status_code == 200
            ):
                self.endpoint_type = ENVOY_MODEL_S
                self.data = EnvoyStandard(self)

        if not self.endpoint_type:
            raise EnvoyError(
                "Could not connect or determine Envoy model. "
                + "Check that the device is up at 'https://"
                + self.host
                + "'."
            )

    async def get_full_serial_number(self):
        """Method to get the Envoy serial number.
        Used once upon initialization or upon adding component into homeassistant"""
        response = await self._async_fetch_with_retry(
            f"https://{self.host}/info.xml",
            follow_redirects=True,
        )
        if not response.text:
            return None
        if "<sn>" in response.text:
            return response.text.split("<sn>")[1].split("</sn>")[0]

    def create_connect_errormessage(self):
        """Create error message if unable to connect to Envoy"""
        return (
            "Unable to connect to Envoy. "
            + "Check that the device is up at 'http://"
            + self.host
            + "'."
        )

    def create_json_errormessage(self):
        """Create error message if unable to parse JSON response"""
        return (
            "Got a response from '"
            + self.host
            + "', but metric could not be found. "
            + "Maybe your model of Envoy doesn't "
            + "support the requested metric."
        )

    def process_production_value(self, production):
        if not self.disable_negative_production or production is None:
            # return production as is (which is the default)
            return production

        # a limited negative production should not show (each relay uses about 3.5 watt,
        # so lets make sure we can add up to 4 relays)
        # If you have the CT the wrong way it will count negative, so if the negative
        # is too big, we should show that value regardless, so the end user is able to
        # see and detect this CT placement error.
        return 0 if -15 < production < 0 else production

    async def production(self):
        return self.process_production_value(self.data.get("production"))

    async def production_l1(self):
        return self.process_production_value(self.data.get("production_l1"))

    async def production_l2(self):
        return self.process_production_value(self.data.get("production_l2"))

    async def production_l3(self):
        return self.process_production_value(self.data.get("production_l3"))

    async def set_production_power(self, power_on):
        self._require_endpoint("endpoint_production_power")
        formatted_url = ENVOY_ENDPOINTS["production_power"]["url"].format(self.host)
        power_forced_off = 0 if power_on else 1
        await self._async_write(
            self._async_put,
            formatted_url,
            data={"length": 1, "arr": [power_forced_off]},
        )
        # Make sure the next poll will update the endpoint.
        self._clear_endpoint_cache("endpoint_production_power")

    async def _fetch_inverter_power(self, serial_number, ctrl_eid):
        """Fetch the power mode of a single microinverter."""
        formatted_url = ENDPOINT_URL_MOD_POWER.format(self.host, ctrl_eid)
        response = await self._async_fetch_with_retry(formatted_url)
        if response.status_code != 200:
            raise EnvoyError(
                f"Failed fetching power state of inverter {serial_number}: "
                f"{response.status_code}"
            )

        power_forced_off = bool(response.json().get("powerForcedOff"))
        return {
            "ctrl_eid": ctrl_eid,
            "power_forced_off": power_forced_off,
            "power_on": not power_forced_off,
        }

    async def update_inverter_power(self):
        """Update the power state of every microinverter.

        The Envoy reports the power mode per device, so every microinverter
        needs its own request. The control eids of the microinverters are
        taken from the device list on the /ivp/mod endpoint.
        """
        if self.token_type != "installer" or self.disable_installer_account_use:
            return

        ctrl_eids = self.data.get("inverter_ctrl_eids") or {}
        if not ctrl_eids:
            return

        results = await asyncio.gather(
            *(
                self._fetch_inverter_power(serial_number, device.get("ctrl_eid"))
                for serial_number, device in ctrl_eids.items()
            ),
            return_exceptions=True,
        )

        inverter_power = {}
        for (serial_number, _), result in zip(ctrl_eids.items(), results):
            if isinstance(result, Exception):
                _LOGGER.warning(
                    "Error fetching power state of inverter %s: %s",
                    serial_number,
                    result,
                )
                # Keep the previous state, so a temporary failure does not
                # make the switch unavailable.
                previous = self.inverter_power.get(serial_number)
                if previous:
                    inverter_power[serial_number] = previous
                continue

            inverter_power[serial_number] = result

        self.inverter_power = inverter_power

    async def set_inverter_power(self, serial_number, power_on):
        """Force the production of a single microinverter on or off."""
        inverter = self.inverter_power.get(serial_number)
        if not inverter:
            raise EnvoyError(f"Unknown inverter {serial_number}")

        formatted_url = ENDPOINT_URL_MOD_POWER.format(self.host, inverter["ctrl_eid"])
        power_forced_off = 0 if power_on else 1
        await self._async_write(
            self._async_put,
            formatted_url,
            data={"length": 1, "arr": [power_forced_off]},
        )

        # Update the state right away, so the switch reflects the change
        # without waiting for the next poll.
        inverter["power_forced_off"] = not power_on
        inverter["power_on"] = power_on
        self.inverter_power[serial_number] = inverter

    def default_dpel_slew_rate(self):
        """Recommended DPEL slew rate: 0.5% of installed AC capacity per second.

        Enphase EMEA guidance for Dynamic PEL (per VDE-AR-N 4105:2018,
        section 5.7.4.1) specifies a power ramp between 0.33% and 0.66% of
        the installed inverter capacity, with 0.5% suggested when the grid
        operator does not specify a value. E.g. 250 W/s for a 50 kWp system.
        """
        total_capacity = sum(
            int(inverter.get("maxReportWatts") or 0)
            for inverter in (self.data.get("inverter_production") or {}).values()
        )
        if total_capacity:
            return round(total_capacity * 0.005)
        return 100

    @property
    def _reported_dpel_settings(self):
        """The DPEL settings the Envoy reports; empty when it reports none."""
        payload = self.data.data.get("endpoint_dpel")
        settings = (
            payload.get("dynamic_pel_settings") if isinstance(payload, dict) else None
        )
        if not isinstance(settings, dict):
            return {}
        return {
            key: settings[key] for key in DPEL_DEFAULTS if settings.get(key) is not None
        }

    @property
    def dpel_is_assumed(self):
        """True when the DPEL state is not confirmed by the Envoy.

        The endpoint may never report the settings: it needs an installer
        token, it can be disabled in the options, and the Envoy itself leaves
        the settings out until DPEL has been configured.
        """
        response = self.endpoint_dpel
        return (
            "enable" not in self._reported_dpel_settings
            or (response is not None and response.status_code != 200)
            or self.uri_registry["endpoint_dpel"]["failures"] >= MAX_ENDPOINT_FAILURES
        )

    @property
    def dpel_settings(self):
        """The current DPEL settings.

        A value reported by the Envoy wins, then the last known value, then
        the default. The last known values are kept in the store, so they
        survive a restart. "enable" is only remembered as long as the Envoy
        does not report it: once it did, a missing value means disabled.
        """
        reported = self._reported_dpel_settings
        known = self._store_data.get("dpel", {})
        updated = {**known, **reported}
        if "enable" in reported:
            del updated["enable"]
        if updated != known:
            self._store_data["dpel"] = updated
            self._store_update_pending = True

        return {**DPEL_DEFAULTS, **updated, **reported}

    async def set_dpel(self, enable=None, watt=None, slew=None, export_limit=None):
        """Set DPEL settings, always posting the full dynamic_pel_settings dict.

        Only the provided fields change; the others keep their current value
        (or their default when no value is known yet). The change is always
        sent, also when the Envoy never reported any DPEL settings.
        """
        async with self._dpel_lock:
            settings = self.dpel_settings
            if enable is not None:
                settings["enable"] = enable
            if export_limit is not None:
                settings["export_limit"] = export_limit
            if watt is not None:
                settings["limit_value_W"] = watt
            if slew is not None:
                settings["slew_rate"] = slew

            settings = {
                "enable": bool(settings["enable"]),
                "export_limit": bool(settings["export_limit"]),
                "limit_value_W": float(settings["limit_value_W"]),
                "slew_rate": float(
                    settings["slew_rate"] or self.default_dpel_slew_rate()
                ),
                "enable_dynamic_limiting": settings["enable_dynamic_limiting"],
            }
            resp = await self._async_write(
                self._async_post,
                ENVOY_ENDPOINTS["dpel"]["url"].format(self.host),
                data=json.dumps(
                    {
                        "dynamic_pel_settings": settings,
                        "filename": "site_settings",
                        "version": "00.00.01",
                    }
                ),
            )

            # Apply the accepted settings right away, so a next change builds
            # on them instead of on the values of the last poll.
            if "enable" in self._reported_dpel_settings:
                self.data.data["endpoint_dpel"] = {"dynamic_pel_settings": settings}
            else:
                self._store_data["dpel"] = settings
                self._store_update_pending = True

            # Make sure the next poll will update the endpoint.
            self._clear_endpoint_cache("endpoint_dpel")

        await self._sync_store()
        return resp

    async def enable_dpel(self, watt, slew=None, export_limit=True):
        await self.set_dpel(
            enable=True, watt=watt, slew=slew, export_limit=export_limit
        )

    async def disable_dpel(self):
        await self.set_dpel(enable=False)

    async def set_grid_profile(self, profile_id):
        self._require_endpoint("endpoint_installer_agf")
        resp = await self._async_write(
            self._async_put,
            ENDPOINT_URL_INSTALLER_AGF_SET_PROFILE.format(self.host),
            data={"selected_profile": profile_id},
        )
        if "accepted" not in resp.text:
            raise EnvoyError(
                f"Failed setting grid profile: {resp.json().get('message')} - {resp.json().get('reason')}"
            )

        self._clear_endpoint_cache("endpoint_installer_agf")
        return resp

    async def upload_grid_profile(self, file):
        self._require_endpoint("endpoint_installer_agf")
        loop = asyncio.get_running_loop()
        content = await loop.run_in_executor(None, read_file_as_bytes, file)
        resp = await self._async_write(
            self._async_post,
            ENDPOINT_URL_INSTALLER_AGF_UPLOAD_PROFILE.format(self.host),
            files={"file": content},
        )
        message = resp.json().get("message")
        if message != "success":
            raise EnvoyError(f"Failed uploading grid profile: {message}")

        self._clear_endpoint_cache("endpoint_installer_agf")
        return resp

    async def set_storage(self, storage_key, storage_value):
        self._require_endpoint("endpoint_admin_tariff")
        # Change a copy, so a rejected change does not show up as the current
        # state.
        tariff = copy.deepcopy(self.data.get("tariff"))
        tariff["storage_settings"][storage_key] = storage_value

        await self._async_write(
            self._async_put,
            ENVOY_ENDPOINTS["admin_tariff"]["url"].format(self.host),
            data={"tariff": tariff},
        )
        # Make sure the next poll will update the endpoint.
        self._clear_endpoint_cache("endpoint_admin_tariff")

    async def set_pvlimit(self, enable=None, pct=None):
        """Set PV limit, POSTing both enable and percentage in one request.

        The Envoy rejects a payload missing either key, so both values are
        always sent: the given value for the changed setting and the last
        known value (or its default) for the other.
        """
        self._require_endpoint("endpoint_pvlimit")
        formatted_url = ENVOY_ENDPOINTS["pvlimit"]["url"].format(self.host)
        current_enable = self.data.get("pvlimit_enable")
        current_pct = self.data.get("pvlimit_pct")
        data = {
            "enable": bool(current_enable) if current_enable is not None else False,
            "pv_limit_pct": int(current_pct) if current_pct is not None else 100,
        }
        if enable is not None:
            data["enable"] = bool(enable)
        if pct is not None:
            data["pv_limit_pct"] = int(pct)
        resp = await self._async_write(self._async_post, formatted_url, json=data)
        # Make sure the next poll will update the endpoint.
        self._clear_endpoint_cache("endpoint_pvlimit")
        return resp

    async def set_pvlimit_enable(self, enable):
        """Enable/disable the PV limit, keeping the current percentage."""
        await self.set_pvlimit(enable=enable)

    def run_stream(self):
        print("Reading stream...")
        loop = asyncio.get_event_loop()
        self.data = EnvoyMeteredWithCT(self)
        self.endpoint_type = ENVOY_MODEL_M
        loop.run_until_complete(
            asyncio.gather(self.stream_reader(), return_exceptions=False)
        )

    async def get_data_loop(self, no_url_cache_loop=False):
        # We iterate multiple times to see if the url caching works.
        await self.get_data()
        if no_url_cache_loop:
            return

        print("First get_data cycle completed, waiting 10 secs for second cycle.")
        await asyncio.sleep(10)
        await self.get_data()

        print("Second get_data cycle completed, waiting 10 secs for final cycle.")
        await asyncio.sleep(10)
        await self.get_data()
