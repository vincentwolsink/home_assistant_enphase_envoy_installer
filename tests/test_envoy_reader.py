"""Tests for EnvoyReader data parsing using file-based test data.

Imports envoy_reader directly to avoid pulling in the full homeassistant
dependency tree (same pattern as test_stream_staleness.py).
"""

import asyncio
import contextlib
import importlib
import json
import logging
import os
import sys
import time
from types import ModuleType
from unittest.mock import AsyncMock, MagicMock

import httpx
import jwt
import pytest

TEST_DATA_DIR = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "test_data",
    "envoy_metered",
)

# ---- Import envoy_reader directly, bypassing __init__.py ----

_pkg_name = "custom_components.enphase_envoy"

if _pkg_name not in sys.modules:
    pkg = ModuleType(_pkg_name)
    pkg.__path__ = ["custom_components/enphase_envoy"]
    pkg.__package__ = _pkg_name
    sys.modules[_pkg_name] = pkg

for sub in ("const", "envoy_endpoints"):
    full = f"{_pkg_name}.{sub}"
    if full not in sys.modules:
        sys.modules[full] = MagicMock()

spec = importlib.util.spec_from_file_location(
    f"{_pkg_name}.envoy_reader",
    "custom_components/enphase_envoy/envoy_reader.py",
    submodule_search_locations=[],
)
envoy_reader_mod = importlib.util.module_from_spec(spec)
sys.modules[f"{_pkg_name}.envoy_reader"] = envoy_reader_mod
spec.loader.exec_module(envoy_reader_mod)

EnvoyReader = envoy_reader_mod.EnvoyReader
EnvoyData = envoy_reader_mod.EnvoyData
EnvoyStandard = envoy_reader_mod.EnvoyStandard
EnvoyMetered = envoy_reader_mod.EnvoyMetered
EnvoyMeteredWithCT = envoy_reader_mod.EnvoyMeteredWithCT
StreamData = envoy_reader_mod.StreamData
parse_devstatus = envoy_reader_mod.parse_devstatus
parse_devicedata = envoy_reader_mod.parse_devicedata
merge_metersdata = envoy_reader_mod.merge_metersdata
FileData = envoy_reader_mod.FileData
EnvoyError = envoy_reader_mod.EnvoyError
ENVOY_MODEL_M = envoy_reader_mod.ENVOY_MODEL_M
ENVOY_MODEL_S = envoy_reader_mod.ENVOY_MODEL_S
EnlightenError = envoy_reader_mod.EnlightenError
ManualTokenError = envoy_reader_mod.ManualTokenError

ENDPOINTS = {}
for fname in os.listdir(TEST_DATA_DIR):
    if fname.startswith("endpoint_") and fname.endswith((".json", ".xml")):
        key = fname.replace("endpoint_", "").replace(".json", "").replace(".xml", "")
        ENDPOINTS[key] = os.path.join(TEST_DATA_DIR, fname)

# Aliases so code-expected endpoints resolve to test data files
ENDPOINTS["admin_tariff"] = os.path.join(
    TEST_DATA_DIR, "endpoint_admin_lib_tariff.json"
)
ENDPOINTS["installer_agf"] = os.path.join(
    TEST_DATA_DIR, "endpoint_installer_agf_index_json.json"
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def make_reader(token_type="owner"):
    reader = EnvoyReader(
        host="192.168.1.1",
        inverters=True,
        enlighten_user="test@example.com",
        enlighten_pass="test_pass",
        enlighten_serial_num="999999900879",
    )
    reader._authorization_header = {"Authorization": "Bearer test"}
    reader._cookies = {}
    reader.token_type = token_type

    reader.uri_registry = {}
    for key, url in ENDPOINTS.items():
        reader.register_url(
            f"endpoint_{key}",
            url=url,
            cache=0,
            installer_required=False,
            optional=False,
        )

    return reader


def load_all(reader):
    for attr, settings in reader.uri_registry.items():
        resp = FileData(settings["url"])
        setattr(reader, attr, resp)
        if reader.data:
            reader.data.set_endpoint_data(attr, resp)


# ===========================================================================
# Model detection
# ===========================================================================


class TestModelDetection:
    def test_info_has_meter_flag(self):
        reader = make_reader()
        data = EnvoyStandard(reader)
        resp = FileData(ENDPOINTS["info"])
        data.set_endpoint_data("endpoint_info", resp)
        assert data.get("has_integrated_meter") == "true"


# ===========================================================================
# EnvoyMeteredWithCT data
# ===========================================================================


class TestEnvoyMeteredWithCT:
    """EnvoyMeteredWithCT overrides production paths to use production_report."""

    def _setup(self, token_type="owner"):
        reader = make_reader(token_type)
        reader.data = EnvoyMeteredWithCT(reader)
        load_all(reader)
        return reader

    def test_production_from_report(self):
        r = self._setup()
        assert r.data.get("production") == 3366.764

    def test_daily_production_from_eim(self):
        r = self._setup()
        assert r.data.get("daily_production") == 21430.12

    def test_lifetime_production_from_report(self):
        r = self._setup()
        assert r.data.get("lifetime_production") == 1820876.754

    def test_voltage_from_report(self):
        r = self._setup()
        assert r.data.get("voltage") == 248.761

    def test_frequency(self):
        r = self._setup()
        assert r.data.get("frequency") == 50.00

    def test_power_factor(self):
        r = self._setup()
        assert r.data.get("power_factor") == 0.99

    def test_ampere(self):
        r = self._setup()
        assert r.data.get("ampere") == 13.691

    def test_apparent_power(self):
        r = self._setup()
        assert r.data.get("apparent_power") == 3406.287

    def test_reactive_power(self):
        r = self._setup()
        assert r.data.get("reactive_power") == 283.013

    def test_production_power_on(self):
        r = self._setup(token_type="installer")
        assert r.data.get("production_power") is True

    def test_meters_readings(self):
        r = self._setup()
        readings = r.data.get("meters_readings")
        assert isinstance(readings, list)
        assert len(readings) >= 3
        eids = {m["eid"] for m in readings}
        assert 704643328 in eids
        assert 704643584 in eids
        assert 704643840 in eids

    def test_consumption(self):
        r = self._setup()
        assert r.data.get("consumption") == 3441.236
        assert r.data.get("daily_consumption") == 1820822.12
        assert r.data.get("lifetime_consumption") == 1820822.12

    def test_consumption_l1(self):
        r = self._setup()
        assert r.data.get("consumption_l1") == 3441.236

    def test_net_consumption_none(self):
        r = self._setup()
        assert r.data.get("net_consumption") is None

    @pytest.mark.parametrize("phase", ["l2", "l3"])
    def test_phase_production_none_for_missing_phases(self, phase):
        r = self._setup()
        assert r.data.get(f"production_{phase}") is None

    def test_l1_phase_values(self):
        r = self._setup()
        assert r.data.get("production_l1") == 3366.764
        assert r.data.get("voltage_l1") == 248.761
        assert r.data.get("ampere_l1") == 13.691
        assert r.data.get("frequency_l1") == 50.0
        assert r.data.get("apparent_power_l1") == 3406.287
        assert r.data.get("reactive_power_l1") == 283.013
        assert r.data.get("power_factor_l1") == 0.99


# ===========================================================================
# EnvoyMetered (without CT)
# ===========================================================================


class TestEnvoyMetered:
    """EnvoyMetered uses production_json / pdm_energy for production."""

    def _setup(self):
        reader = make_reader()
        reader.data = EnvoyMetered(reader)
        load_all(reader)
        return reader

    def test_production_from_inverters(self):
        r = self._setup()
        assert r.data.get("production") == 2642

    def test_daily_production_from_pdm(self):
        r = self._setup()
        assert r.data.get("daily_production") == 14291

    def test_lifetime_production_from_inverters(self):
        r = self._setup()
        assert r.data.get("lifetime_production") == 836653

    def test_voltage(self):
        r = self._setup()
        assert r.data.get("voltage") == 248.393

    @staticmethod
    def _ct(measurement_type, volts, active=1):
        return {
            "type": "eim",
            "measurementType": measurement_type,
            "activeCount": active,
            "rmsVoltage": sum(volts),
            "lines": [{"rmsVoltage": v} for v in volts],
        }

    def _voltage_reader(self, production=None, consumption=()):
        r = make_reader()
        r.data = EnvoyMetered(r)
        r.data.data = {
            "endpoint_production_json": {
                "production": [{"type": "inverters", "wNow": 0}]
                + ([production] if production else []),
                "consumption": list(consumption),
            }
        }
        return r

    def test_voltage_prefers_production_ct(self):
        r = self._voltage_reader(
            production=self._ct("production", [230.1, 231.1]),
            consumption=[self._ct("net-consumption", [229.0, 228.0])],
        )
        assert r.data.get("voltage") == pytest.approx(461.2)
        assert r.data.get("voltage_l1") == 230.1
        assert r.data.get("voltage_l2") == 231.1

    def test_voltage_production_ct_only(self):
        r = self._voltage_reader(production=self._ct("production", [230.1]))
        assert r.data.get("voltage") == 230.1
        assert r.data.get("voltage_l1") == 230.1
        assert r.data.get("voltage_l2") is None

    def test_voltage_falls_back_to_net_consumption_ct(self):
        r = self._voltage_reader(
            production=self._ct("production", [0.0], active=0),
            consumption=[
                self._ct("total-consumption", [228.0, 227.0]),
                self._ct("net-consumption", [229.0, 228.5]),
            ],
        )
        assert r.data.get("voltage") == 457.5
        assert r.data.get("voltage_l1") == 229.0
        assert r.data.get("voltage_l2") == 228.5
        assert r.data.get("voltage_l3") is None

    def test_voltage_falls_back_to_total_consumption_ct(self):
        r = self._voltage_reader(
            consumption=[
                self._ct("total-consumption", [228.0]),
                self._ct("net-consumption", [229.0], active=0),
            ],
        )
        assert r.data.get("voltage") == 228.0
        assert r.data.get("voltage_l1") == 228.0

    def test_voltage_none_without_any_ct(self):
        r = self._voltage_reader()
        assert r.data.get("voltage") is None
        assert r.data.get("voltage_l1") is None

    def test_consumption(self):
        r = self._setup()
        assert r.data.get("consumption") == 3441.236
        assert r.data.get("daily_consumption") == 1820822.12
        assert r.data.get("lifetime_consumption") == 1820822.12

    def test_consumption_l1(self):
        r = self._setup()
        assert r.data.get("consumption_l1") == 3441.236

    def test_net_consumption_none(self):
        r = self._setup()
        assert r.data.get("net_consumption") is None


# ===========================================================================
# Inverter data
# ===========================================================================


class TestInverterData:
    def _setup(self):
        reader = make_reader()
        reader.data = EnvoyMeteredWithCT(reader)
        load_all(reader)
        return reader

    def test_inverter_production_count(self):
        r = self._setup()
        invs = r.data.get("inverter_production")
        assert len(invs) == 14
        assert "999999913010" in invs
        assert invs["999999913010"]["lastReportWatts"] == 252

    def test_inverter_production_total_watts(self):
        r = self._setup()
        invs = r.data.get("inverter_production")
        total = sum(i["lastReportWatts"] for i in invs.values())
        assert total == 3321

    def test_inverter_info_count(self):
        r = self._setup()
        info = r.data.get("inverter_info")
        assert len(info) == 14
        assert "999999913010" in info

    def test_inverter_info_fields(self):
        r = self._setup()
        info = r.data.get("inverter_info")["999999913010"]
        assert info["img_pnum_running"] == "520-00082-r01-v04.27.04"
        assert info["part_num"] == "800-01736-r02"
        assert info["producing"] is True
        assert info["communicating"] is True

    def test_inverter_device_data_count(self):
        r = self._setup()
        dd = r.data.get("inverter_device_data")
        assert len(dd) == 12
        assert "999999913010" in dd

    def test_inverter_device_data_fields(self):
        r = self._setup()
        inv = r.data.get("inverter_device_data")["999999913010"]
        assert inv["type"] == "pcu"
        assert inv["sn"] == "999999913010"
        assert inv["active"] is True
        assert inv["gone"] is False
        assert inv["watts"] == 104
        assert inv["watts_max"] == 220
        assert inv["watt_hours_today"] == 59
        assert inv["temperature"] == 8
        assert inv["dc_voltage"] == 36.203
        assert inv["dc_current"] == 3.398
        assert inv["ac_voltage"] == 233.125
        assert inv["ac_current"] == 0.514
        assert inv["ac_frequency"] == 49.982
        assert inv["rssi"] == 104
        assert inv["issi"] == 66
        assert inv["lifetime_power"] == pytest.approx(752759.4, rel=0.01)
        assert inv["conversion_error"] == 0
        assert inv["conversion_error_cycles"] == 0
        assert inv["last_reading_interval"] == 908
        assert inv["last_reading"] == 1738574464

    def test_inverter_device_data_watt_hours(self):
        r = self._setup()
        inv = r.data.get("inverter_device_data")["999999913010"]
        assert inv["watt_hours_today"] == 59
        assert inv["watt_hours_yesterday"] == 1072
        assert inv["watt_hours_week"] == 4453

    def test_pcu_availability(self):
        r = make_reader(token_type="installer")
        r.data = EnvoyMeteredWithCT(r)
        load_all(r)
        val = r.data.get("pcu_availability")
        assert val is not None
        assert "999999913010" in val
        assert val["999999913010"] == 5


# ===========================================================================
# Relay data
# ===========================================================================


class TestRelayData:
    def _setup(self):
        reader = make_reader()
        reader.data = EnvoyMeteredWithCT(reader)
        load_all(reader)
        return reader

    def test_relay_info_count(self):
        r = self._setup()
        info = r.data.get("relay_info")
        assert len(info) == 2
        assert "999999968177" in info

    def test_relay_info_fields(self):
        r = self._setup()
        relay = r.data.get("relay_info")["999999968177"]
        assert relay["dev_type"] == 12
        assert relay["part_num"] == "800-00598-r04"
        assert relay["relay"] == "closed"
        assert relay["line1-connected"] is True
        assert relay["line2-connected"] is False
        assert relay["communicating"] is True
        assert relay["img_pnum_running"] == "520-00086-r01-v02.12.07"

    def test_relay_device_data_count(self):
        r = self._setup()
        dd = r.data.get("relay_device_data")
        assert len(dd) == 1
        assert "999999968177" in dd

    def test_relay_device_data_fields(self):
        r = self._setup()
        relay = r.data.get("relay_device_data")["999999968177"]
        assert relay["type"] == "nsrb"
        assert relay["sn"] == "999999968177"
        assert relay["temperature"] == 21
        assert relay["voltage_l1"] == 231.220
        assert relay["voltage_l2"] == 1.640
        assert relay["voltage_l3"] == 0.0
        assert relay["frequency"] == 49.976
        assert relay["state_change_count"] == 1


# ===========================================================================
# Battery data
# ===========================================================================


class TestBatteryData:
    def _setup(self):
        reader = make_reader()
        reader.data = EnvoyMeteredWithCT(reader)
        load_all(reader)
        return reader

    def test_battery_count(self):
        r = self._setup()
        bats = r.data.get("batteries")
        assert len(bats) == 3
        assert "999999995065" in bats

    def test_battery_fields(self):
        r = self._setup()
        b = r.data.get("batteries")["999999995065"]
        assert b["part_num"] == "830-01760-r46"
        assert b["percentFull"] == 20
        assert b["temperature"] == 20
        assert b["encharge_capacity"] == 3500
        assert b["encharge_available_energy"] == 700.0
        assert b["communicating"] is True
        assert b["operating"] is True
        assert b["led_status"] == 17

    def test_battery_report_date_formatted(self):
        r = self._setup()
        b = r.data.get("batteries")["999999995065"]
        assert b["report_date"] is not None
        assert "2024" in b["report_date"]

    def test_batteries_power(self):
        r = self._setup()
        power = r.data.get("batteries_power")
        assert len(power) == 3
        assert power["999999995065"]["real_power_mw"] == 179000

    def test_aggregated_battery_metrics(self):
        r = self._setup()
        assert r.data.get("agg_batteries_power") == 552
        assert r.data.get("agg_batteries_soc") == 89
        assert r.data.get("agg_batteries_capacity") == 10500
        assert r.data.get("agg_batteries_available_energy") == 9345

    def test_battery_firmware(self):
        r = self._setup()
        b = r.data.get("batteries")["999999995065"]
        assert b["img_pnum_running"] == "2.6.5973_rel/22.11"


# ===========================================================================
# Grid, storage, tariff
# ===========================================================================


class TestGridAndStorage:
    def _setup(self, token_type="owner"):
        reader = make_reader(token_type)
        reader.data = EnvoyMeteredWithCT(reader)
        load_all(reader)
        return reader

    def test_grid_profile(self):
        r = self._setup(token_type="installer")
        assert r.data.get("grid_profile") == "EN 50549-1:2019 RfG E02 Netherlands:1.3.2"

    def test_grid_profiles_available(self):
        r = self._setup(token_type="installer")
        assert isinstance(r.data.get("grid_profiles_available"), list)

    def test_polling_interval(self):
        r = self._setup(token_type="installer")
        assert r.data.get("polling_interval") == 900

    def test_storage_mode(self):
        r = self._setup()
        assert r.data.get("storage_mode") == "self-consumption"

    def test_storage_reserved_soc(self):
        r = self._setup()
        assert r.data.get("storage_reserved_soc") == 0

    def test_storage_charge_from_grid(self):
        r = self._setup()
        assert r.data.get("storage_charge_from_grid") is False

    def test_tariff(self):
        r = self._setup()
        t = r.data.get("tariff")
        assert t["currency"]["code"] == "EUR"
        assert t["storage_settings"]["mode"] == "self-consumption"

    def test_grid_status_closed(self):
        r = self._setup()
        assert r.data.get("grid_status") is True


# ===========================================================================
# DPEL
# ===========================================================================


class TestDPEL:
    def _setup(self):
        reader = make_reader(token_type="installer")
        reader.data = EnvoyMeteredWithCT(reader)
        load_all(reader)
        return reader

    def test_dpel_enabled(self):
        r = self._setup()
        assert r.data.get("dpel_enabled") is True

    def test_dpel_limit(self):
        r = self._setup()
        assert r.data.get("dpel_limit") == 50.0

    def test_dpel_mode_export(self):
        r = self._setup()
        assert r.data.get("dpel_mode") == "Export"

    def test_dpel_values_fall_back_to_cached_when_disabled(self):
        r = self._setup()
        assert r.data.get("dpel_limit") == 50.0
        assert r.data.get("dpel_mode") == "Export"

        # When DPEL is disabled the Envoy omits limit_value_W and
        # export_limit, so the last known values must be kept.
        r.data.data["endpoint_dpel"] = {
            "dynamic_pel_settings": {
                "enable": False,
                "filename": "site_settings",
                "version": "00.00.01",
            }
        }
        assert r.data.get("dpel_enabled") is False
        assert r.data.get("dpel_limit") == 50.0
        assert r.data.get("dpel_mode") == "Export"

    def test_dpel_values_use_defaults_when_never_seen(self):
        r = self._setup()
        r.data.data = {}
        r.data.data["endpoint_dpel"] = {"dynamic_pel_settings": {"enable": False}}
        assert r.data.get("dpel_enabled") is False
        assert r.data.get("dpel_limit") == 0.0
        assert r.data.get("dpel_mode") == "Production"

    def test_dpel_enabled_is_false_when_settings_are_not_reported(self):
        # The Envoy only reports the dynamic_pel_settings once DPEL has been
        # enabled, so a missing value means DPEL is not enabled.
        r = self._setup()
        r.data.data["endpoint_dpel"] = {
            "filename": "site_settings",
            "version": "00.00.01",
        }
        assert r.data.get("dpel_enabled") is False
        assert r.data.get("dpel_limit") == 0.0
        assert r.data.get("dpel_mode") == "Production"

    def test_dpel_endpoint_is_still_polled_when_not_enabled(self):
        # The endpoint has to be polled to detect that DPEL got enabled
        # (also from the Envoy itself).
        r = self._setup()
        r.data.data["endpoint_dpel"] = {"dynamic_pel_settings": {"enable": False}}
        r.data.initial_update_finished = True
        r.data._required_endpoints = None

        assert "endpoint_dpel" in r.data.required_endpoints


class TestDpelAvailability:
    """The DPEL controls are based on the detected Envoy model."""

    def test_metered_with_ct_supports_dpel(self):
        reader = make_reader()
        reader.data = EnvoyMeteredWithCT(reader)
        assert reader.supports_dpel is True

    def test_metered_without_ct_does_not_support_dpel(self):
        reader = make_reader()
        reader.data = EnvoyMetered(reader)
        assert reader.supports_dpel is False

    def test_standard_does_not_support_dpel(self):
        reader = make_reader()
        reader.data = EnvoyStandard(reader)
        assert reader.supports_dpel is False


class TestSetDpel:
    def _setup(self):
        r = make_reader(token_type="installer")
        r.data = EnvoyMeteredWithCT(r)
        load_all(r)
        return r

    @pytest.mark.asyncio
    async def test_set_dpel_watt_keeps_current_values(self):
        r = self._setup()
        r._async_post = AsyncMock(return_value=httpx.Response(200))

        await r.set_dpel(watt=1000)

        r._async_post.assert_awaited_once()
        url, kwargs = r._async_post.call_args
        assert url[0] == "https://192.168.1.1/ivp/ss/dpel"
        payload = json.loads(kwargs["data"])
        assert payload["dynamic_pel_settings"] == {
            "enable": True,
            "export_limit": True,
            "limit_value_W": 1000.0,
            "slew_rate": 50.0,
            "enable_dynamic_limiting": False,
        }

    @pytest.mark.asyncio
    async def test_set_dpel_uses_defaults_when_data_missing(self):
        r = self._setup()
        r.data.data = {}
        r._async_post = AsyncMock(return_value=httpx.Response(200))

        await r.set_dpel(enable=True, watt=500)

        _, kwargs = r._async_post.call_args
        payload = json.loads(kwargs["data"])
        assert payload["dynamic_pel_settings"]["enable"] is True
        assert payload["dynamic_pel_settings"]["limit_value_W"] == 500.0
        assert payload["dynamic_pel_settings"]["export_limit"] is False
        assert payload["dynamic_pel_settings"]["slew_rate"] == float(
            r.default_dpel_slew_rate()
        )

    @pytest.mark.asyncio
    async def test_set_dpel_clears_endpoint_cache(self):
        r = self._setup()
        r._async_post = AsyncMock(return_value=httpx.Response(200))
        r.uri_registry["endpoint_dpel"]["last_fetch"] = 1234

        await r.set_dpel(enable=False)

        assert r.uri_registry["endpoint_dpel"]["last_fetch"] == 0

    @pytest.mark.asyncio
    async def test_enable_dpel(self):
        r = self._setup()
        r._async_post = AsyncMock(return_value=httpx.Response(200))

        await r.enable_dpel(watt=200, slew=100, export_limit=False)

        _, kwargs = r._async_post.call_args
        payload = json.loads(kwargs["data"])
        assert payload["dynamic_pel_settings"]["enable"] is True
        assert payload["dynamic_pel_settings"]["limit_value_W"] == 200.0
        assert payload["dynamic_pel_settings"]["slew_rate"] == 100.0
        assert payload["dynamic_pel_settings"]["export_limit"] is False

    @pytest.mark.asyncio
    async def test_enable_dpel_uses_default_slew_rate(self):
        r = self._setup()
        r.data.data = {}
        r._async_post = AsyncMock(return_value=httpx.Response(200))

        await r.enable_dpel(watt=200, export_limit=False)

        _, kwargs = r._async_post.call_args
        payload = json.loads(kwargs["data"])
        assert payload["dynamic_pel_settings"]["slew_rate"] == float(
            r.default_dpel_slew_rate()
        )

    def test_default_dpel_slew_rate_scales_with_capacity(self):
        r = self._setup()
        # 14 inverters x 297 W => 4158 W, 0.5%/s => 21 W/s
        assert r.default_dpel_slew_rate() == 21

    def test_default_dpel_slew_rate_fallback_without_capacity(self):
        r = self._setup()
        r.data.data = {}
        assert r.default_dpel_slew_rate() == 100

    @pytest.mark.asyncio
    async def test_disable_dpel(self):
        r = self._setup()
        r._async_post = AsyncMock(return_value=httpx.Response(200))

        await r.disable_dpel()

        payload = json.loads(r._async_post.call_args.kwargs["data"])
        assert payload["dynamic_pel_settings"]["enable"] is False


class TestDpelNeverReported:
    """The DPEL controls work when the endpoint never reported anything."""

    def _setup(self, store=None):
        r = make_reader(token_type="installer")
        r.data = EnvoyMeteredWithCT(r)
        r._store = store
        r._async_post = AsyncMock(return_value=httpx.Response(200))
        assert r.endpoint_dpel is None
        return r

    @staticmethod
    def _sent(r):
        return json.loads(r._async_post.call_args.kwargs["data"])[
            "dynamic_pel_settings"
        ]

    @staticmethod
    def _report(r, payload, status=200):
        r.endpoint_dpel = httpx.Response(
            status, json=payload, request=httpx.Request("GET", "https://x/ivp/ss/dpel")
        )
        r.data.set_endpoint_data("endpoint_dpel", r.endpoint_dpel)

    def test_defaults_are_assumed(self):
        r = self._setup()
        assert r.dpel_is_assumed is True
        assert r.data.get("dpel_enabled") is False
        assert r.data.get("dpel_limit") == 0.0
        assert r.data.get("dpel_mode") == "Production"

    @pytest.mark.asyncio
    async def test_every_change_is_sent_and_builds_on_the_previous(self):
        r = self._setup()

        await r.set_dpel(watt=800)
        await r.set_dpel(export_limit=True)
        await r.set_dpel(slew=40)
        await r.set_dpel(enable=True)

        assert r._async_post.await_count == 4
        assert self._sent(r) == {
            "enable": True,
            "export_limit": True,
            "limit_value_W": 800.0,
            "slew_rate": 40.0,
            "enable_dynamic_limiting": False,
        }
        assert r.data.get("dpel_enabled") is True
        assert r.data.get("dpel_limit") == 800.0
        assert r.data.get("dpel_mode") == "Export"
        assert r.dpel_is_assumed is True

    @pytest.mark.asyncio
    async def test_concurrent_changes_do_not_overwrite_each_other(self):
        r = self._setup()

        async def slow_post(*args, **kwargs):
            await asyncio.sleep(0)
            return httpx.Response(200)

        r._async_post = AsyncMock(side_effect=slow_post)
        await asyncio.gather(
            r.set_dpel(enable=True), r.set_dpel(watt=800), r.set_dpel(export_limit=True)
        )

        sent = self._sent(r)
        assert (sent["enable"], sent["limit_value_W"], sent["export_limit"]) == (
            True,
            800.0,
            True,
        )

    @pytest.mark.asyncio
    async def test_changes_build_on_each_other_when_reported(self):
        # Without a poll in between the second change used to send the old limit
        r = self._setup()
        load_all(r)

        await r.set_dpel(watt=800)
        await r.set_dpel(export_limit=False)

        assert self._sent(r)["limit_value_W"] == 800.0
        assert r.dpel_is_assumed is False

    @pytest.mark.asyncio
    async def test_empty_or_failing_report_keeps_the_sent_state(self):
        r = self._setup()
        await r.set_dpel(enable=True, watt=800)

        self._report(r, {"filename": "site_settings", "version": "00.00.01"})
        assert r.data.get("dpel_enabled") is True
        self._report(r, {}, status=404)
        assert r.data.get("dpel_enabled") is True
        assert r.data.get("dpel_limit") == 800.0
        assert r.dpel_is_assumed is True

    @pytest.mark.asyncio
    async def test_report_wins_from_the_sent_state(self):
        r = self._setup()
        await r.set_dpel(enable=True, watt=800)

        self._report(r, {"dynamic_pel_settings": {"enable": False}})

        assert r.data.get("dpel_enabled") is False
        assert r.data.get("dpel_limit") == 800.0
        assert r.dpel_is_assumed is False

        # The Envoy did report, so the earlier sent state must not come back.
        self._report(r, {})
        assert r.data.get("dpel_enabled") is False

    @pytest.mark.asyncio
    async def test_sent_state_survives_a_restart(self):
        store = AsyncMock()
        r = self._setup(store)
        r._store_data = {"token": "abc"}
        await r.set_dpel(enable=True, watt=800, export_limit=True)
        saved = json.loads(json.dumps(store.async_save.call_args.args[0]))
        assert saved["token"] == "abc"

        store.async_load.return_value = saved
        r = self._setup(store)
        await r._sync_store(load=True)

        assert r.data.get("dpel_enabled") is True
        assert r.data.get("dpel_limit") == 800.0
        assert r.data.get("dpel_mode") == "Export"

    @pytest.mark.asyncio
    async def test_refused_change_raises_and_keeps_the_state(self):
        r = self._setup()
        r._async_post = AsyncMock(return_value=httpx.Response(403))

        with pytest.raises(EnvoyError, match="403"):
            await r.set_dpel(enable=True, watt=800)

        assert r.data.get("dpel_enabled") is False
        assert r.data.get("dpel_limit") == 0.0

    @pytest.mark.asyncio
    async def test_expired_session_is_renewed_and_change_resent(self):
        r = self._setup()
        r._refresh_token_cookies = AsyncMock(return_value=True)
        r._async_post = AsyncMock(
            side_effect=[httpx.Response(401), httpx.Response(200)]
        )

        await r.set_dpel(enable=True)

        r._refresh_token_cookies.assert_awaited_once_with(force=True)
        assert r._async_post.await_count == 2
        assert r.data.get("dpel_enabled") is True

    @pytest.mark.asyncio
    async def test_failing_endpoint_does_not_abort_the_update(self):
        r = self._setup()
        r.uri_registry["endpoint_dpel"]["critical"] = False
        r._update_endpoint = AsyncMock(side_effect=httpx.ReadTimeout("timed out"))

        for _ in range(5):
            await r.update_endpoints(["endpoint_dpel"])

        assert r.uri_registry["endpoint_dpel"]["failures"] == 5
        assert r.dpel_is_assumed is True


# ===========================================================================
# PV Limit
# ===========================================================================


class TestSetPvLimit:
    def _setup(self):
        r = make_reader(token_type="installer")
        r.data = EnvoyMeteredWithCT(r)
        load_all(r)
        return r

    @pytest.mark.asyncio
    async def test_set_pvlimit_sends_both_values(self):
        r = self._setup()
        r._async_post = AsyncMock(return_value=httpx.Response(200))

        await r.set_pvlimit(enable=True, pct=50)

        r._async_post.assert_awaited_once()
        url, kwargs = r._async_post.call_args
        assert url[0] == "https://192.168.1.1/ivp/sc/pvlimit"
        assert kwargs["json"] == {"enable": True, "pv_limit_pct": 50}

    @pytest.mark.asyncio
    async def test_set_pvlimit_enable_keeps_current_pct(self):
        r = self._setup()
        r._async_post = AsyncMock(return_value=httpx.Response(200))

        await r.set_pvlimit_enable(True)

        _, kwargs = r._async_post.call_args
        assert kwargs["json"] == {"enable": True, "pv_limit_pct": 100}

    @pytest.mark.asyncio
    async def test_set_pvlimit_pct_keeps_current_enable(self):
        r = self._setup()
        r._async_post = AsyncMock(return_value=httpx.Response(200))

        await r.set_pvlimit(pct=75)

        _, kwargs = r._async_post.call_args
        assert kwargs["json"] == {"enable": False, "pv_limit_pct": 75}

    @pytest.mark.asyncio
    async def test_set_pvlimit_always_sends_both_keys(self):
        r = self._setup()
        r._async_post = AsyncMock(return_value=httpx.Response(200))

        await r.set_pvlimit(enable=True)

        _, kwargs = r._async_post.call_args
        assert kwargs["json"] == {"enable": True, "pv_limit_pct": 100}

    @pytest.mark.asyncio
    async def test_set_pvlimit_uses_defaults_when_data_missing(self):
        r = self._setup()
        r.data.data = {}
        r._async_post = AsyncMock(return_value=httpx.Response(200))

        await r.set_pvlimit(enable=False)

        _, kwargs = r._async_post.call_args
        assert kwargs["json"] == {"enable": False, "pv_limit_pct": 100}

        await r.set_pvlimit(pct=20)

        _, kwargs = r._async_post.call_args
        assert kwargs["json"] == {"enable": False, "pv_limit_pct": 20}

    @pytest.mark.asyncio
    async def test_set_pvlimit_clears_endpoint_cache(self):
        r = self._setup()
        r._async_post = AsyncMock(return_value=httpx.Response(200))
        r.uri_registry["endpoint_pvlimit"]["last_fetch"] = 1234

        await r.set_pvlimit(enable=False, pct=10)

        assert r.uri_registry["endpoint_pvlimit"]["last_fetch"] == 0


# ===========================================================================
# Per inverter power (production) control
# ===========================================================================


class FakeResponse:
    def __init__(self, status_code=200, payload=None):
        self.status_code = status_code
        self._payload = payload if payload is not None else {}

    def json(self):
        return self._payload


class TestInverterPower:
    def _setup(self, token_type="installer"):
        r = make_reader(token_type=token_type)
        r.data = EnvoyMeteredWithCT(r)
        load_all(r)
        return r

    def test_ctrl_eids_only_contain_microinverters(self):
        r = self._setup()
        ctrl_eids = r.data.get("inverter_ctrl_eids")
        assert set(ctrl_eids) == {
            "999999913010",
            "999999913012",
            "999999912750",
        }
        assert ctrl_eids["999999913010"]["ctrl_eid"] == 1099999312

    @pytest.mark.asyncio
    async def test_update_inverter_power_fetches_every_microinverter(self):
        r = self._setup()
        requested = []

        async def fake_fetch(url, **kwargs):
            requested.append(url)
            return FakeResponse(payload={"powerForcedOff": False})

        r._async_fetch_with_retry = fake_fetch

        await r.update_inverter_power()

        assert sorted(requested) == [
            "https://192.168.1.1/ivp/mod/1099999312/mode/power",
            "https://192.168.1.1/ivp/mod/1099999314/mode/power",
            "https://192.168.1.1/ivp/mod/1099999316/mode/power",
        ]
        assert r.inverter_power["999999913010"]["power_on"] is True
        assert r.inverter_power["999999913010"]["power_forced_off"] is False
        assert r.all_values["inverter_power"]["999999913010"]["power_on"] is True

    @pytest.mark.asyncio
    async def test_update_inverter_power_reports_forced_off(self):
        r = self._setup()

        async def fake_fetch(url, **kwargs):
            return FakeResponse(payload={"powerForcedOff": True})

        r._async_fetch_with_retry = fake_fetch

        await r.update_inverter_power()

        assert r.inverter_power["999999913010"]["power_on"] is False
        assert r.inverter_power["999999913010"]["power_forced_off"] is True

    @pytest.mark.asyncio
    async def test_update_inverter_power_needs_installer_token(self):
        r = self._setup(token_type="owner")
        r._async_fetch_with_retry = AsyncMock()

        await r.update_inverter_power()

        r._async_fetch_with_retry.assert_not_awaited()
        assert r.inverter_power == {}

    @pytest.mark.asyncio
    async def test_update_inverter_power_keeps_previous_state_on_failure(self):
        r = self._setup()
        r.inverter_power = {
            "999999913010": {
                "ctrl_eid": 1099999312,
                "power_forced_off": False,
                "power_on": True,
            }
        }

        async def fake_fetch(url, **kwargs):
            raise httpx.ConnectError("connection failed")

        r._async_fetch_with_retry = fake_fetch

        await r.update_inverter_power()

        assert r.inverter_power["999999913010"]["power_on"] is True

    @pytest.mark.asyncio
    async def test_set_inverter_power_off(self):
        r = self._setup()
        r.inverter_power = {
            "999999913010": {
                "ctrl_eid": 1099999312,
                "power_forced_off": False,
                "power_on": True,
            }
        }
        r._async_put = AsyncMock(return_value=httpx.Response(200))

        await r.set_inverter_power("999999913010", False)

        url, kwargs = r._async_put.call_args
        assert url[0] == "https://192.168.1.1/ivp/mod/1099999312/mode/power"
        assert kwargs["data"] == {"length": 1, "arr": [1]}
        assert r.inverter_power["999999913010"]["power_on"] is False

    @pytest.mark.asyncio
    async def test_set_inverter_power_on(self):
        r = self._setup()
        r.inverter_power = {
            "999999913010": {
                "ctrl_eid": 1099999312,
                "power_forced_off": True,
                "power_on": False,
            }
        }
        r._async_put = AsyncMock(return_value=httpx.Response(200))

        await r.set_inverter_power("999999913010", True)

        _, kwargs = r._async_put.call_args
        assert kwargs["data"] == {"length": 1, "arr": [0]}
        assert r.inverter_power["999999913010"]["power_on"] is True

    @pytest.mark.asyncio
    async def test_set_inverter_power_unknown_inverter(self):
        r = self._setup()
        r._async_put = AsyncMock(return_value=httpx.Response(200))

        with pytest.raises(EnvoyError):
            await r.set_inverter_power("unknown", True)

        r._async_put.assert_not_awaited()


# ===========================================================================
# Envoy info
# ===========================================================================


class TestEnvoyInfo:
    def _setup(self):
        reader = make_reader()
        reader.data = EnvoyMeteredWithCT(reader)
        load_all(reader)
        return reader

    def test_serial_number(self):
        r = self._setup()
        assert r.data.get("serial_number") == "999999900879"

    def test_envoy_pn(self):
        r = self._setup()
        assert r.data.get("envoy_pn") == "800-00654-r08"

    def test_envoy_software(self):
        r = self._setup()
        assert r.data.get("envoy_software") == "D7.6.175"

    def test_envoy_info_dict(self):
        r = self._setup()
        info = r.data.get("envoy_info")
        assert info["pn"] == "800-00654-r08"
        assert info["software"] == "D7.6.175"
        assert info["model"] == "Metered (with CT)"

    def test_has_integrated_meter(self):
        r = self._setup()
        assert r.data.get("has_integrated_meter") == "true"

    def test_token_type(self):
        r = self._setup()
        assert r.data.get("token_type") == "owner"


# ===========================================================================
# all_values (full output dict)
# ===========================================================================


class TestAllValues:
    def _setup(self):
        reader = make_reader()
        reader.data = EnvoyMeteredWithCT(reader)
        load_all(reader)
        return reader

    def test_contains_all_expected_keys(self):
        r = self._setup()
        vals = r.all_values
        expected = {
            "production",
            "daily_production",
            "lifetime_production",
            "voltage",
            "envoy_info",
            "serial_number",
            "has_integrated_meter",
            "envoy_pn",
            "envoy_software",
            "batteries",
            "batteries_power",
            "agg_batteries_power",
            "agg_batteries_soc",
            "agg_batteries_capacity",
            "agg_batteries_available_energy",
            "inverter_production",
            "inverter_info",
            "inverter_device_data",
            "relay_device_data",
            "token_type",
        }
        for k in expected:
            assert k in vals, f"Missing: {k}"

    def test_production_not_negative(self):
        r = self._setup()
        r.disable_negative_production = True
        processed = r.process_production_value(r.data.get("production"))
        assert processed >= 0


# ===========================================================================
# set_endpoint_data
# ===========================================================================


class TestSetEndpointData:
    def test_json(self):
        reader = make_reader()
        data = EnvoyData(reader)
        resp = FileData(ENDPOINTS["production_json"])
        data.set_endpoint_data("endpoint_production_json", resp)
        assert (
            data.data["endpoint_production_json"]["production"][0]["type"]
            == "inverters"
        )

    def test_xml(self):
        reader = make_reader()
        data = EnvoyData(reader)
        resp = FileData(ENDPOINTS["info"])
        data.set_endpoint_data("endpoint_info", resp)
        assert (
            data.data["endpoint_info"]["envoy_info"]["device"]["sn"] == "999999900879"
        )

    def test_device_data_triggers_parse(self):
        reader = make_reader()
        data = EnvoyData(reader)
        resp = FileData(ENDPOINTS["device_data"])
        data.set_endpoint_data("endpoint_device_data", resp)
        assert "endpoint_device_data" in data.data
        assert len(data.data["endpoint_device_data"]) > 0

    def test_devstatus_triggers_parse(self):
        reader = make_reader()
        data = EnvoyData(reader)
        resp = FileData(ENDPOINTS["devstatus"])
        data.set_endpoint_data("endpoint_devstatus", resp)
        assert "endpoint_devstatus" in data.data
        assert len(data.data["endpoint_devstatus"]) > 0


# ===========================================================================
# process_production_value
# ===========================================================================


class TestProcessProductionValue:
    def test_positive_passes(self):
        r = make_reader()
        assert r.process_production_value(100) == 100

    def test_none_passes(self):
        r = make_reader()
        assert r.process_production_value(None) is None

    def test_disabled_returns_raw_negative(self):
        r = make_reader()
        r.disable_negative_production = False
        assert r.process_production_value(-5) == -5

    def test_small_negative_zeroed(self):
        r = make_reader()
        r.disable_negative_production = True
        assert r.process_production_value(-5) == 0

    def test_large_negative_passes(self):
        r = make_reader()
        r.disable_negative_production = True
        assert r.process_production_value(-20) == -20


# ===========================================================================
# Utility functions
# ===========================================================================


class TestParseDevstatus:
    def _load(self):
        with open(ENDPOINTS["devstatus"]) as f:
            return json.load(f)

    def test_returns_16_devices(self):
        result = parse_devstatus(self._load())
        assert len(result) == 16

    def test_includes_both_pcu_and_nsrb(self):
        result = parse_devstatus(self._load())
        types = {d["type"] for d in result}
        assert types == {"pcu", "nsrb"}

    def test_pcu_has_expected_fields(self):
        result = parse_devstatus(self._load())
        pcu = next(d for d in result if d["type"] == "pcu")
        assert "sn" in pcu
        assert "type" in pcu
        assert "temperature" in pcu
        assert "dc_voltage" in pcu
        assert "dc_current" in pcu
        assert "ac_voltage" in pcu
        assert "ac_power" in pcu
        assert "last_reading" in pcu
        assert "gone" in pcu

    def test_gone_field_negated(self):
        result = parse_devstatus(self._load())
        pcu = next(d for d in result if d["type"] == "pcu")
        assert pcu["gone"] is False


class TestParseDevicedata:
    def _load(self):
        with open(ENDPOINTS["device_data"]) as f:
            return json.load(f)

    def test_pcu_count(self):
        result = parse_devicedata(self._load())
        assert len([d for d in result if d["type"] == "pcu"]) == 12

    def test_nsrb_count(self):
        result = parse_devicedata(self._load())
        assert len([d for d in result if d["type"] == "nsrb"]) == 1

    def test_pcu_has_all_fields(self):
        result = parse_devicedata(self._load())
        pcu = next(d for d in result if d["type"] == "pcu")
        for f in (
            "sn",
            "watts",
            "watt_hours_today",
            "dc_voltage",
            "dc_current",
            "ac_voltage",
            "ac_current",
            "temperature",
            "rssi",
            "lifetime_power",
        ):
            assert f in pcu, f"Missing: {f}"

    def test_nsrb_fields(self):
        result = parse_devicedata(self._load())
        nsrb = next(d for d in result if d["type"] == "nsrb")
        assert nsrb["sn"] == "999999968177"
        assert nsrb["voltage_l1"] == 231.220
        assert nsrb["voltage_l2"] == 1.640
        assert nsrb["voltage_l3"] == 0.0


class TestMergeMetersdata:
    def test_updates_existing_eid(self):
        d1 = [{"eid": 1, "a": 1}, {"eid": 2, "a": 2}]
        d2 = [{"eid": 2, "b": 3}]
        result = merge_metersdata(d1, d2)
        assert len(result) == 2
        assert result[1]["b"] == 3

    def test_appends_new_eid(self):
        d1 = [{"eid": 1, "a": 1}]
        d2 = [{"eid": 2, "b": 2}]
        result = merge_metersdata(d1, d2)
        assert len(result) == 2

    def test_empty_source(self):
        result = merge_metersdata([], [{"eid": 1, "a": 1}])
        assert len(result) == 1

    def test_empty_addition(self):
        result = merge_metersdata([{"eid": 1, "a": 1}], [])
        assert len(result) == 1


class TestMetersStateMerge:
    """The "state" from /ivp/meters must survive whichever endpoint is fetched last (#363)."""

    METERS = (
        {
            "eid": 1,
            "state": "enabled",
            "measurementType": "net-consumption",
            "phaseCount": 1,
        },
        {"eid": 2, "state": "enabled", "measurementType": "storage", "phaseCount": 1},
    )

    @staticmethod
    def _readings(offset=0):
        return [
            {
                "eid": 1,
                "actEnergyRcvd": 100.0 + offset,
                "channels": [{"actEnergyRcvd": 100.0 + offset}],
            },
            {
                "eid": 2,
                "actEnergyRcvd": 200.0 + offset,
                "actEnergyDlvd": 300.0 + offset,
                "channels": [
                    {"actEnergyRcvd": 200.0 + offset, "actEnergyDlvd": 300.0 + offset}
                ],
            },
        ]

    @staticmethod
    def _response(path, payload):
        return httpx.Response(
            200, json=payload, request=httpx.Request("GET", f"https://envoy{path}")
        )

    def _set(self, data, endpoint, payload):
        path = (
            "/ivp/meters" if endpoint == "endpoint_meters" else "/ivp/meters/readings"
        )
        data.set_endpoint_data(endpoint, self._response(path, payload))

    def _assert_values(self, data, offset=0):
        assert data.get("lifetime_net_production") == 100.0 + offset
        assert data.get("lifetime_batteries_charged") == 200.0 + offset
        assert data.get("lifetime_batteries_discharged") == 300.0 + offset
        assert data.get("lifetime_batteries_charged_l1") == 200.0 + offset

    @pytest.mark.parametrize("readings_first", [True, False])
    def test_state_kept_regardless_of_order(self, readings_first):
        data = EnvoyMeteredWithCT(make_reader())
        for cycle in range(3):
            order = [
                ("endpoint_meters", self.METERS),
                ("endpoint_meters_readings", self._readings(cycle)),
            ]
            if readings_first:
                order.reverse()
            for endpoint, payload in order:
                self._set(data, endpoint, payload)
            self._assert_values(data, cycle)

    def test_readings_only_update_keeps_state(self):
        data = EnvoyMeteredWithCT(make_reader())
        self._set(data, "endpoint_meters", self.METERS)
        self._set(data, "endpoint_meters_readings", self._readings())
        self._set(data, "endpoint_meters_readings", self._readings(10))
        self._assert_values(data, 10)

    def test_raw_meters_not_mutated(self):
        data = EnvoyMeteredWithCT(make_reader())
        self._set(data, "endpoint_meters", self.METERS)
        self._set(data, "endpoint_meters_readings", self._readings())
        assert "actEnergyRcvd" not in data.data["endpoint_meters"][0]


# ===========================================================================
# Endpoint registration
# ===========================================================================


class TestEndpointRegistration:
    def test_all_endpoints_registered(self):
        reader = make_reader()
        expected = {f"endpoint_{k}" for k in ENDPOINTS}
        for ep in expected:
            assert ep in reader.uri_registry, f"Missing endpoint: {ep}"


# ===========================================================================
# Endpoint fetch error handling
# ===========================================================================


class TestUpdateEndpointsErrorHandling:
    """A failing endpoint is tolerated while serving stale data;
    on the third consecutive failure the update cycle aborts."""

    def _setup(self):
        r = make_reader()
        r.data = EnvoyMeteredWithCT(r)
        load_all(r)
        return r

    @pytest.mark.asyncio
    async def test_transport_error_keeps_stale_value(self, caplog):
        r = self._setup()
        stale_info = r.data.get("inverter_info")

        called = []

        async def fake_update(attr, url, only_on_success=False):
            if attr == "endpoint_inventory":
                raise httpx.ConnectError("Connection refused")
            called.append(attr)

        r._update_endpoint = fake_update

        with caplog.at_level(logging.WARNING):
            await r.update_endpoints(
                ["endpoint_inventory", "endpoint_production_report"]
            )

        # Failing endpoint kept its stale parsed data
        assert r.data.get("inverter_info") == stale_info
        # The failure was counted and a retry on the next cycle is scheduled
        settings = r.uri_registry["endpoint_inventory"]
        assert settings["failures"] == 1
        assert settings["last_fetch"] == 0
        # Other endpoints were still fetched
        assert "endpoint_production_report" in called
        assert r.data.get("production") == 3366.764
        # And a warning was logged
        assert "Error updating endpoint endpoint_inventory" in caplog.text

    @pytest.mark.asyncio
    async def test_first_fetch_failure_does_not_raise(self, caplog):
        r = make_reader()
        r.data = EnvoyMeteredWithCT(r)

        async def fake_update(attr, url, only_on_success=False):
            raise httpx.ConnectError("Connection refused")

        r._update_endpoint = fake_update

        with caplog.at_level(logging.WARNING):
            await r.update_endpoints(["endpoint_inventory"])

        # No response object was set and no exception escaped
        assert r.endpoint_inventory is None

    @pytest.mark.asyncio
    async def test_timeout_error_keeps_stale_value(self):
        r = self._setup()
        stale_production = r.data.get("production")

        async def fake_update(attr, url, only_on_success=False):
            raise httpx.ReadTimeout("timed out")

        r._update_endpoint = fake_update

        await r.update_endpoints(["endpoint_production_report"])

        assert r.data.get("production") == stale_production

    @pytest.mark.asyncio
    async def test_persistent_failure_aborts_update_after_three_cycles(self):
        r = self._setup()
        stale_info = r.data.get("inverter_info")

        async def fake_update(attr, url, only_on_success=False):
            if attr == "endpoint_inventory":
                raise httpx.ConnectError("Connection refused")

        r._update_endpoint = fake_update

        # The first two consecutive failures are tolerated
        await r.update_endpoints(["endpoint_inventory"])
        await r.update_endpoints(["endpoint_inventory"])
        assert r.uri_registry["endpoint_inventory"]["failures"] == 2
        assert r.data.get("inverter_info") == stale_info

        # The third consecutive failure aborts the update cycle
        with pytest.raises(httpx.ConnectError):
            await r.update_endpoints(["endpoint_inventory"])

        assert r.uri_registry["endpoint_inventory"]["failures"] == 3
        # Stale data is kept for when the Envoy comes back
        assert r.data.get("inverter_info") == stale_info

    @pytest.mark.asyncio
    async def test_success_resets_failure_count(self):
        r = self._setup()
        original_update = r._update_endpoint

        async def failing(attr, url, only_on_success=False):
            raise httpx.ConnectError("Connection refused")

        r._update_endpoint = failing
        await r.update_endpoints(["endpoint_production_report"])
        assert r.uri_registry["endpoint_production_report"]["failures"] == 1

        r._update_endpoint = original_update
        await r.update_endpoints(["endpoint_production_report"])
        assert r.uri_registry["endpoint_production_report"]["failures"] == 0


# ===========================================================================
# Authentication: locking and proactive token refresh
# ===========================================================================


class TestAuthentication:
    @staticmethod
    def _token_expiring_in(seconds):
        return jwt.encode(
            {"exp": int(time.time()) + seconds}, "secret", algorithm="HS256"
        )

    def test_valid_token_not_expired(self):
        r = EnvoyReader("192.168.1.1")
        assert r._is_enphase_token_expired(self._token_expiring_in(3600)) is False

    def test_token_expiry_respects_buffer(self):
        token = self._token_expiring_in(300)
        r_now = EnvoyReader("192.168.1.1")
        r_buffered = EnvoyReader("192.168.1.1", token_refresh_buffer_seconds=600)

        # Without a buffer the token is still valid; with the buffer it is
        # treated as expired so it gets refreshed proactively.
        assert r_now._is_enphase_token_expired(token) is False
        assert r_buffered._is_enphase_token_expired(token) is True

    def test_expired_token_detected(self):
        r = EnvoyReader("192.168.1.1")
        assert r._is_enphase_token_expired(self._token_expiring_in(-10)) is True

    @pytest.mark.asyncio
    async def test_init_authentication_serialized(self):
        r = make_reader()
        r._store_data["token"] = self._token_expiring_in(3600)

        active = 0
        peak = 0

        async def fake_refresh():
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            await asyncio.sleep(0)
            active -= 1
            return True

        r._refresh_token_cookies = fake_refresh

        await asyncio.gather(*(r.init_authentication() for _ in range(3)))

        assert peak == 1


# ===========================================================================
# Background token refresh loop (decoupled from data polling)
# ===========================================================================


class TestTokenRefreshLoop:
    @pytest.mark.asyncio
    async def test_expiry_check_ignores_buffer_when_disabled(self):
        r = EnvoyReader("192.168.1.1", token_refresh_buffer_seconds=600)
        token = TestAuthentication._token_expiring_in(300)

        # Within the buffer: expired for the refresh loop, but still valid
        # for a polling cycle, so it must not force an inline cloud refresh.
        assert r._is_enphase_token_expired(token) is True
        assert r._is_enphase_token_expired(token, use_buffer=False) is False

    @pytest.mark.asyncio
    async def test_init_authentication_does_not_refresh_within_buffer(self):
        r = make_reader()
        r.token_type = "owner"
        r._store_data["token"] = TestAuthentication._token_expiring_in(300)
        r.token_refresh_buffer_seconds = 600
        r._get_enphase_token = AsyncMock()
        r._refresh_token_cookies = AsyncMock(return_value=True)

        await r.init_authentication()

        r._get_enphase_token.assert_not_awaited()
        r._refresh_token_cookies.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_init_authentication_fetches_truly_expired_token(self):
        r = make_reader()
        r.token_type = "owner"
        r._store_data["token"] = TestAuthentication._token_expiring_in(-10)
        r._get_enphase_token = AsyncMock()
        r._refresh_token_cookies = AsyncMock(return_value=True)

        await r.init_authentication()

        r._get_enphase_token.assert_awaited_once()

    def test_seconds_until_token_refresh(self):
        r = EnvoyReader("192.168.1.1")
        r._store_data["token"] = TestAuthentication._token_expiring_in(3600)
        remaining = r._seconds_until_token_refresh()
        assert 3500 < remaining <= 3600

        r_buffered = EnvoyReader("192.168.1.1", token_refresh_buffer_seconds=600)
        r_buffered._store_data["token"] = TestAuthentication._token_expiring_in(3600)
        remaining = r_buffered._seconds_until_token_refresh()
        assert 2900 < remaining <= 3000

    @pytest.mark.asyncio
    async def test_step_sleeps_until_due_without_fetching(self):
        r = make_reader()
        r._store_data["token"] = TestAuthentication._token_expiring_in(7200)
        r._get_enphase_token = AsyncMock()

        delay = await r._token_refresh_step()

        r._get_enphase_token.assert_not_awaited()
        assert 7000 < delay <= 7200

    @pytest.mark.asyncio
    async def test_step_fetches_when_expired(self):
        r = make_reader()
        r._store_data["token"] = TestAuthentication._token_expiring_in(-10)
        r._get_enphase_token = AsyncMock()
        r._seconds_until_token_refresh = lambda: 0

        await r._token_refresh_step()

        r._get_enphase_token.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_step_propagates_refresh_errors(self):
        r = make_reader()
        r._store_data["token"] = TestAuthentication._token_expiring_in(-10)
        r._get_enphase_token = AsyncMock(side_effect=EnlightenError("cloud down"))

        with pytest.raises(EnlightenError):
            await r._token_refresh_step()

    @pytest.mark.asyncio
    async def test_loop_idles_without_fetching_when_token_fresh(self, monkeypatch):
        monkeypatch.setattr(envoy_reader_mod, "TOKEN_REFRESH_RETRY_SECONDS", 0)
        r = make_reader()
        r._store_data["token"] = TestAuthentication._token_expiring_in(7200)
        r._get_enphase_token = AsyncMock()
        r._seconds_until_token_refresh = lambda: 0.02

        task = asyncio.create_task(r.run_token_refresh_loop())
        await asyncio.sleep(0.1)
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task

        r._get_enphase_token.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_loop_retries_after_failed_refresh(self, monkeypatch, caplog):
        caplog.set_level(logging.WARNING)
        monkeypatch.setattr(envoy_reader_mod, "TOKEN_REFRESH_RETRY_SECONDS", 0)
        r = make_reader()
        r._store_data["token"] = TestAuthentication._token_expiring_in(-10)
        r._get_enphase_token = AsyncMock(side_effect=EnlightenError("cloud down"))

        task = asyncio.create_task(r.run_token_refresh_loop())
        await asyncio.sleep(0.05)
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task

        assert r._get_enphase_token.await_count >= 2
        assert "Proactive token refresh failed" in caplog.text


# ===========================================================================
# Envoy session-cookie caching + stream 401 recovery
# ===========================================================================


def _post_response(status_code=200):
    resp = MagicMock()
    resp.status_code = status_code
    resp.cookies = {"sessionId": "abc123"}
    return resp


class TestCookieSessionCaching:
    def _reader(self):
        r = make_reader()
        r._store_data["token"] = TestAuthentication._token_expiring_in(3600)
        r.token_type = "owner"
        return r

    @pytest.mark.asyncio
    async def test_check_jwt_called_once_for_same_token(self):
        r = self._reader()
        r._async_post = AsyncMock(return_value=_post_response())

        assert await r._refresh_token_cookies() is True
        assert await r._refresh_token_cookies() is True

        # One session per token: no re-minting on every poll cycle
        r._async_post.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_new_token_mints_new_session(self):
        r = self._reader()
        r._async_post = AsyncMock(return_value=_post_response())

        await r._refresh_token_cookies()

        # Simulate the background loop installing a fresh token
        r._store_data["token"] = TestAuthentication._token_expiring_in(7200)
        await r._refresh_token_cookies()

        assert r._async_post.await_count == 2

    @pytest.mark.asyncio
    async def test_force_mints_new_session_for_same_token(self):
        r = self._reader()
        r._async_post = AsyncMock(return_value=_post_response())

        await r._refresh_token_cookies()
        await r._refresh_token_cookies(force=True)

        assert r._async_post.await_count == 2

    @pytest.mark.asyncio
    async def test_failed_check_jwt_does_not_cache(self):
        r = self._reader()
        r._async_post = AsyncMock(return_value=_post_response(500))

        assert await r._refresh_token_cookies() is False
        assert r._cookies_token == ""


class TestStreamSessionRecovery:
    def _reader(self):
        r = make_reader()
        r._store_data["token"] = TestAuthentication._token_expiring_in(3600)
        r.token_type = "owner"
        return r

    @pytest.mark.asyncio
    async def test_recover_mints_new_session_without_cloud_fetch(self):
        r = self._reader()
        r._async_post = AsyncMock(return_value=_post_response())
        r._get_enphase_token = AsyncMock()

        await r.recover_stream_session()

        r._async_post.assert_awaited_once()
        r._get_enphase_token.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_recover_falls_back_to_cloud_when_envoy_refuses(self):
        r = self._reader()
        r._async_post = AsyncMock(return_value=_post_response(401))
        r._get_enphase_token = AsyncMock()

        await r.recover_stream_session()

        r._get_enphase_token.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_recover_swallows_auth_errors(self):
        r = make_reader()
        r._store_data["token"] = TestAuthentication._token_expiring_in(3600)
        r._refresh_token_cookies = AsyncMock(side_effect=EnlightenError("nope"))

        # Must not raise: the stream loop keeps retrying regardless
        await r.recover_stream_session()


# ===========================================================================
# Per-CT-type detection (production vs consumption)
# ===========================================================================


class TestCtDetection:
    @staticmethod
    def _reader_with_meters(meters):
        r = make_reader()
        r.data = EnvoyMetered(r)
        r.data.data = {
            "endpoint_info": {"envoy_info": {"device": {"imeter": "true"}}},
            "endpoint_meters": meters,
        }
        r.endpoint_info = MagicMock(status_code=200)
        r.endpoint_meters = MagicMock(status_code=200)
        r.update_endpoints = AsyncMock()
        return r

    @pytest.mark.asyncio
    async def test_production_ct_only(self):
        r = self._reader_with_meters(
            [{"measurementType": "production", "state": "enabled"}]
        )

        await r.detect_model()

        assert isinstance(r.data, EnvoyMeteredWithCT)
        assert r.production_ct_enabled is True
        assert r.consumption_ct_enabled is False
        assert r.is_metering_enabled is True

    @pytest.mark.asyncio
    async def test_consumption_ct_only_gets_realtime(self):
        for mtype in ("total-consumption", "net-consumption"):
            r = self._reader_with_meters(
                [{"measurementType": mtype, "state": "enabled"}]
            )
            await r.detect_model()

            # No production CT: keep inverter-based production class...
            assert isinstance(r.data, EnvoyMetered)
            assert r.production_ct_enabled is False
            # ...but the consumption CT must enable realtime metering
            assert r.consumption_ct_enabled is True
            assert r.is_metering_enabled is True

    @pytest.mark.asyncio
    async def test_both_cts(self):
        r = self._reader_with_meters(
            [
                {"measurementType": "production", "state": "enabled"},
                {"measurementType": "net-consumption", "state": "enabled"},
            ]
        )

        await r.detect_model()

        assert isinstance(r.data, EnvoyMeteredWithCT)
        assert r.production_ct_enabled is True
        assert r.consumption_ct_enabled is True

    @pytest.mark.asyncio
    async def test_no_cts_no_realtime(self):
        r = self._reader_with_meters(
            [{"measurementType": "production", "state": "disabled"}]
        )

        await r.detect_model()

        assert isinstance(r.data, EnvoyMetered)
        assert r.production_ct_enabled is False
        assert r.consumption_ct_enabled is False
        assert r.is_metering_enabled is False

    def test_streamdata_with_only_production_sections(self):
        phase = {"p": 100, "i": 1, "s": 110, "v": 230, "pf": 0.9, "f": 50, "q": 10}
        sd = StreamData({"production": {"ph-a": phase}})

        assert set(sd.production) == {"l1"}
        assert sd.consumption == {}
        assert sd.net_consumption == {}


# ===========================================================================
# CT value fallback to non-CT (inverter) sources in EnvoyMeteredWithCT
# ===========================================================================


class TestCtFallbackPaths:
    @staticmethod
    def _withct_reader():
        r = make_reader()
        r.data = EnvoyMeteredWithCT(r)
        return r

    def test_production_prefers_ct_report(self):
        r = self._withct_reader()
        r.data.data = {
            "endpoint_production_report": {"cumulative": {"currW": 1234}},
            "endpoint_production_json": {
                "production": [{"type": "inverters", "wNow": 999}]
            },
        }

        assert r.data.get("production") == 1234

    def test_production_falls_back_to_inverters(self):
        r = self._withct_reader()
        r.data.data = {
            "endpoint_production_json": {
                "production": [{"type": "inverters", "wNow": 999}]
            },
        }

        assert r.data.get("production") == 999

    def test_lifetime_production_falls_back_to_inverters(self):
        r = self._withct_reader()
        r.data.data = {
            "endpoint_production_json": {
                "production": [{"type": "inverters", "whLifetime": 5_000_000}]
            },
        }

        assert r.data.get("lifetime_production") == 5_000_000

    def test_daily_production_falls_back_to_pdm(self):
        r = self._withct_reader()
        r.data.data = {
            "endpoint_pdm_energy": {"production": {"pcu": {"wattHoursToday": 8_000}}},
        }

        assert r.data.get("daily_production") == 8_000

    def test_required_endpoints_include_fallback_sources(self):
        r = make_reader()
        r.device_data_endpoint = "endpoint_device_data"
        r.data = EnvoyMeteredWithCT(r)
        r.required_endpoints = envoy_reader_mod.EnvoyData.required_endpoints.__get__(
            r.data
        )

        endpoints = r.data.required_endpoints

        # Both the CT source and its fallback must be fetched
        assert "endpoint_production_report" in endpoints
        assert "endpoint_production_json" in endpoints
        assert "endpoint_pdm_energy" in endpoints

    def test_unresolved_attr_pruned_only_when_all_candidates_fail(self):
        r = make_reader()
        r.device_data_endpoint = "endpoint_device_data"
        r.data = EnvoyMeteredWithCT(r)
        r.data.initial_update_finished = True
        r.data.data = {}  # nothing resolves

        endpoints = r.data.required_endpoints

        assert "endpoint_production_report" not in endpoints
        assert "endpoint_production_json" not in endpoints


# ===========================================================================
# Manually supplied token
# ===========================================================================


class TestManualToken:
    @staticmethod
    def _reader(token):
        return EnvoyReader("192.168.1.1", token_source="manual", manual_token=token)

    @staticmethod
    def _token(seconds, user="installer"):
        return jwt.encode(
            {"exp": int(time.time()) + seconds, "enphaseUser": user},
            "secret",
            algorithm="HS256",
        )

    @pytest.mark.asyncio
    async def test_uses_supplied_token_without_cloud(self):
        token = self._token(3600)
        r = self._reader(token)
        r._fetch_entrez_token = AsyncMock()
        r._fetch_enlighten_token = AsyncMock()
        r._refresh_token_cookies = AsyncMock(return_value=True)

        await r.init_authentication()

        assert r._token == token
        assert r.token_type == "installer"
        assert r.disable_installer_account_use is False
        r._fetch_entrez_token.assert_not_awaited()
        r._fetch_enlighten_token.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_owner_token_disables_installer_use(self):
        r = self._reader(self._token(3600, user="owner"))
        r._refresh_token_cookies = AsyncMock(return_value=True)

        await r.init_authentication()

        assert r.disable_installer_account_use is True

    @pytest.mark.asyncio
    async def test_expired_token_raises(self):
        r = self._reader(self._token(-10))
        r._refresh_token_cookies = AsyncMock(return_value=True)

        with pytest.raises(ManualTokenError):
            await r.init_authentication()

    @pytest.mark.asyncio
    async def test_token_within_refresh_buffer_is_still_used(self):
        r = self._reader(self._token(60))
        r.token_refresh_buffer_seconds = 300
        r._refresh_token_cookies = AsyncMock(return_value=True)

        await r.init_authentication()

        assert r._token == r.manual_token

    @pytest.mark.asyncio
    async def test_garbage_token_raises(self):
        r = self._reader("not-a-jwt")

        with pytest.raises(ManualTokenError):
            await r.init_authentication()

    @staticmethod
    def _jwt_check(r, status):
        async def check(force=False):
            r._jwt_check_status = status
            return status == 200

        r._refresh_token_cookies = check

    @pytest.mark.asyncio
    @pytest.mark.parametrize("status", [401, 403])
    async def test_token_rejected_by_envoy_raises(self, status):
        r = self._reader(self._token(3600))
        self._jwt_check(r, status)

        with pytest.raises(ManualTokenError):
            await r.init_authentication()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("status", "error"),
        [(401, ManualTokenError), (403, ManualTokenError), (503, EnvoyError)],
    )
    async def test_restored_token_check_failure_is_classified(self, status, error):
        token = self._token(3600)
        r = self._reader(token)
        r._store_data["token"] = token
        self._jwt_check(r, status)

        with pytest.raises(error) as exc:
            await r.init_authentication()
        if error is EnvoyError:
            assert not isinstance(exc.value, ManualTokenError)

    @pytest.mark.asyncio
    async def test_restored_token_reuses_existing_session(self):
        token = self._token(3600)
        r = self._reader(token)
        r._store_data["token"] = token
        r._cookies_token = token
        r._async_post = AsyncMock()

        await r.init_authentication()

        r._async_post.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_envoy_server_error_is_not_a_token_error(self):
        r = self._reader(self._token(3600))
        self._jwt_check(r, 503)

        with pytest.raises(EnvoyError) as exc:
            await r.init_authentication()
        assert not isinstance(exc.value, ManualTokenError)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "claims",
        [{"enphaseUser": "owner"}, {"exp": "soon"}, {"exp": None}],
        ids=["missing", "string", "null"],
    )
    async def test_bad_expiry_claim_raises(self, claims):
        r = self._reader(jwt.encode(claims, "secret", algorithm="HS256"))
        r._refresh_token_cookies = AsyncMock(return_value=True)

        with pytest.raises(ManualTokenError):
            await r.init_authentication()

    @pytest.mark.asyncio
    async def test_supplied_token_overrides_cached_token(self):
        supplied = self._token(3600, user="owner")
        r = self._reader(supplied)
        r._store_data["token"] = self._token(3600, user="installer")
        r._refresh_token_cookies = AsyncMock(return_value=True)

        await r.init_authentication()

        assert r._token == supplied
        assert r.disable_installer_account_use is True

    @pytest.mark.asyncio
    async def test_token_not_logged(self, caplog):
        token = self._token(3600)
        r = self._reader(token)
        r._async_post = AsyncMock(
            return_value=MagicMock(status_code=200, cookies={"sessionId": "s3cr3t"})
        )

        with caplog.at_level(logging.DEBUG):
            await r.init_authentication()
            await r.init_authentication()

        assert token not in caplog.text
        assert "s3cr3t" not in caplog.text
        assert r._auth_log_context() == "(auth header: none, cookies: ['sessionId'])"

    @pytest.mark.asyncio
    async def test_no_background_refresh_loop(self):
        r = self._reader(self._token(3600))
        r._get_enphase_token = AsyncMock()

        await asyncio.wait_for(r.run_token_refresh_loop(), timeout=1)

        r._get_enphase_token.assert_not_awaited()
