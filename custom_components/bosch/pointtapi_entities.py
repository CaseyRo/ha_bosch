"""POINTTAPI coordinator-based entities: climate, water_heater, sensors.

All use CoordinatorEntity; device_info and unique_id follow 2-tuple and entry_id + path.
"""
from __future__ import annotations

import base64
import binascii
import inspect
import logging
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Any

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
    BinarySensorEntityDescription,
)
from homeassistant.components.climate import ClimateEntity, ClimateEntityFeature, HVACMode
from homeassistant.components.climate.const import HVACAction, PRESET_BOOST, PRESET_NONE
from homeassistant.components.number import NumberEntity, NumberEntityDescription
from homeassistant.components.select import SelectEntity, SelectEntityDescription
from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.components.switch import SwitchEntity, SwitchEntityDescription
from homeassistant.components.update import (
    UpdateEntity,
    UpdateEntityDescription,
    UpdateEntityFeature,
)
from homeassistant.components.water_heater import (
    WaterHeaterEntity,
    WaterHeaterEntityFeature,
)
from homeassistant.const import (
    UnitOfEnergy,
    UnitOfPressure,
    UnitOfTemperature,
    UnitOfTime,
)
from homeassistant.util import dt as dt_util
from homeassistant.core import callback
from homeassistant.exceptions import ConfigEntryAuthFailed, HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.entity import DeviceInfo, EntityCategory
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .pointtapi_coordinator import PoinTTAPIDataUpdateCoordinator

_LOGGER = logging.getLogger(__name__)

VALUE_KEY = "value"

SOLAR_CIRCUIT_PATHS = (
    "/solarCircuits/sc1/collectorTemperature",
    "/solarCircuits/sc1/dhwTankBottomTemperature",
    "/solarCircuits/sc1/pumpModulation",
    "/solarCircuits/sc1/totalSolarGain",
)

# Water heater operation mode mapping: API value <-> user-friendly label
# API accepts: "ownprogram" (auto/schedule), "Off", "high" (always on at high temp)
_API_TO_OP = {"ownprogram": "Auto", "Off": "Off", "high": "On"}
_OP_TO_API = {v: k for k, v in _API_TO_OP.items()}


# Bosch/Buderus boiler status mapping:
# displayCode + causeCode -> translation key.
_APPLIANCE_STATUS_BY_CODE: dict[tuple[str, int], str] = {
    ("-H", 200): "heating_operation",
    ("=H", 201): "hot_water_operation",
    ("0A", 202): "anti_cycle_delay",
    ("0A", 305): "dhw_post_heating_lockout",
    ("0H", 203): "standby_no_heat_demand",
    ("0Y", 204): "supply_temp_above_setpoint",
    ("0Y", 359): "dhw_sensor_temp_too_high",
    ("", 207): "system_pressure_too_low",
    ("A", 208): "flue_gas_test_heat_demand",
    ("-A", 208): "flue_gas_test_heat_demand",
    ("1C", 210): "flue_gas_thermostat_or_air_pressure_active",
    ("1C", 526): "flue_gas_sensor_temperature_differential_too_great",
    ("1F", 525): "flue_gas_temperature_above_120_celsius",
    ("2E", 212): "safety_supply_temp_rising_too_fast",
    ("2P", 212): "safety_supply_temp_rising_too_fast",
    ("2P", 341): "heating_gradient_limitation",
    ("2P", 342): "dhw_gradient_limitation",
    ("2U", 213): "supply_return_temp_difference_too_high",
    ("3L", 214): "fan_stopped_during_safety_time",
    ("3Y", 214): "fan_stopped_during_safety_time",
    ("3Y", 215): "fan_speed_too_high",
    ("3P", 216): "fan_speed_too_low",
    ("3Y", 216): "fan_malfunction",
    ("3A", 264): "fan_stopped_during_operation",
    ("3F", 273): "safety_shutdown_after_24h_continuous_operation",
    ("3C", 217): "fan_malfunction",
    ("4A", 218): "supply_temp_too_high",
    ("4F", 219): "safety_sensor_temp_too_high",
    ("4U", 220): "supply_sensor_short_circuit",
    ("4U", 222): "supply_sensor_short_circuit",
    ("4U", 350): "supply_sensor_short_circuit",
    ("4Y", 221): "supply_sensor_disconnected",
    ("4Y", 223): "supply_sensor_disconnected",
    ("4Y", 351): "supply_sensor_disconnected",
    ("4C", 222): "safety_sensor_short_circuit",
    ("4C", 223): "safety_sensor_disconnected",
    ("4C", 224): "safety_limiter_active",
    ("4L", 225): "communication_or_internal_signal_fault",
    ("4L", 226): "internal_monitoring_fault",
    ("6A", 227): "no_flame_after_ignition",
    ("6C", 228): "unexpected_flame_signal",
    ("6C", 306): "flame_detected_after_gas_shutdown",
    ("6L", 229): "ionization_signal_lost",
    ("6L", 230): "invalid_ionization_signal",
    ("7C", 231): "mains_voltage_fault_or_power_loss",
    ("8Y", 232): "external_cutoff_switch_active",
    ("8Y", 233): "external_controller_fault",
    ("7L", 261): "first_safety_time_fault",
    ("7L", 280): "restart_attempt_time_fault",
    ("9A", 234): "gas_valve_communication_fault",
    ("9L", 234): "gas_valve_communication_fault",
    ("9A", 235): "gas_valve_not_recognized",
    ("9A", 238): "internal_electronics_fault",
    ("9L", 238): "internal_electronics_fault",
    ("9P", 239): "kim_not_recognized",
    ("9U", 239): "equipment_fault_relay_error",
    ("9U", 240): "device_internal_fault",
    ("CU", 240): "return_sensor_short_circuit",
    ("CY", 241): "return_sensor_short_circuit",
    ("CY", 242): "return_sensor_disconnected",
    ("9Y", 243): "internal_communication_fault",
    ("9Y", 244): "sensor_or_electronics_fault",
    ("9Y", 245): "communication_fault",
    ("9Y", 246): "internal_controller_fault",
    ("EC", 257): "regulation_system_internal_fault",
    ("EC", 258): "regulation_system_internal_fault",
    ("EC", 259): "regulation_system_internal_fault",
    ("EL", 259): "regulation_system_internal_fault",
    ("EA", 260): "ignition_or_flame_fault",
    ("EA", 261): "flame_fault",
    ("0E", 265): "heat_demand_below_min_power",
    ("5H", 268): "regulation_system_test",
    ("0U", 270): "boiler_starting",
    ("0U", 271): "boiler_startup_preventilation",
    ("0U", 272): "burner_operation_monitoring",
    ("0U", 273): "flame_monitoring",
    ("0U", 274): "burner_startup_phase",
    ("0Y", 276): "supply_temp_above_setpoint",
    ("0U", 280): "fan_starting",
    ("0U", 281): "startup_delay",
    ("2Y", 281): "pump_no_pressure_difference",
    ("2Y", 282): "pump_or_flow_insufficient",
    ("2E", 357): "purge_function_active",
    ("2H", 358): "pump_or_three_way_valve_anti_seizure",
    ("0C", 283): "burner_starting",
    ("0L", 284): "gas_valve_opening",
    ("0L", 285): "gas_valve_open_burner_startup",
    ("EL", 290): "main_controller_fault",
    ("EL", 291): "internal_electronics_fault",
    ("EL", 292): "regulation_system_fault",
    ("EL", 293): "internal_fault",
    ("EL", 294): "electronic_fault",
    ("EL", 296): "internal_controller_fault",
    ("EL", 297): "internal_fault",
    ("EL", 298): "electronic_fault",
    ("EL", 299): "internal_system_fault",
}

def _build_appliance_status_by_cause(
    by_code: dict[tuple[str, int], str],
) -> dict[int, str]:
    """Build a cause-only fallback map from the pair table.

    Only causes whose display variants all mean the same thing get a fallback.
    Where they disagree the cause alone does not identify the state — cause 273
    is a 24h safety shutdown under display 3F but normal flame monitoring under
    0U, and 280 is a restart-time fault under 7L but a normal fan start under
    0U — so those are left out and read as unknown rather than raising a fault
    for a boiler that is simply starting up. The raw codes stay on the entity
    attributes either way.
    """

    candidates: dict[int, set[str]] = {}
    for (_display, cause), status in by_code.items():
        candidates.setdefault(cause, set()).add(status)
    return {
        cause: statuses.pop()
        for cause, statuses in candidates.items()
        if len(statuses) == 1
    }


_APPLIANCE_STATUS_BY_CAUSE: dict[int, str] = _build_appliance_status_by_cause(
    _APPLIANCE_STATUS_BY_CODE
)


def _val(data: dict[str, Any], path: str, key: str = VALUE_KEY) -> Any:
    """Get key (default 'value') from data[path] if present.

    A path the appliance flags `available: "false"` reads as None: the gateway
    still serves a placeholder there, usually 0.0, and it is not a reading
    (#61). The entity stays available, so it recovers if the flag flips.
    """
    obj = data.get(path) if data else None
    if not isinstance(obj, dict):
        return None
    if key == VALUE_KEY and obj.get("available") == "false":
        return None
    return obj.get(key)


def _dhw_actual_temperature(data: dict[str, Any]) -> Any:
    """Return no temperature for instant hot-water systems or a placeholder 0.

    ponytail: an exact 0.0 is treated as "no reading". Some stored-tank
    installs report 0 flagged available, and the Bosch app shows nothing
    there either (#83). A heated tank never reads 0 °C, so nothing real is
    lost; a frozen-tank alarm would need its own sensor anyway.
    """
    if _val(data, "/dhwCircuits/dhw1/hotWaterSystem") == "instant":
        return None
    value = _val(data, "/dhwCircuits/dhw1/actualTemp")
    return None if value == 0 else value


def _decode_zone_name(value: Any) -> str | None:
    """Decode Bosch zone names, which are returned as base64 UTF-8 strings."""
    if not isinstance(value, str):
        return None
    try:
        decoded = base64.b64decode(value, validate=True).decode("utf-8")
    except (binascii.Error, UnicodeDecodeError, ValueError):
        return value
    return decoded


def _path_available(data: dict[str, Any], path: str) -> bool:
    """True unless the appliance reports this function as unavailable.

    Bosch payloads carry string flags, e.g. /dhwCircuits/dhw1/extraDhw on the
    CT200 returns {"writeable": 1, "used": "false", "available": "false"} —
    writeable, but the appliance rejects the PUT. Path presence alone is not
    enough to decide a control is operable.

    ponytail: gates on `available` only. `used: "false"` also appears on paths
    that do accept writes (e.g. hc1/buildingHeatup), so keying on it would
    disable more entities than intended. Absent flag = no opinion = available.
    """
    obj = data.get(path) if data else None
    if not isinstance(obj, dict):
        return False
    return obj.get("available") != "false"


def _solar_data_available(data: dict[str, Any]) -> bool:
    """Return whether the first poll contains at least one usable solar value."""
    for path in SOLAR_CIRCUIT_PATHS:
        resource = data.get(path) if data else None
        if (
            isinstance(resource, dict)
            and "value" in resource
            and resource["value"] is not None
            and resource.get("available") != "false"
        ):
            return True
    return False


# ── Device-info routing: single source of truth for all POINTTAPI entities ──
#
# Routes paths and entity "kinds" to logical devices:
#   - EasyControl Gateway:  (DOMAIN, uuid)                  — gateway/wifi/firmware
#   - Boiler:               (DOMAIN, f"{uuid}_boiler")      — heatSources, errors, gas usage
#   - Hot Water Tank:       (DOMAIN, f"{uuid}_dhw")         — DHW circuit + water_heater
#   - Heating Zone {zid}:   (DOMAIN, f"{uuid}_zone_{zid}")  — zones, heatingCircuits, zone-context sensors
#   - Heating Installation: (DOMAIN, f"{uuid}_heating_installation_{cid}")
#                                                          — installation-level circuit settings
#   - Solar:                (DOMAIN, f"{uuid}_solar")       — solarCircuits (conditional, see solar setup)
#
# The `kind` parameter is for entities whose device is determined by something
# other than the path alone — e.g. a Switch identified by its translation_key.

_GATEWAY_KINDS = {
    "notification_light",
    "auto_firmware_update",
    "pre_release",
    "pir_sensitivity",
}
_DHW_KINDS = {
    "thermal_disinfect",
}
_ENERGY_KINDS = {
    "energy_efficiency",
}
_HEATING_INSTALLATION_RESOURCES = {
    "boostDuration",
    "boostMode",
    "boostRemainingTime",
    "boostTemperature",
    "heatCurveMax",
    "heatCurveMin",
    "maxSupply",
    "minSupply",
    "nightSwitchMode",
    "nightThreshold",
    "powerSetpoint",
    "roomInfluence",
    "supplyTemperatureSetpoint",
    "suWiSwitchMode",
    "suWiThreshold",
}

_DEVICE_NAME_LOCALIZED: dict[str, dict[str, str]] = {
    "gateway": {
        "en": "EasyControl Gateway",
        "de": "EasyControl Gateway",
        "fr": "Passerelle EasyControl",
        "it": "Gateway EasyControl",
        "nl": "EasyControl gateway",
        "pl": "Bramka EasyControl",
        "sk": "Brána EasyControl",
        "es": "Gateway EasyControl",
        "pt": "Gateway EasyControl",
        "da": "EasyControl-gateway",
        "fi": "EasyControl-yhdyskäytävä",
        "sv": "EasyControl-gateway",
    },
    "boiler": {
        "en": "Boiler",
        "de": "Kessel",
        "fr": "Chaudière",
        "it": "Caldaia",
        "nl": "Ketel",
        "pl": "Kocioł",
        "sk": "Kotol",
        "es": "Caldera",
        "pt": "Caldeira",
        "da": "Kedel",
        "fi": "Kattila",
        "sv": "Panna",
    },
    "dhw": {
        "en": "Hot Water Tank",
        "de": "Warmwasserspeicher",
        "fr": "Ballon d'eau chaude",
        "it": "Serbatoio acqua calda",
        "nl": "Warmwatertank",
        "pl": "Zbiornik ciepłej wody",
        "sk": "Zásobník teplej vody",
        "es": "Depósito de agua caliente",
        "pt": "Depósito de água quente",
        "da": "Varmtvandsbeholder",
        "fi": "Käyttövesivaraaja",
        "sv": "Varmvattenberedare",
    },
    "solar": {
        "en": "Solar",
        "de": "Solar",
        "fr": "Solaire",
        "it": "Solare",
        "nl": "Zonne-energie",
        "pl": "Solarny",
        "sk": "Solar",
        "es": "Solar",
        "pt": "Solar",
        "da": "Solenergi",
        "fi": "Aurinko",
        "sv": "Solenergi",
    },
    "heating_zone": {
        "en": "Heating Zone",
        "de": "Heizzone",
        "fr": "Zone de chauffage",
        "it": "Zona riscaldamento",
        "nl": "Verwarmingszone",
        "pl": "Strefa ogrzewania",
        "sk": "Vykurovacia zóna",
        "es": "Zona de calefacción",
        "pt": "Zona de aquecimento",
        "da": "Varmezone",
        "fi": "Lämmitysvyöhyke",
        "sv": "Värmezon",
    },
    "heating_installation": {
        "en": "Heating Installation Settings",
        "de": "Heizungsanlagen-Einstellungen",
        "fr": "Paramètres d'installation de chauffage",
        "it": "Impostazioni dell'impianto di riscaldamento",
        "nl": "Instellingen verwarmingsinstallatie",
        "pl": "Ustawienia instalacji grzewczej",
        "sk": "Nastavenia vykurovacieho systému",
        "es": "Configuración de la instalación de calefacción",
        "pt": "Definições da instalação de aquecimento",
        "da": "Indstillinger for varmeinstallation",
        "fi": "Lämmitysjärjestelmän asetukset",
        "sv": "Inställningar för värmesystem",
    },
    "thermostat_valve": {
        "en": "Thermostat valve",
        "de": "Thermostatventil",
        "fr": "Vanne thermostatique",
        "it": "Valvola termostatica",
        "nl": "Thermostaatkraan",
        "pl": "Zawór termostatyczny",
        "sk": "Termostatický ventil",
        "es": "Válvula termostática",
        "pt": "Válvula termostática",
        "da": "Termostatventil",
        "fi": "Termostaattiventtiili",
        "sv": "Termostatventil",
    },
    "room_thermostat": {
        "en": "Room thermostat",
        "de": "Raumthermostat",
        "fr": "Thermostat d'ambiance",
        "it": "Termostato ambiente",
        "nl": "Ruimtethermostaat",
        "pl": "Termostat pokojowy",
        "sk": "Priestorový termostat",
        "es": "Termostato de ambiente",
        "pt": "Termóstato ambiente",
        "da": "Rumtermostat",
        "fi": "Huonetermostaatti",
        "sv": "Rumstermostat",
    },
    "energy_performance": {
        "en": "Energy performance",
        "de": "Energieeffizienz",
        "fr": "Performance énergétique",
        "it": "Prestazioni energetiche",
        "nl": "Energieprestaties",
        "pl": "Wydajność energetyczna",
        "sk": "Energetická výkonnosť",
        "es": "Rendimiento energético",
        "pt": "Desempenho energético",
        "da": "Energiydelse",
        "fi": "Energiatehokkuus",
        "sv": "Energiprestanda",
    },
}

_GATEWAY_PRODUCT_MODELS = {
    "8737906740": ("Buderus", "TC100.2"),
    "8737906738": ("Bosch", "CT200"),
    "8737906739": ("Bosch", "CT200"),
}


def _device_by_identifier(
    device_registry: dr.DeviceRegistry, identifier: tuple[str, str], config_entry_id: str
) -> dr.DeviceEntry | None:
    """Find one of this entry's devices on either side of HA 2026.9.

    2026.9 deprecated ``async_get_device`` (it breaks in 2027.8) in favour of
    ``async_get_device_by_identifier``, which older releases don't have.
    """
    if hasattr(dr.DeviceRegistry, "async_get_device_by_identifier"):
        return device_registry.async_get_device_by_identifier(identifier, config_entry_id)
    return device_registry.async_get_device(identifiers={identifier})



def _link_via_device_id(entity: Any, info: DeviceInfo | None) -> DeviceInfo | None:
    """Swap ``via_device`` for ``via_device_id`` on HA 2026.8 and later.

    ``via_device`` is deprecated there (it breaks in 2027.8), and older
    releases don't accept ``via_device_id``. HA reads ``device_info`` only after
    it has set the entity's ``hass`` and ``platform``, and the gateway device is
    registered before the platforms load, so its registry id is known here.
    """
    via = (info or {}).get("via_device")
    hass = getattr(entity, "hass", None)
    platform = getattr(entity, "platform", None)
    if via is None or hass is None or platform is None or platform.config_entry is None:
        return info
    registry = dr.async_get(hass)
    if "via_device_id" not in inspect.signature(registry.async_get_or_create).parameters:
        return info
    fields = {key: value for key, value in info.items() if key != "via_device"}
    parent = _device_by_identifier(registry, via, platform.config_entry.entry_id)
    if parent is not None:
        fields["via_device_id"] = parent.id
    # HA 2026.11 made DeviceInfo keyword-only (no longer a TypedDict taking a dict).
    return DeviceInfo(**fields)

def _gateway_product_info(data: dict[str, Any] | None = None) -> tuple[str, str]:
    """Return the gateway manufacturer and model from its product ID."""
    product = (data or {}).get("/gateway/productID")
    product_id = product.get("value") if isinstance(product, dict) else None
    return _GATEWAY_PRODUCT_MODELS.get(product_id, ("Bosch", "Easycontrol"))


def _normalize_language(language: str | None) -> str:
    """Normalize HA language to a supported short code."""
    if not isinstance(language, str) or not language.strip():
        return "en"
    code = language.strip().lower().replace("_", "-").split("-", 1)[0]
    return code if code in {"da", "de", "en", "es", "fi", "fr", "it", "nl", "pl", "pt", "sk", "sv"} else "en"


def _device_name(name_key: str, language: str | None = None) -> str:
    """Return a localized POINTTAPI device display name."""
    lang = _normalize_language(language)
    names = _DEVICE_NAME_LOCALIZED.get(name_key, {})
    return names.get(lang) or names.get("en") or name_key


def _coordinator_language(coordinator: PoinTTAPIDataUpdateCoordinator) -> str | None:
    """Best-effort language lookup from HA config."""
    hass = getattr(coordinator, "hass", None)
    config = getattr(hass, "config", None)
    language = getattr(config, "language", None)
    return language if isinstance(language, str) else None


def _zone_id_from_path(path: str) -> str:
    """Parse zone id from /zones/{zid}/... or /heatingCircuits/{cid}/... — returns "zn1" by default."""
    parts = (path or "").split("/")
    if len(parts) >= 3:
        if parts[1] == "zones":
            return parts[2]
        if parts[1] == "heatingCircuits":
            # Map heating-circuit id (hc1) to its zone counterpart (zn1) — same index.
            cid = parts[2]
            if cid.startswith("hc"):
                return "zn" + cid[2:]
            return cid
    return "zn1"


def _heating_installation_circuit_id(path: str) -> str | None:
    """Return the circuit id when path is an installation-level setting."""
    parts = path.split("/")
    if (
        len(parts) == 4
        and parts[1] == "heatingCircuits"
        and parts[2]
        and parts[3] in _HEATING_INSTALLATION_RESOURCES
    ):
        return parts[2]
    return None


def _zone_ids_with_reference(data: dict[str, Any], reference: str) -> list[str]:
    """Zone ids whose /zones/{id} references include the given leaf.

    This uses the zone's own reference list as source-of-truth, so optional
    resources are exposed only when the appliance advertises them.
    """
    if not data:
        return []

    zone_ids: set[str] = set()
    for path, resource in data.items():
        if not (
            isinstance(path, str)
            and path.startswith("/zones/zn")
            and path.count("/") == 2
        ):
            continue
        if not isinstance(resource, dict):
            continue

        zone_id = path.split("/")[2]
        expected_ref = f"/zones/{zone_id}/{reference}"
        refs = resource.get("references") or []
        if any(
            isinstance(ref, dict) and ref.get("id") == expected_ref
            for ref in refs
        ):
            zone_ids.add(zone_id)

    return sorted(
        zone_ids,
        key=lambda zone_id: (
            int(zone_id[2:]) if zone_id[2:].isdigit() else 999999,
            zone_id,
        ),
    )


def pointtapi_zone_ids(data: dict[str, Any]) -> list[str]:
    """Zone ids with a heating setpoint in coordinator data; ["zn1"] fallback.

    Filtering on temperatureHeatingSetpoint skips unconfigured zone slots
    (allowedZones can list more zones than actually exist).
    """
    ids = {
        p.split("/")[2]
        for p in data
        if p.startswith("/zones/") and p.endswith("/temperatureHeatingSetpoint")
    }
    return sorted(ids, key=lambda z: (len(z), z)) or ["zn1"]


def _zone_room_suffix(data: dict[str, Any], zid: str) -> str | None:
    """Room-name display suffix for a zone device, or None when unknown.

    zn1 gets its room name only on multi-zone setups — single-zone installs
    keep the bare "Heating Zone" device name they have always had (issue #11:
    on a 10-zone install the un-suffixed zn1 read as "living room missing").
    """
    zname = _decode_zone_name(_val(data, f"/zones/{zid}/name"))
    if not (isinstance(zname, str) and zname.strip()):
        return None
    if zid == "zn1" and len(pointtapi_zone_ids(data)) < 2:
        return None
    return f" {zname}"


def _resolve_device_info(
    uuid: str,
    path: str | None = None,
    *,
    kind: str | None = None,
    language: str | None = None,
    zone_display_suffix: str | None = None,
    data: dict[str, Any] | None = None,
) -> DeviceInfo:
    """Return the DeviceInfo for this entity based on its path and/or kind.

    See module-level routing table comment above. Pass the coordinator data
    as `data` so zone devices can be named after their room — every entity
    attached to a zone device must do so, or the registry name flip-flops.
    """
    p = path or ""
    gateway_manufacturer, gateway_model = _gateway_product_info(data)

    # Explicit kind overrides (entities whose device isn't path-derivable)
    if kind in _GATEWAY_KINDS:
        return DeviceInfo(
            identifiers={(DOMAIN, uuid)},
            name=_device_name("gateway", language),
            manufacturer=gateway_manufacturer,
            model=gateway_model,
        )
    if kind in _DHW_KINDS:
        return DeviceInfo(
            identifiers={(DOMAIN, f"{uuid}_dhw1")},
            name=_device_name("dhw", language),
            manufacturer="Bosch",
            via_device=(DOMAIN, uuid),
        )
    if kind in _ENERGY_KINDS:
        return DeviceInfo(
            identifiers={(DOMAIN, f"{uuid}_energy")},
            name=_device_name("energy_performance", language),
            manufacturer="Bosch",
            model="EasyControl",
            via_device=(DOMAIN, uuid),
        )

    if p in {
        "/gateway/pirSensitivity",
        "/gateway/notificationLight/enabled",
    }:
        return _resolve_device_info(
            uuid, "/zones/zn1", language=language, data=data
        )

    # Path-based routing — first match wins.
    if p.startswith("/solarCircuits"):
        return DeviceInfo(
            identifiers={(DOMAIN, f"{uuid}_solar")},
            name=_device_name("solar", language),
            manufacturer="Bosch",
            via_device=(DOMAIN, uuid),
        )
    if p.startswith("/dhwCircuits"):
        return DeviceInfo(
            identifiers={(DOMAIN, f"{uuid}_dhw1")},
            name=_device_name("dhw", language),
            manufacturer="Bosch",
            via_device=(DOMAIN, uuid),
        )
    if (
        p.startswith("/heatSources")
        or p.startswith("/system/appliance")
    ):
        return DeviceInfo(
            identifiers={(DOMAIN, f"{uuid}_boiler")},
            name=_device_name("boiler", language),
            manufacturer="Bosch",
            via_device=(DOMAIN, uuid),
        )
    if p.startswith("/energy"):
        return DeviceInfo(
            identifiers={(DOMAIN, f"{uuid}_energy")},
            name=_device_name("energy_performance", language),
            manufacturer="Bosch",
            model="EasyControl",
            via_device=(DOMAIN, uuid),
        )
    circuit_id = "hc1" if p == "/system/awayMode/enabled" else _heating_installation_circuit_id(p)
    if circuit_id:
        return DeviceInfo(
            identifiers={(DOMAIN, f"{uuid}_heating_installation_{circuit_id}")},
            name=_device_name("heating_installation", language),
            manufacturer="Bosch",
            model="EasyControl",
            via_device=(DOMAIN, uuid),
        )
    if (
        p.startswith("/zones")
        or p.startswith("/heatingCircuits")
        or p.startswith("/system/sensors")
    ):
        zid = _zone_id_from_path(p)
        suffix = zone_display_suffix
        if suffix is None and data:
            suffix = _zone_room_suffix(data, zid)
        if suffix is None:
            suffix = "" if zid == "zn1" else f" {zid}"
        # NB: identifier is `{uuid}_{zid}` (no `_zone_` prefix) to match the
        # existing climate-entity device id, so we don't orphan it.
        return DeviceInfo(
            identifiers={(DOMAIN, f"{uuid}_{zid}")},
            name=f"{_device_name('heating_zone', language)}{suffix}",
            manufacturer="Bosch",
            model="EasyControl",
            via_device=(DOMAIN, uuid),
        )
    # Gateway-level fallback (gateway/wifi/firmware/etc.)
    return DeviceInfo(
        identifiers={(DOMAIN, uuid)},
        name=_device_name("gateway", language),
        manufacturer=gateway_manufacturer,
        model=gateway_model,
    )


# ── Custom sensor description with optional value_fn ─────────────────────────


@dataclass(frozen=True)
class BoschPoinTTAPISensorEntityDescription(SensorEntityDescription):
    """Sensor description with optional value_fn, last_reset_fn and attributes_fn."""

    value_fn: Callable[[dict[str, Any]], Any] | None = None
    last_reset_fn: Callable[[], Any] | None = None
    attributes_fn: Callable[[dict[str, Any]], dict[str, Any] | None] | None = None
    # Optional availability override (e.g. path-absent -> unavailable).
    # Opt-in only: sensors with synthetic keys (/energy/history_ch) must not
    # be subjected to a generic path-in-data check.
    available_fn: Callable[[dict[str, Any]], bool] | None = None
    # Optional per-entity device mapping override (used for dynamic entities
    # whose key is synthetic and not directly routable by path).
    device_info_fn: Callable[[str, dict[str, Any], str | None], DeviceInfo] | None = None


DEVICES_LIST_PATH = "/devices/list"
THERMOSTAT_VALVE_TYPE = "thermostat_valve"
ROOM_THERMOSTAT_TYPE = "room_thermostat"


def _devices_list_entries(data: dict[str, Any]) -> list[dict[str, Any]]:
    """Return parsed rows from /devices/list, or an empty list."""
    obj = data.get(DEVICES_LIST_PATH) if data else None
    values = obj.get("value") if isinstance(obj, dict) else None
    if not isinstance(values, list):
        return []
    return [item for item in values if isinstance(item, dict)]


def _thermostat_valve_rows(
    data: dict[str, Any], device_type: str = THERMOSTAT_VALVE_TYPE
) -> list[dict[str, Any]]:
    """Return /devices/list rows of one device type, sorted by numeric id."""
    rows = [
        row
        for row in _devices_list_entries(data)
        if row.get("type") == device_type and row.get("id") is not None
    ]

    def _sort_key(row: dict[str, Any]) -> tuple[int, str]:
        rid = row.get("id")
        try:
            return (int(rid), "")
        except (TypeError, ValueError):
            return (999999, str(rid))

    return sorted(rows, key=_sort_key)


def _thermostat_valve_name(row: dict[str, Any]) -> str:
    """Return display label for a thermostat-valve row from /devices/list."""
    raw_name = row.get("name")
    decoded = _decode_zone_name(raw_name)
    if isinstance(decoded, str) and decoded.strip():
        return decoded
    rid = row.get("id")
    return f"#{rid}" if rid is not None else "Unknown"


def _thermostat_valve_row_by_id(
    data: dict[str, Any], valve_id: int, device_type: str = THERMOSTAT_VALVE_TYPE
) -> dict[str, Any] | None:
    """Find a /devices/list row of one device type by its numeric id."""
    for row in _thermostat_valve_rows(data, device_type):
        try:
            if int(row.get("id")) == valve_id:
                return row
        except (TypeError, ValueError):
            continue
    return None


def _thermostat_valve_id_from_path(path: str) -> int | None:
    """Extract a thermostat-valve id from either /devices/list or /devices/deviceN paths."""
    for pattern in (
        "/devices/list/thermostat_valve/",
        "/devices/device",
    ):
        if pattern not in path:
            continue
        suffix = path.split(pattern, 1)[1]
        digits = "".join(ch for ch in suffix if ch.isdigit())
        if digits:
            return int(digits)
    return None


def _thermostat_valve_field(
    data: dict[str, Any],
    valve_id: int,
    field: str,
    device_type: str = THERMOSTAT_VALVE_TYPE,
) -> Any:
    """Read one field from a /devices/list row of one device type."""
    row = _thermostat_valve_row_by_id(data, valve_id, device_type)
    if not row:
        return None
    return row.get(field)


def _thermostat_valve_device_path_from_data(data: dict[str, Any], valve_id: int, suffix: str) -> str | None:
    """Resolve a valve path across list, etrv, thermostat and direct layouts."""
    leaf = suffix
    if "/" in suffix:
        head, tail = suffix.split("/", 1)
        if head in {"etrv", "thermostat"}:
            leaf = tail

    candidates: list[str] = [
        f"/devices/list/thermostat_valve/{valve_id}/{leaf}",
        f"/devices/device{valve_id}/{leaf}",
        f"/devices/device{valve_id}/etrv/{leaf}",
        f"/devices/device{valve_id}/thermostat/{leaf}",
    ]

    for path in candidates:
        if path in (data or {}):
            return path
    return None


def _thermostat_valve_battery(
    data: dict[str, Any], valve_id: int, device_type: str = THERMOSTAT_VALVE_TYPE
) -> Any:
    """Return a normalized battery state for a thermostat valve."""
    raw = _thermostat_valve_field(data, valve_id, "battery", device_type)
    if isinstance(raw, str) and raw.strip().lower() == "ok":
        return "OK"
    return raw


def _thermostat_valve_zone_name(
    data: dict[str, Any], valve_id: int, device_type: str = THERMOSTAT_VALVE_TYPE
) -> Any:
    """Return a zone display name for a thermostat valve when available."""
    raw_zone = _thermostat_valve_field(data, valve_id, "zone", device_type)
    if raw_zone is None:
        return None

    zone_id = f"zn{raw_zone}"
    zone_name = _decode_zone_name(_val(data, f"/zones/{zone_id}/name"))
    if isinstance(zone_name, str) and zone_name.strip():
        return zone_name
    return raw_zone


def _thermostat_valve_protocol_name(
    data: dict[str, Any], valve_id: int, device_type: str = THERMOSTAT_VALVE_TYPE
) -> Any:
    """Return a human-friendly protocol label for a thermostat valve."""
    raw = _thermostat_valve_field(data, valve_id, "protocol", device_type)
    if not isinstance(raw, str):
        return raw
    value = raw.strip()
    if value.lower() == "homematicip":
        return "Homematic-IP"
    return value


def _coerce_int_like(value: Any) -> int | None:
    """Coerce numeric API values to int without leaving float artifacts in HA."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            return int(float(text))
        except ValueError:
            return None
    return None


def _thermostat_valve_device_info(
    uuid: str,
    data: dict[str, Any],
    valve_id: int,
    language: str | None = None,
) -> DeviceInfo:
    """Build one dedicated HA device for a thermostat valve."""
    row = _thermostat_valve_row_by_id(data, valve_id) or {"id": valve_id}
    name = _thermostat_valve_name(row)
    return DeviceInfo(
        identifiers={(DOMAIN, f"{uuid}_trv_{valve_id}")},
        name=f"{_device_name('thermostat_valve', language)} {name}",
        manufacturer="Bosch",
        via_device=(DOMAIN, uuid),
    )


def _room_thermostat_device_info(
    uuid: str,
    data: dict[str, Any],
    device_id: int,
    language: str | None = None,
) -> DeviceInfo:
    """Build one dedicated HA device for a room thermostat."""
    row = _thermostat_valve_row_by_id(data, device_id, ROOM_THERMOSTAT_TYPE) or {
        "id": device_id
    }
    return DeviceInfo(
        identifiers={(DOMAIN, f"{uuid}_rth_{device_id}")},
        name=f"{_device_name(ROOM_THERMOSTAT_TYPE, language)} {_thermostat_valve_name(row)}",
        manufacturer="Bosch",
        via_device=(DOMAIN, uuid),
    )


def _thermostat_device_type(data: dict[str, Any], device_id: int) -> str | None:
    """Return the raw /devices/device{N}/type value if present."""
    obj = (data or {}).get(f"/devices/device{device_id}/type")
    if not isinstance(obj, dict):
        return None
    value = obj.get("value")
    return value if isinstance(value, str) else None


def _thermostat_valve_device_info_for_path(
    uuid: str,
    data: dict[str, Any],
    path: str,
    language: str | None = None,
) -> DeviceInfo:
    """Attach to a dedicated thermostat-valve device only for real valve rows."""
    valve_id = _thermostat_valve_id_from_path(path)
    if valve_id is None:
        return _resolve_device_info(uuid, path, language=language, data=data)
    if (
        _thermostat_valve_row_by_id(data, valve_id, ROOM_THERMOSTAT_TYPE) is not None
        or _thermostat_device_type(data, valve_id) == ROOM_THERMOSTAT_TYPE
    ):
        return _room_thermostat_device_info(uuid, data, valve_id, language)
    if _thermostat_valve_row_by_id(data, valve_id) is not None:
        return _thermostat_valve_device_info(uuid, data, valve_id, language)
    if _thermostat_device_type(data, valve_id) == THERMOSTAT_VALVE_TYPE:
        return _thermostat_valve_device_info(uuid, data, valve_id, language)
    if _thermostat_device_type(data, valve_id) == "thermostat":
        return _resolve_device_info(
            uuid, "/zones/zn1", language=language, data=data
        )
    return _resolve_device_info(uuid, path, language=language, data=data)


def _thermostat_valve_child_lock_path(data: dict[str, Any], valve_id: int) -> str | None:
    """Return the child-lock path exposed for a thermostat valve if any."""
    candidates = (
        # Use only concrete enabled leaves for switch state semantics.
        f"/devices/list/thermostat_valve/{valve_id}/childLock/enabled",
        f"/devices/list/thermostat_valve/{valve_id}/etrv/childLock/enabled",
        f"/devices/list/thermostat_valve/{valve_id}/thermostat/childLock/enabled",
    )
    for path in candidates:
        if path in (data or {}):
            return path

    # If we got a parent childLock node first, follow its references to the
    # enabled leaf whenever possible.
    parent_candidates = (
        f"/devices/list/thermostat_valve/{valve_id}/childLock",
        f"/devices/list/thermostat_valve/{valve_id}/etrv/childLock",
        f"/devices/list/thermostat_valve/{valve_id}/thermostat/childLock",
        f"/devices/device{valve_id}/childLock",
        f"/devices/device{valve_id}/etrv/childLock",
        f"/devices/device{valve_id}/thermostat/childLock",
    )
    for parent_path in parent_candidates:
        parent_obj = (data or {}).get(parent_path)
        if not isinstance(parent_obj, dict):
            continue
        refs = parent_obj.get("references")
        if not isinstance(refs, list):
            continue
        for ref in refs:
            if not isinstance(ref, dict):
                continue
            ref_id = ref.get("id")
            if (
                isinstance(ref_id, str)
                and ref_id.endswith("/enabled")
                and ref_id in (data or {})
            ):
                return ref_id

    # Bosch can expose a full device tree under /devices/device{N}/... instead of
    # the compact /devices/list summary rows. Accept both layouts, but only
    # create switch paths on the enabled leaf.
    device_paths = (
        f"/devices/device{valve_id}/etrv/childLock/enabled",
        f"/devices/device{valve_id}/thermostat/childLock/enabled",
    )
    for path in device_paths:
        if path in (data or {}):
            return path

    # Some real dumps expose a parent refEnum node with a references list
    # pointing to the enabled leaf; prefer the leaf path when it exists.
    for key, value in (data or {}).items():
        if not isinstance(value, dict):
            continue
        if key.startswith(f"/devices/device{valve_id}/") and ("/childLock" in key or "/thermostat/childLock" in key or "/etrv/childLock" in key):
            refs = value.get("references")
            if isinstance(refs, list):
                for ref in refs:
                    if not isinstance(ref, dict):
                        continue
                    ref_id = ref.get("id")
                    if (
                        isinstance(ref_id, str)
                        and ref_id.endswith("/enabled")
                        and ref_id in (data or {})
                    ):
                        return ref_id
    return None


def _pointtapi_thermostat_valve_sensor_descriptions(
    data: dict[str, Any] | None = None,
) -> tuple[BoschPoinTTAPISensorEntityDescription, ...]:
    """Return diagnostic sensors for each thermostat valve from /devices/list."""
    data = data or {}
    descriptions: list[BoschPoinTTAPISensorEntityDescription] = []
    seen_keys: set[str] = set()

    for row in _thermostat_valve_rows(data):
        try:
            valve_id = int(row.get("id"))
        except (TypeError, ValueError):
            continue

        value_path = _thermostat_valve_device_path_from_data(data, valve_id, "etrv/valvePosition")
        if value_path is None:
            value_path = f"/devices/list/thermostat_valve/{valve_id}/valvePosition"

        temp_path = _thermostat_valve_device_path_from_data(data, valve_id, "etrv/temperatureActual") or f"/devices/list/thermostat_valve/{valve_id}/temperatureActual"

        for desc in (
            BoschPoinTTAPISensorEntityDescription(
                key=f"/devices/list/thermostat_valve/{valve_id}/signal",
                translation_key="thermostat_valve_signal_strength",
                # No SIGNAL_STRENGTH device class: HA only accepts dB/dBm for
                # it, and /devices/list reports link quality as a percentage.
                native_unit_of_measurement="%",
                icon="mdi:signal",
                entity_category=EntityCategory.DIAGNOSTIC,
                value_fn=lambda d, vid=valve_id: _thermostat_valve_field(d, vid, "signal"),
                available_fn=lambda d, vid=valve_id: _thermostat_valve_row_by_id(d, vid) is not None,
                device_info_fn=lambda u, d, lang=None, vid=valve_id: _thermostat_valve_device_info(u, d, vid, lang),
            ),
            BoschPoinTTAPISensorEntityDescription(
                key=f"/devices/list/thermostat_valve/{valve_id}/battery",
                translation_key="thermostat_valve_battery",
                icon="mdi:battery",
                entity_category=EntityCategory.DIAGNOSTIC,
                value_fn=lambda d, vid=valve_id: _thermostat_valve_battery(d, vid),
                available_fn=lambda d, vid=valve_id: _thermostat_valve_row_by_id(d, vid) is not None,
                device_info_fn=lambda u, d, lang=None, vid=valve_id: _thermostat_valve_device_info(u, d, vid, lang),
            ),
            BoschPoinTTAPISensorEntityDescription(
                key=f"/devices/list/thermostat_valve/{valve_id}/zone",
                translation_key="thermostat_valve_zone",
                entity_category=EntityCategory.DIAGNOSTIC,
                value_fn=lambda d, vid=valve_id: _thermostat_valve_zone_name(d, vid),
                available_fn=lambda d, vid=valve_id: _thermostat_valve_row_by_id(d, vid) is not None,
                device_info_fn=lambda u, d, lang=None, vid=valve_id: _thermostat_valve_device_info(u, d, vid, lang),
            ),
            BoschPoinTTAPISensorEntityDescription(
                key=f"/devices/list/thermostat_valve/{valve_id}/protocol",
                translation_key="thermostat_valve_protocol",
                entity_category=EntityCategory.DIAGNOSTIC,
                value_fn=lambda d, vid=valve_id: _thermostat_valve_protocol_name(d, vid),
                available_fn=lambda d, vid=valve_id: _thermostat_valve_row_by_id(d, vid) is not None,
                device_info_fn=lambda u, d, lang=None, vid=valve_id: _thermostat_valve_device_info(u, d, vid, lang),
            ),
            BoschPoinTTAPISensorEntityDescription(
                key=value_path,
                translation_key="thermostat_valve_valve_position",
                native_unit_of_measurement="%",
                icon="mdi:valve",
                state_class=SensorStateClass.MEASUREMENT,
                device_class=SensorDeviceClass.POWER_FACTOR,
                entity_category=EntityCategory.DIAGNOSTIC,
                value_fn=lambda d, vid=valve_id: _val(d, _thermostat_valve_device_path_from_data(d, vid, "etrv/valvePosition") or f"/devices/list/thermostat_valve/{vid}/valvePosition"),
                available_fn=lambda d, vid=valve_id: _thermostat_valve_device_path_from_data(d, vid, "etrv/valvePosition") is not None or _thermostat_valve_row_by_id(d, vid) is not None,
                device_info_fn=lambda u, d, lang=None, vid=valve_id: _thermostat_valve_device_info(u, d, vid, lang),
            ),
            BoschPoinTTAPISensorEntityDescription(
                key=temp_path,
                translation_key="thermostat_valve_temperature_actual",
                device_class=SensorDeviceClass.TEMPERATURE,
                native_unit_of_measurement=UnitOfTemperature.CELSIUS,
                state_class=SensorStateClass.MEASUREMENT,
                value_fn=lambda d, vid=valve_id: _val(d, _thermostat_valve_device_path_from_data(d, vid, "etrv/temperatureActual") or f"/devices/list/thermostat_valve/{vid}/temperatureActual"),
                available_fn=lambda d, vid=valve_id: _thermostat_valve_device_path_from_data(d, vid, "etrv/temperatureActual") is not None or _thermostat_valve_row_by_id(d, vid) is not None,
                device_info_fn=lambda u, d, lang=None, vid=valve_id: _thermostat_valve_device_info(u, d, vid, lang),
            ),
        ):
            if desc.key not in seen_keys:
                seen_keys.add(desc.key)
                descriptions.append(desc)

    for key in sorted((data or {}).keys()):
        if not key.startswith("/devices/device"):
            continue
        # Room thermostat readings have their own device and descriptions.
        if key in seen_keys or "/wth/" in key:
            continue
        if (
            "/etrv/valvePosition" in key
            or "/thermostat/valvePosition" in key
            or key.endswith("/valvePosition")
        ):
            valve_id = _thermostat_valve_id_from_path(key)
            if valve_id is None:
                continue
            seen_keys.add(key)
            descriptions.append(
                BoschPoinTTAPISensorEntityDescription(
                    key=key,
                    translation_key="thermostat_valve_valve_position",
                    native_unit_of_measurement="%",
                    icon="mdi:valve",
                    state_class=SensorStateClass.MEASUREMENT,
                    device_class=SensorDeviceClass.POWER_FACTOR,
                    entity_category=EntityCategory.DIAGNOSTIC,
                    value_fn=lambda d, p=key: _val(d, p),
                    available_fn=lambda d, p=key: _path_available(d, p),
                    device_info_fn=lambda u, d, lang=None, vid=valve_id: _thermostat_valve_device_info(u, d, vid, lang),
                )
            )
        if (
            "/etrv/temperatureActual" in key
            or "/thermostat/temperatureActual" in key
            or key.endswith("/temperatureActual")
        ):
            valve_id = _thermostat_valve_id_from_path(key)
            if valve_id is None:
                continue
            seen_keys.add(key)
            descriptions.append(
                BoschPoinTTAPISensorEntityDescription(
                    key=key,
                    translation_key="thermostat_valve_temperature_actual",
                    device_class=SensorDeviceClass.TEMPERATURE,
                    native_unit_of_measurement=UnitOfTemperature.CELSIUS,
                    state_class=SensorStateClass.MEASUREMENT,
                    value_fn=lambda d, p=key: _val(d, p),
                    available_fn=lambda d, p=key: _path_available(d, p),
                    device_info_fn=lambda u, d, lang=None, vid=valve_id: _thermostat_valve_device_info(u, d, vid, lang),
                )
            )

    return tuple(descriptions)


def _pointtapi_room_thermostat_sensor_descriptions(
    data: dict[str, Any] | None = None,
) -> tuple[BoschPoinTTAPISensorEntityDescription, ...]:
    """Return sensors for each room thermostat (wth readings plus its list row)."""
    data = data or {}
    rt = ROOM_THERMOSTAT_TYPE
    descriptions: list[BoschPoinTTAPISensorEntityDescription] = []
    for row in _thermostat_valve_rows(data, rt):
        try:
            device_id = int(row.get("id"))
        except (TypeError, ValueError):
            continue

        def in_list(d, did=device_id):
            return _thermostat_valve_row_by_id(d, did, rt) is not None

        def device_info(u, d, lang=None, did=device_id):
            return _room_thermostat_device_info(u, d, did, lang)

        list_key = f"/devices/list/{rt}/{device_id}"
        wth = f"/devices/device{device_id}/wth"
        descriptions.extend(
            (
                BoschPoinTTAPISensorEntityDescription(
                    key=f"{wth}/temperatureActual",
                    translation_key="thermostat_valve_temperature_actual",
                    available_fn=lambda d, p=f"{wth}/temperatureActual": _path_available(d, p),
                    device_class=SensorDeviceClass.TEMPERATURE,
                    native_unit_of_measurement=UnitOfTemperature.CELSIUS,
                    state_class=SensorStateClass.MEASUREMENT,
                    device_info_fn=device_info,
                ),
                BoschPoinTTAPISensorEntityDescription(
                    key=f"{wth}/humidityActual",
                    translation_key="indoor_humidity",
                    available_fn=lambda d, p=f"{wth}/humidityActual": _path_available(d, p),
                    device_class=SensorDeviceClass.HUMIDITY,
                    native_unit_of_measurement="%",
                    state_class=SensorStateClass.MEASUREMENT,
                    device_info_fn=device_info,
                ),
                BoschPoinTTAPISensorEntityDescription(
                    key=f"{list_key}/signal",
                    translation_key="thermostat_valve_signal_strength",
                    native_unit_of_measurement="%",
                    icon="mdi:signal",
                    entity_category=EntityCategory.DIAGNOSTIC,
                    value_fn=lambda d, did=device_id: _thermostat_valve_field(
                        d, did, "signal", rt
                    ),
                    available_fn=in_list,
                    device_info_fn=device_info,
                ),
                BoschPoinTTAPISensorEntityDescription(
                    key=f"{list_key}/battery",
                    translation_key="thermostat_valve_battery",
                    icon="mdi:battery",
                    entity_category=EntityCategory.DIAGNOSTIC,
                    value_fn=lambda d, did=device_id: _thermostat_valve_battery(
                        d, did, rt
                    ),
                    available_fn=in_list,
                    device_info_fn=device_info,
                ),
                BoschPoinTTAPISensorEntityDescription(
                    key=f"{list_key}/zone",
                    translation_key="thermostat_valve_zone",
                    entity_category=EntityCategory.DIAGNOSTIC,
                    value_fn=lambda d, did=device_id: _thermostat_valve_zone_name(
                        d, did, rt
                    ),
                    available_fn=in_list,
                    device_info_fn=device_info,
                ),
                BoschPoinTTAPISensorEntityDescription(
                    key=f"{list_key}/protocol",
                    translation_key="thermostat_valve_protocol",
                    entity_category=EntityCategory.DIAGNOSTIC,
                    value_fn=lambda d, did=device_id: _thermostat_valve_protocol_name(
                        d, did, rt
                    ),
                    available_fn=in_list,
                    device_info_fn=device_info,
                ),
            )
        )
    return tuple(descriptions)


def _pointtapi_thermostat_valve_switch_descriptions(
    data: dict[str, Any] | None = None,
) -> tuple["BoschPoinTTAPISwitchEntityDescription", ...]:
    """Return child-lock switches for thermostat valves advertised in /devices/list."""
    data = data or {}
    descriptions: list[BoschPoinTTAPISwitchEntityDescription] = []

    # Support the compact /devices/list view and the full device tree under
    # /devices/device{N}/... used by some EasyControl dumps.
    discovered: set[str] = set()

    for row in _thermostat_valve_rows(data):
        try:
            valve_id = int(row.get("id"))
        except (TypeError, ValueError):
            continue

        path = _thermostat_valve_child_lock_path(data, valve_id)
        if not path:
            continue
        discovered.add(path)

    for key in sorted((data or {}).keys()):
        if not key.startswith("/devices/device"):
            continue
        if not any(
            f"/{head}/childLock" in key for head in ("etrv", "thermostat", "wth")
        ):
            continue
        if key.endswith("/enabled"):
            discovered.add(key)
            continue
        if key.endswith("/childLock"):
            obj = (data or {}).get(key)
            if isinstance(obj, dict):
                refs = obj.get("references")
                if isinstance(refs, list):
                    for ref in refs:
                        if isinstance(ref, dict) and isinstance(ref.get("id"), str):
                            ref_id = ref["id"]
                            if ref_id.endswith("/enabled"):
                                discovered.add(ref_id)
                                break

    for path in sorted(discovered):
        descriptions.append(
            BoschPoinTTAPISwitchEntityDescription(
                key=path,
                translation_key="thermostat_valve_child_lock",
                on_value="true",
                off_value="false",
                entity_category=EntityCategory.CONFIG,
                device_info_fn=lambda u, d, lang=None, p=path: _thermostat_valve_device_info_for_path(
                    u, d, p, lang
                ),
            )
        )

    return tuple(descriptions)


def _notification_entries(data: dict[str, Any]) -> list[Any] | None:
    """Extract the alert list from /notifications.

    The live CT200 returns the list under "value" (type errorList, verified
    2026-06-05); homecom_alt observed "values" on other device types — read
    both defensively. Returns None when the path is absent (sensor unavailable).
    """
    obj = data.get("/notifications") if data else None
    if not isinstance(obj, dict):
        return None
    entries = obj.get("values")
    if entries is None:
        entries = obj.get("value")
    return entries if isinstance(entries, list) else []


def _notifications_count(data: dict[str, Any]) -> int | None:
    """State for the notifications sensor: active alert count."""
    entries = _notification_entries(data)
    return None if entries is None else len(entries)


def _notifications_attributes(data: dict[str, Any]) -> dict[str, Any] | None:
    """Attributes for the notifications sensor: the raw alert entries."""
    entries = _notification_entries(data)
    return None if entries is None else {"notifications": entries}


# ── Gas usage helper functions ────────────────────────────────────────────────
#
# The Bosch /energy/history endpoint returns ~20 daily entries from a window
# that's typically 6+ weeks old (and rejects pagination params with 403), so
# it's useless for "today". Instead, /energy/historyHourly is paginated
# forward to today by the coordinator and the hourly entries are aggregated
# into both daily and hourly sensor values below.
#
# Date format quirk: API returns "DD-MM-YYYY" with a frozen / wrong year
# (commonly 2024 even now). We compare DD-MM only and trust the time-of-day
# context for "today". Hour `h` is a stringified 0-23.


def _today_dm() -> str:
    """Return today's DD-MM string in local time (matches API date prefix)."""
    return dt_util.now().strftime("%d-%m")


def _today_hourly_entries(data: dict[str, Any]) -> list[dict[str, Any]]:
    """Return all hourly entries whose date prefix matches today."""
    history = data.get("/energy/historyHourly") or {}
    val = history.get("value") if isinstance(history, dict) else None
    if not isinstance(val, list) or not val:
        return []
    if isinstance(val[0], dict) and "entries" in val[0]:
        entries = val[0].get("entries") or []
    else:
        entries = val
    today = _today_dm()
    return [e for e in entries if isinstance(e, dict) and str(e.get("d", ""))[:5] == today]


def _gas_ch_today(data: dict[str, Any]) -> float | None:
    entries = _today_hourly_entries(data)
    if not entries:
        return None
    return round(sum((e.get("gCh") or 0.0) for e in entries), 2)


def _gas_hw_today(data: dict[str, Any]) -> float | None:
    entries = _today_hourly_entries(data)
    if not entries:
        return None
    return round(sum((e.get("gHw") or 0.0) for e in entries), 2)


def _gas_total_today(data: dict[str, Any]) -> float | None:
    entries = _today_hourly_entries(data)
    if not entries:
        return None
    return round(sum((e.get("gCh") or 0.0) + (e.get("gHw") or 0.0) for e in entries), 2)


def _start_of_today() -> Any:
    """Return start of today in local timezone for last_reset."""
    return dt_util.start_of_local_day()


# ── Heat pump energy (Polo fork) ─────────────────────────────────────────────
# Heat pumps report the same /energy/historyHourly records as boilers, but
# with electric fields instead of gas: eCh/eHw/eCo = electricity used for
# heating / hot water / cooling, pChH/pHwH/pCo = heat produced, aCh/aHw =
# backup (electric) heater. Values are whole kWh per hour bucket.

HP_ELECTRIC_FIELDS = ("eCh", "eHw", "eCo")
HP_HEAT_FIELDS = ("pChH", "pHwH", "pCo")


def _hourly_entries(data: dict[str, Any]) -> list[dict[str, Any]]:
    history = data.get("/energy/historyHourly") or {}
    val = history.get("value") if isinstance(history, dict) else None
    if not isinstance(val, list) or not val:
        return []
    if isinstance(val[0], dict) and "entries" in val[0]:
        return [e for e in (val[0].get("entries") or []) if isinstance(e, dict)]
    return [e for e in val if isinstance(e, dict)]


def _is_heat_pump(data: dict[str, Any] | None) -> bool:
    """True when the energy records carry heat-pump (electric) fields, not gas."""
    entries = _hourly_entries(data or {})
    return bool(entries) and any("eCh" in e for e in entries) and not any(
        "gCh" in e for e in entries
    )


def _hp_sum_today(*fields: str) -> Callable[[dict[str, Any]], float | None]:
    def _fn(data: dict[str, Any]) -> float | None:
        entries = _today_hourly_entries(data)
        if not entries:
            return None
        return round(sum(float(e.get(f) or 0.0) for e in entries for f in fields), 2)

    return _fn


def _hp_cop_today(data: dict[str, Any]) -> float | None:
    """Heat produced / electricity used today (all modes)."""
    entries = _today_hourly_entries(data)
    used = sum(float(e.get(f) or 0.0) for e in entries for f in HP_ELECTRIC_FIELDS)
    made = sum(float(e.get(f) or 0.0) for e in entries for f in HP_HEAT_FIELDS)
    if used <= 0:
        return None
    return round(made / used, 2)


# Sensors that only make sense on a gas boiler: on a heat pump the CT200
# serves 0 / boiler-semantics values for them.
HP_SKIP_SENSOR_KEYS = frozenset(
    {
        "/energy/history_ch",
        "/energy/history_hw",
        "/energy/history_total",
        "/energy/historyHourly_ch",
        "/energy/historyHourly_hw",
        "/energy/historyHourly_total",
        "/heatSources/returnTemperature",
        "/heatSources/numberOfStarts",
        "/system/appliance/systemPressure",
        "/system/appliance/status",
        "/heatingCircuits/hc1/supplyTemperatureSetpoint",
        "/heatingCircuits/hc1/powerSetpoint",
        "/gateway/ui/eco",
    }
)


def _hp_energy_description(
    key: str, translation_key: str, fields: tuple[str, ...]
) -> BoschPoinTTAPISensorEntityDescription:
    return BoschPoinTTAPISensorEntityDescription(
        key=key,
        translation_key=translation_key,
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL,
        value_fn=_hp_sum_today(*fields),
        last_reset_fn=_start_of_today,
    )


def _pointtapi_heat_pump_sensor_descriptions() -> list[BoschPoinTTAPISensorEntityDescription]:
    return [
        _hp_energy_description("/energy/hp_electric_heating", "hp_electric_heating_today", ("eCh",)),
        _hp_energy_description("/energy/hp_electric_hot_water", "hp_electric_hot_water_today", ("eHw",)),
        _hp_energy_description("/energy/hp_electric_cooling", "hp_electric_cooling_today", ("eCo",)),
        _hp_energy_description("/energy/hp_electric_total", "hp_electric_total_today", HP_ELECTRIC_FIELDS),
        _hp_energy_description("/energy/hp_heat_heating", "hp_heat_heating_today", ("pChH",)),
        _hp_energy_description("/energy/hp_heat_hot_water", "hp_heat_hot_water_today", ("pHwH",)),
        _hp_energy_description("/energy/hp_heat_cooling", "hp_heat_cooling_today", ("pCo",)),
        _hp_energy_description("/energy/hp_backup_heater", "hp_backup_heater_today", ("aCh", "aHw")),
        BoschPoinTTAPISensorEntityDescription(
            key="/energy/hp_cop",
            translation_key="hp_cop_today",
            state_class=SensorStateClass.MEASUREMENT,
            icon="mdi:heat-pump-outline",
            value_fn=_hp_cop_today,
        ),
    ]


# ── Hourly gas usage helper functions ────────────────────────────────────────


def _current_hour_entry(data: dict[str, Any]) -> dict[str, Any] | None:
    """Find the entry matching today's date AND the current local hour."""
    entries = _today_hourly_entries(data)
    if not entries:
        return None
    now_h = dt_util.now().hour
    for entry in reversed(entries):
        try:
            if int(entry.get("h")) == now_h:
                return entry
        except (TypeError, ValueError):
            continue
    # No match for current hour yet — fall back to the latest available
    return entries[-1]


def _gas_ch_hourly(data: dict[str, Any]) -> float | None:
    e = _current_hour_entry(data)
    return None if e is None else (e.get("gCh") or 0.0)


def _gas_hw_hourly(data: dict[str, Any]) -> float | None:
    e = _current_hour_entry(data)
    return None if e is None else (e.get("gHw") or 0.0)


def _gas_total_hourly(data: dict[str, Any]) -> float | None:
    e = _current_hour_entry(data)
    if e is None:
        return None
    return round((e.get("gCh") or 0.0) + (e.get("gHw") or 0.0), 2)


def _appliance_display_code(data: dict[str, Any]) -> str | None:
    raw = _val(data, "/system/appliance/displayCode")
    if raw is None:
        return None
    text = str(raw).strip()
    return text or None


def _appliance_cause_code(data: dict[str, Any]) -> int | None:
    return _coerce_int_like(_val(data, "/system/appliance/causeCode"))


def _appliance_optional_code(data: dict[str, Any], path: str) -> int | None:
    """Parse optional diagnostic codes (service/blocking/locking) when numeric."""
    raw = _val(data, path)
    if raw is None:
        return None
    if isinstance(raw, bool):
        return None
    if isinstance(raw, str):
        value = raw.strip().lower()
        if value in {"", "true", "false", "on", "off", "yes", "no"}:
            return None
    return _coerce_int_like(raw)


def _appliance_codes(data: dict[str, Any]) -> tuple[
    str | None,
    int | None,
    bool | None,
    bool | None,
    int | None,
    int | None,
]:
    """Return the repeated appliance status values used by both state and attributes."""
    display = _appliance_display_code(data)
    cause = _appliance_cause_code(data)
    blocking = _resolve_on_off(_val(data, "/system/appliance/blockingError"))
    locking = _resolve_on_off(_val(data, "/system/appliance/lockingError"))
    blocking_code = _appliance_optional_code(data, "/system/appliance/blockingError")
    locking_code = _appliance_optional_code(data, "/system/appliance/lockingError")
    return display, cause, blocking, locking, blocking_code, locking_code


def _appliance_status_state(data: dict[str, Any]) -> str | None:
    display, cause, blocking, locking, blocking_code, locking_code = _appliance_codes(data)

    # Single mapping table, context-aware lookup order:
    # locking pair -> blocking pair -> service pair.
    if locking is True:
        if display is not None and locking_code is not None:
            status = _APPLIANCE_STATUS_BY_CODE.get((display, locking_code))
            if status is not None:
                return status
        return "locking_fault_code_active"

    if blocking is True:
        if display is not None and blocking_code is not None:
            status = _APPLIANCE_STATUS_BY_CODE.get((display, blocking_code))
            if status is not None:
                return status
        return "blocking_fault_code_active"

    if display is not None and cause is not None:
        status = _APPLIANCE_STATUS_BY_CODE.get((display, cause))
        if status is not None:
            return status

    if display is None and cause is None and blocking is None and locking is None:
        return None

    if cause is not None:
        status = _APPLIANCE_STATUS_BY_CAUSE.get(cause)
        if status is not None:
            return status
        if 242 <= cause <= 259:
            return "internal_error_service_required"
    return "unknown"


def _appliance_status_attributes(data: dict[str, Any]) -> dict[str, Any] | None:
    display, cause, blocking, locking, blocking_code, locking_code = _appliance_codes(data)
    if display is None and cause is None and blocking is None and locking is None:
        return None
    attrs: dict[str, Any] = {
        "display_code": display,
        "cause_code": cause,
    }
    if blocking is not None:
        attrs["blocking_error"] = blocking
    if blocking_code is not None:
        attrs["blocking_code"] = blocking_code
    if locking is not None:
        attrs["locking_error"] = locking
    if locking_code is not None:
        attrs["locking_code"] = locking_code
    return attrs


def _appliance_status_available(data: dict[str, Any]) -> bool:
    return any(
        _val(data, f"/system/appliance/{key}") is not None
        for key in ("displayCode", "causeCode", "blockingError", "lockingError")
    )


def _heat_demand_type_state(data: dict[str, Any]) -> str | None:
    """Map /heatSources/flameIndication to a stable demand-type state key."""
    raw = _val(data, "/heatSources/flameIndication")
    if not isinstance(raw, str):
        return None
    value = raw.strip().lower()
    if value in {"off", "ch", "dhw"}:
        return value
    return None


# Zone /status -> HVAC action. Unknown values map to None (unknown), never to
# COOLING — these appliances are heating-only.
_ZONE_STATUS_ACTIONS = {
    "idle": HVACAction.IDLE,
    "heat request": HVACAction.HEATING,
}


class _BoschPoinTTAPICoordinatorEntity(CoordinatorEntity[PoinTTAPIDataUpdateCoordinator]):
    """Coordinator entity that applies already-loaded data on registration."""

    @property
    def device_info(self) -> DeviceInfo | None:
        return _link_via_device_id(self, super().device_info)

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self._handle_coordinator_update()


class BoschPoinTTAPIClimateEntity(_BoschPoinTTAPICoordinatorEntity, ClimateEntity):
    """Climate entity for one POINTTAPI zone: current/setpoint from coordinator.data."""

    _attr_has_entity_name = True
    _attr_name = None
    _attr_temperature_unit = UnitOfTemperature.CELSIUS
    _attr_hvac_modes = [HVACMode.AUTO, HVACMode.HEAT, HVACMode.OFF]
    _attr_supported_features = (
        ClimateEntityFeature.TARGET_TEMPERATURE
        | ClimateEntityFeature.TURN_OFF
        | ClimateEntityFeature.TURN_ON
        | ClimateEntityFeature.PRESET_MODE
    )

    def __init__(
        self,
        coordinator: PoinTTAPIDataUpdateCoordinator,
        entry_id: str,
        uuid: str,
        zone_id: str = "zn1",
    ) -> None:
        super().__init__(coordinator)
        self._entry_id = entry_id
        self._uuid = uuid
        self._language = _coordinator_language(coordinator)
        self._zone_id = zone_id
        # Setpoint in force before HVACMode.OFF wrote min_temp, so OFF -> HEAT
        # can put it back. None when we did not observe the transition.
        self._pre_off_target: float | None = None
        self._attr_unique_id = f"{entry_id}_pointtapi_{zone_id}"
        self._attr_device_info = _resolve_device_info(
            uuid,
            f"/zones/{zone_id}",
            language=self._language,
            data=coordinator.data or {},
        )
        self._current: float | None = None
        self._target: float | None = None
        self._hvac_mode = HVACMode.HEAT
        self._hvac_action: HVACAction | None = None

    @callback
    def _handle_coordinator_update(self) -> None:
        """Read from coordinator.data and set state.

        OFF detection: the API doesn't support hc1/control="off", so we
        implement OFF as manual mode + min temp. Detect this state to keep
        the OFF indicator stable across coordinator polls.
        """
        data = self.coordinator.data or {}
        boost_zone_id = self._boost_zone_id
        observed_boost = None
        if boost_zone_id is not None:
            boost_mode = _val(data, "/heatingCircuits/hc1/boostMode")
            if boost_mode is not None:
                observed_boost = (
                    boost_mode == "on"
                    and boost_zone_id in _boost_zone_values(data, "zones")
                )
                self.coordinator.reconcile_pending_boost_intent(
                    boost_zone_id, observed_boost
                )
        self._current = _val(data, f"/zones/{self._zone_id}/temperatureActual")
        self._target = _val(data, f"/zones/{self._zone_id}/temperatureHeatingSetpoint")
        if self._target is None:
            # Some payloads expose manual setpoint only in manualTemperatureHeating.
            self._target = _val(data, f"/zones/{self._zone_id}/manualTemperatureHeating")
        user_mode = _val(data, f"/zones/{self._zone_id}/userMode")
        manual_temp = _val(data, f"/zones/{self._zone_id}/manualTemperatureHeating")
        zone_status = _val(data, f"/zones/{self._zone_id}/status")
        # OFF = manual mode with temp at or below minimum
        try:
            is_off = (
                user_mode == "manual"
                and manual_temp is not None
                and float(manual_temp) <= self.min_temp
            )
        except (TypeError, ValueError):
            # Malformed manual-temp value -> don't crash the callback.
            is_off = False
        if is_off:
            self._hvac_mode = HVACMode.OFF
            self._hvac_action = HVACAction.OFF
        else:
            self._hvac_mode = HVACMode.AUTO if user_mode == "clock" else HVACMode.HEAT
            self._hvac_action = (
                _ZONE_STATUS_ACTIONS.get(zone_status.strip().lower())
                if isinstance(zone_status, str)
                else None
            )
        self.async_write_ha_state()

    @property
    def current_temperature(self) -> float | None:
        return self._current

    @property
    def target_temperature(self) -> float | None:
        return self._target

    @property
    def hvac_mode(self) -> str:
        return self._hvac_mode

    @property
    def hvac_action(self) -> HVACAction | None:
        return self._hvac_action

    @property
    def preset_modes(self) -> list[str]:
        """Return available preset modes for this zone."""
        zone_id = self._boost_zone_id
        data = self.coordinator.data or {}
        if zone_id is None or not _boost_shortcut_operable(data):
            return [PRESET_NONE]
        allowed_zones = _boost_zone_values(data, "allowedZones")
        if zone_id in allowed_zones:
            return [PRESET_NONE, PRESET_BOOST]
        return [PRESET_NONE]

    @property
    def preset_mode(self) -> str:
        """Return PRESET_BOOST when this zone is in the native selected-zone list, else PRESET_NONE."""
        zone_id = self._boost_zone_id
        data = self.coordinator.data or {}
        if zone_id is not None:
            pending = self.coordinator.pending_boost_intent(zone_id)
            if pending is True:
                return PRESET_BOOST
            if pending is False:
                return PRESET_NONE
        if (
            zone_id is not None
            and _val(data, "/heatingCircuits/hc1/boostMode") == "on"
            and zone_id in _boost_zone_values(data, "zones")
        ):
            return PRESET_BOOST
        return PRESET_NONE

    @property
    def _boost_zone_id(self) -> int | None:
        """Return the numeric POINTTAPI zone id, when the zone is valid."""
        value = self._zone_id[2:] if self._zone_id.startswith("zn") else ""
        return int(value) if value.isdigit() else None

    @property
    def min_temp(self) -> float:
        return 5.0

    @property
    def max_temp(self) -> float:
        return 30.0

    async def async_set_temperature(self, **kwargs) -> None:
        """Set target temperature via POINTTAPI PUT.

        In clock mode this writes a temporary override that keeps the schedule
        running until its next switch point, like the EasyControl app (#101).
        Otherwise it switches to manual first, since manualTemperatureHeating
        has no effect while the zone follows its clock program.
        """
        temperature = kwargs.get("temperature")
        if temperature is None:
            return
        zone = f"/zones/{self._zone_id}"
        user_mode = _val(self.coordinator.data or {}, f"{zone}/userMode")
        try:
            if user_mode == "clock":
                await self.coordinator.client.put(
                    f"{zone}/clockOverride/temperatureHeating", float(temperature)
                )
            else:
                await self.coordinator.client.put(f"{zone}/userMode", "manual")
                await self.coordinator.client.put(
                    f"{zone}/manualTemperatureHeating", float(temperature)
                )
            self._target = float(temperature)
            self.async_write_ha_state()
            await self.coordinator.async_request_refresh()
        except ConfigEntryAuthFailed:
            raise
        except Exception as err:
            await self.coordinator.async_request_refresh()
            raise HomeAssistantError(
                f"POINTTAPI set temperature failed: {err}"
            ) from err

    async def async_set_hvac_mode(self, hvac_mode: str) -> None:
        """Set HVAC mode via zone userMode semantics.

        - AUTO -> clock (program/schedule mode)
        - HEAT -> manual mode
        - OFF  -> manual mode + min temp
        """
        if hvac_mode == HVACMode.OFF:
            try:
                if self._hvac_mode != HVACMode.OFF and self._target is not None:
                    self._pre_off_target = float(self._target)
                await self.coordinator.client.put(f"/zones/{self._zone_id}/userMode", "manual")
                await self.coordinator.client.put(f"/zones/{self._zone_id}/manualTemperatureHeating", self.min_temp)
                self._hvac_mode = hvac_mode
                self.async_write_ha_state()
                await self.coordinator.async_request_refresh()
            except ConfigEntryAuthFailed:
                raise
            except Exception as err:
                await self.coordinator.async_request_refresh()
                raise HomeAssistantError(
                    f"POINTTAPI set hvac_mode OFF failed: {err}"
                ) from err
            return

        was_off = self._hvac_mode == HVACMode.OFF
        if hvac_mode == HVACMode.AUTO:
            path = f"/zones/{self._zone_id}/userMode"
            value = "clock"
        else:
            path = f"/zones/{self._zone_id}/userMode"
            value = "manual"
        try:
            await self.coordinator.client.put(path, value)
            # Leaving OFF needs the setpoint back as well: OFF is stored as
            # manual + min_temp, so restoring only the mode leaves the zone at
            # min_temp and the next poll re-detects OFF and reverts the UI.
            if was_off:
                restored = (
                    self._pre_off_target
                    if self._pre_off_target is not None
                    and self._pre_off_target > self.min_temp
                    else self.min_temp + 0.5
                )
                await self.coordinator.client.put(
                    f"/zones/{self._zone_id}/manualTemperatureHeating", restored
                )
                self._target = restored
                self._pre_off_target = None
            self._hvac_mode = hvac_mode
            self.async_write_ha_state()
            await self.coordinator.async_request_refresh()
        except ConfigEntryAuthFailed:
            raise
        except Exception as err:
            await self.coordinator.async_request_refresh()
            raise HomeAssistantError(
                f"POINTTAPI set hvac_mode failed: {err}"
            ) from err

    async def async_set_preset_mode(self, preset_mode: str) -> None:
        """Set or clear Boost for this zone through the coordinator helper."""
        zone_id = self._boost_zone_id
        if zone_id is None:
            raise HomeAssistantError(f"Invalid POINTTAPI zone id: {self._zone_id}")
        if preset_mode == PRESET_BOOST:
            if PRESET_BOOST not in self.preset_modes:
                raise HomeAssistantError("Boost is unavailable for this zone")
            self.coordinator.set_pending_boost_intent(zone_id, True)
            self.async_write_ha_state()
            try:
                await self.coordinator.async_set_zone_boost(zone_id, True)
            except Exception:
                self.coordinator.clear_pending_boost_intent(zone_id)
                self.async_write_ha_state()
                raise
            return
        if preset_mode in {PRESET_NONE, None}:
            self.coordinator.set_pending_boost_intent(zone_id, False)
            self.async_write_ha_state()
            try:
                await self.coordinator.async_set_zone_boost(zone_id, False)
            except Exception:
                self.coordinator.clear_pending_boost_intent(zone_id)
                self.async_write_ha_state()
                raise
            return
        raise HomeAssistantError(f"Unsupported POINTTAPI preset mode: {preset_mode}")


class BoschPoinTTAPIWaterHeaterEntity(
    _BoschPoinTTAPICoordinatorEntity, WaterHeaterEntity
):
    """Water heater entity for POINTTAPI dhw1: state and temps from coordinator.data."""

    _attr_has_entity_name = True
    _attr_name = None
    _attr_temperature_unit = UnitOfTemperature.CELSIUS
    _attr_supported_features = (
        WaterHeaterEntityFeature.TARGET_TEMPERATURE
        | WaterHeaterEntityFeature.OPERATION_MODE
    )

    def __init__(
        self,
        coordinator: PoinTTAPIDataUpdateCoordinator,
        entry_id: str,
        uuid: str,
    ) -> None:
        super().__init__(coordinator)
        self._entry_id = entry_id
        self._uuid = uuid
        self._language = _coordinator_language(coordinator)
        self._attr_unique_id = f"{entry_id}_pointtapi_dhw1"
        self._attr_device_info = _resolve_device_info(
            uuid, "/dhwCircuits/dhw1", language=self._language
        )
        self._current_temp: float | None = None
        self._target_temp: float | None = None
        self._operation_mode: str | None = None
        # User-friendly labels; mapped to/from API values via _OP_TO_API / _API_TO_OP
        self._attr_operation_list = ["Auto", "Off", "On"]
        # Populate initial state from already-fetched coordinator data
        self._sync_from_data()

    def _sync_from_data(self) -> None:
        """Populate local state from coordinator.data (no HA state write)."""
        data = self.coordinator.data or {}
        self._current_temp = _dhw_actual_temperature(data)
        self._target_temp = _val(data, "/dhwCircuits/dhw1/temperatureLevels/high")
        if self._target_temp is None:
            # Heat pumps flag the tank setpoint available:"false" (the heat
            # pump controller owns it) but still serve the real value, not a
            # 0 placeholder: show it read-only rather than nothing.
            raw = (
                (data.get("/dhwCircuits/dhw1/temperatureLevels/high") or {}).get("value")
            )
            if isinstance(raw, (int, float)) and raw > 0:
                self._target_temp = raw
        raw_op = _val(data, "/dhwCircuits/dhw1/operationMode")
        _LOGGER.debug("Water heater operationMode raw response: %s", data.get("/dhwCircuits/dhw1/operationMode"))
        self._operation_mode = _API_TO_OP.get(raw_op, raw_op) if raw_op else None

    @callback
    def _handle_coordinator_update(self) -> None:
        """Read from coordinator.data and update HA state."""
        self._sync_from_data()
        self.async_write_ha_state()

    @property
    def current_temperature(self) -> float | None:
        return self._current_temp

    @property
    def target_temperature(self) -> float | None:
        return self._target_temp

    @property
    def current_operation(self) -> str | None:
        return self._operation_mode

    @property
    def min_temp(self) -> float:
        return 30.0

    @property
    def max_temp(self) -> float:
        return 60.0

    async def async_set_temperature(self, **kwargs) -> None:
        """Set target temperature via POINTTAPI PUT (task 6.3)."""
        temperature = kwargs.get("temperature")
        if temperature is None:
            return
        path = "/dhwCircuits/dhw1/temperatureLevels/high"
        try:
            await self.coordinator.client.put(path, float(temperature))
            self._target_temp = float(temperature)
            self.async_write_ha_state()
            await self.coordinator.async_request_refresh()
        except ConfigEntryAuthFailed:
            raise
        except Exception as err:
            await self.coordinator.async_request_refresh()
            raise HomeAssistantError(
                f"POINTTAPI water heater set temperature failed: {err}"
            ) from err

    async def async_set_operation_mode(self, operation_mode: str) -> None:
        """Set operation mode via POINTTAPI PUT."""
        if operation_mode not in self._attr_operation_list:
            return
        api_value = _OP_TO_API.get(operation_mode, operation_mode)
        path = "/dhwCircuits/dhw1/operationMode"
        _LOGGER.debug("Setting water heater mode: %s -> API value: %s", operation_mode, api_value)
        try:
            await self.coordinator.client.put(path, api_value)
            self._operation_mode = operation_mode
            self.async_write_ha_state()
            await self.coordinator.async_request_refresh()
        except ConfigEntryAuthFailed:
            raise
        except Exception as err:
            await self.coordinator.async_request_refresh()
            raise HomeAssistantError(
                f"POINTTAPI water heater set operation_mode failed: {err}"
            ) from err


def _pointtapi_zone_valve_sensor_descriptions(
    data: dict[str, Any] | None = None,
) -> tuple[BoschPoinTTAPISensorEntityDescription, ...]:
    """Return valve-position sensor descriptions for every zone present in data."""
    if not data:
        return ()

    ordered_zone_ids = _zone_ids_with_reference(data, "actualValvePosition")
    return tuple(
        BoschPoinTTAPISensorEntityDescription(
            key=f"/zones/{zone_id}/actualValvePosition",
            translation_key="valve_position",
            native_unit_of_measurement="%",
            entity_category=EntityCategory.DIAGNOSTIC,
        )
        for zone_id in ordered_zone_ids
    )


def _zone_clock_program_id(data: dict[str, Any], zone_id: str) -> str | None:
    """Return program id (e.g. pg3) assigned to a zone via clockProgram."""
    raw = _val(data, f"/zones/{zone_id}/clockProgram")
    if raw is None:
        return None

    try:
        # API exposes floatValue for clockProgram (e.g. 3.0).
        program_index = int(float(raw))
    except (TypeError, ValueError):
        return None

    if program_index <= 0:
        return None
    return f"pg{program_index}"


def _zone_assigned_program_name(data: dict[str, Any], zone_id: str) -> str | None:
    """Resolve zone assigned program name from /programs/{pg}/name.

    Returns decoded base64 name when available, otherwise falls back to the
    program id (e.g. pg3). If mapping data is absent, returns None.
    """
    program_id = _zone_clock_program_id(data, zone_id)
    if program_id is None:
        return None

    raw_name = _val(data, f"/programs/{program_id}/name")
    decoded_name = _decode_zone_name(raw_name)
    if isinstance(decoded_name, str) and decoded_name.strip():
        return decoded_name

    return program_id


def _zone_assigned_program_attributes(
    data: dict[str, Any], zone_id: str
) -> dict[str, Any] | None:
    """Expose resolved program id/path as extra attributes for debugging/UI."""
    program_id = _zone_clock_program_id(data, zone_id)
    if program_id is None:
        return None
    attributes: dict[str, Any] = {
        "program_id": program_id,
        "program_name_path": f"/programs/{program_id}/name",
    }
    schedule = _program_week_schedule(_val(data, f"/programs/{program_id}/week"))
    if schedule:
        attributes["schedule"] = schedule
    return attributes


_WEEK_PROGRAM_DAYS = {
    "Mo": "monday",
    "Tu": "tuesday",
    "We": "wednesday",
    "Th": "thursday",
    "Fr": "friday",
    "Sa": "saturday",
    "Su": "sunday",
}


def _program_week_schedule(raw: Any) -> dict[str, list[dict[str, Any]]] | None:
    """Turn a weekProgram value into switch points per weekday (#78).

    Entries look like {"d": "Mo", "t": 990, "Th": 20.5}: t is minutes after
    midnight, Th the target temperature from that time on.
    """
    if not isinstance(raw, list):
        return None
    schedule: dict[str, list[dict[str, Any]]] = {day: [] for day in _WEEK_PROGRAM_DAYS.values()}
    for point in raw:
        if not isinstance(point, dict):
            continue
        day = _WEEK_PROGRAM_DAYS.get(point.get("d"))
        minutes, temperature = point.get("t"), point.get("Th")
        if day is None or not isinstance(minutes, int) or not 0 <= minutes < 1440:
            continue
        schedule[day].append(
            {"time": f"{minutes // 60:02d}:{minutes % 60:02d}", "temperature": temperature}
        )
    return schedule if any(schedule.values()) else None


def _program_names_by_index(data: dict[str, Any]) -> dict[int, str]:
    """Return available program names keyed by numeric program index.

    Built from the expanded `/programs/pgN/name` resources the coordinator
    walks; names are base64-decoded when needed. There is no `/programs/list`
    to read — unlike `/devices`, the `/programs` root advertises its programs
    as `pgN` references, and `_program_roots` consumes that listing to pick
    walk roots without storing it.
    """
    program_names: dict[int, str] = {}

    for path in data:
        if not (
            isinstance(path, str)
            and path.startswith("/programs/pg")
            and path.endswith("/name")
        ):
            continue
        raw = path[len("/programs/pg") : -len("/name")]
        try:
            index = int(raw)
        except ValueError:
            continue

        decoded = _decode_zone_name(_val(data, path))
        if isinstance(decoded, str) and decoded.strip():
            program_names[index] = decoded
        else:
            program_names.setdefault(index, f"pg{index}")

    return program_names


def _zone_program_option_map(data: dict[str, Any]) -> dict[str, int]:
    """Map display labels to clockProgram numeric values.

    Duplicate labels are disambiguated by appending the program id.
    """
    names_by_index = _program_names_by_index(data)
    if not names_by_index:
        return {}

    option_map: dict[str, int] = {}
    used_labels: set[str] = set()
    for index in sorted(names_by_index):
        base = names_by_index.get(index, f"pg{index}")
        label = base.strip() if isinstance(base, str) else f"pg{index}"
        if not label:
            label = f"pg{index}"
        if label in used_labels:
            label = f"{label} (pg{index})"
        used_labels.add(label)
        option_map[label] = index
    return option_map


def _zone_program_current_option(data: dict[str, Any], zone_id: str) -> str | None:
    """Resolve the currently assigned program display label for one zone."""
    raw = _val(data, f"/zones/{zone_id}/clockProgram")
    try:
        current_index = int(float(raw))
    except (TypeError, ValueError):
        return None

    for label, index in _zone_program_option_map(data).items():
        if index == current_index:
            return label
    return None


def _zone_program_write_value(option: str, data: dict[str, Any]) -> int:
    """Map a selected display label to the API clockProgram value."""
    option_map = _zone_program_option_map(data)
    if option not in option_map:
        raise HomeAssistantError(f"Unsupported program option: {option}")
    return option_map[option]


def _pointtapi_zone_program_select_descriptions(
    data: dict[str, Any] | None = None,
) -> tuple["BoschPoinTTAPISelectEntityDescription", ...]:
    """Return one program select per discovered zone."""
    if not data:
        return ()

    return tuple(
        BoschPoinTTAPISelectEntityDescription(
            key=f"/zones/{zone_id}/clockProgram",
            translation_key="assigned_program_select",
            options_fn=lambda d: tuple(_zone_program_option_map(d).keys()),
            current_option_fn=lambda d, zid=zone_id: _zone_program_current_option(d, zid),
            option_to_value_fn=lambda option, d: _zone_program_write_value(option, d),
        )
        for zone_id in pointtapi_zone_ids(data)
    )


def _pointtapi_zone_mode_select_descriptions(
    data: dict[str, Any] | None = None,
) -> tuple["BoschPoinTTAPISelectEntityDescription", ...]:
    """Return one translated zone-mode select for every discovered zone."""
    if not data:
        return ()

    return tuple(
        BoschPoinTTAPISelectEntityDescription(
            key=f"/zones/{zone_id}/userMode",
            translation_key="zone_mode",
            options=("clock", "manual"),
        )
        for zone_id in pointtapi_zone_ids(data)
    )


def _pointtapi_zone_assigned_program_sensor_descriptions(
    data: dict[str, Any] | None = None,
) -> tuple[BoschPoinTTAPISensorEntityDescription, ...]:
    """Return one sensor per zone exposing the assigned schedule/program name."""
    if not data:
        return ()

    return tuple(
        BoschPoinTTAPISensorEntityDescription(
            key=f"/zones/{zone_id}/assignedProgramName",
            translation_key="assigned_program",
            value_fn=lambda d, zid=zone_id: _zone_assigned_program_name(d, zid),
            attributes_fn=lambda d, zid=zone_id: _zone_assigned_program_attributes(d, zid),
            available_fn=lambda d, zid=zone_id: f"/zones/{zid}" in d,
        )
        for zone_id in pointtapi_zone_ids(data)
    )


def _pointtapi_zone_actual_temperature_sensor_descriptions(
    data: dict[str, Any] | None = None,
) -> tuple[BoschPoinTTAPISensorEntityDescription, ...]:
    """Return one average-temperature sensor for every discovered heating zone."""
    if not data:
        return ()

    return tuple(
        BoschPoinTTAPISensorEntityDescription(
            key=f"/zones/{zone_id}/temperatureActual",
            translation_key="zone_average_temperature",
            device_class=SensorDeviceClass.TEMPERATURE,
            native_unit_of_measurement=UnitOfTemperature.CELSIUS,
            state_class=SensorStateClass.MEASUREMENT,
            available_fn=lambda d, zid=zone_id: (
                f"/zones/{zid}/temperatureActual" in d
            ),
        )
        for zone_id in pointtapi_zone_ids(data)
    )


def _pointtapi_zone_optimum_start_state_sensor_descriptions(
    data: dict[str, Any] | None = None,
) -> tuple[BoschPoinTTAPISensorEntityDescription, ...]:
    """Return one raw optimum-start-state sensor per zone when advertised."""
    if not data:
        return ()

    zone_ids = _zone_ids_with_reference(data, "optimumStartState")
    return tuple(
        BoschPoinTTAPISensorEntityDescription(
            key=f"/zones/{zone_id}/optimumStartState",
            translation_key="optimum_start_state",
            entity_category=EntityCategory.DIAGNOSTIC,
        )
        for zone_id in zone_ids
    )


def _pointtapi_electricity_average_sensor_descriptions(
    data: dict[str, Any] | None = None,
) -> tuple[BoschPoinTTAPISensorEntityDescription, ...]:
    """Return electricity average sensors only when paths are available.

    Exposes /energy/electricity/dayAverage and /energy/electricity/monthAverage
    only when the appliance reports those resources as available.

    Deliberately carries no device_class/state_class: the paths are named
    "average", and an average that falls as well as rises is not a TOTAL. Given
    state_class=TOTAL plus last_reset, HA reads every decrease as a meter reset
    and the sensor becomes selectable as an Energy Dashboard source — wrong
    statistics that are painful to unwind. We still expose the numeric values
    with a kWh unit for user visibility, but keep them as plain informational
    sensors. Promote these only once someone has watched the value across a
    full day on real hardware.
    """
    if not data:
        return ()

    candidates = (
        ("/energy/electricity/dayAverage", "electricity_day_average"),
        ("/energy/electricity/monthAverage", "electricity_month_average"),
    )

    descriptions: list[BoschPoinTTAPISensorEntityDescription] = []
    for path, translation_key in candidates:
        if isinstance(data.get(path), dict) and _path_available(data, path):
            descriptions.append(
                BoschPoinTTAPISensorEntityDescription(
                    key=path,
                    translation_key=translation_key,
                    native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
                )
            )
    return tuple(descriptions)


def _pointtapi_open_window_switch_descriptions(
    data: dict[str, Any] | None = None,
) -> tuple["BoschPoinTTAPISwitchEntityDescription", ...]:
    """Return per-zone open-window detection enable switches.

    Switches are created only when the zone references include
    /zones/{id}/openWindowDetection.
    """
    if not data:
        return ()

    zone_ids = _zone_ids_with_reference(data, "openWindowDetection")
    return tuple(
        BoschPoinTTAPISwitchEntityDescription(
            key=f"/zones/{zone_id}/openWindowDetection/enabled",
            translation_key="open_window_detection",
            on_value="on",
            off_value="off",
            entity_category=EntityCategory.CONFIG,
        )
        for zone_id in zone_ids
    )


def _open_window_status(data: dict[str, Any], path: str) -> bool | None:
    """Map open-window status values to a boolean.

    Bosch zone status reports "open" or "closed".
    """
    raw = _val(data, path)
    if isinstance(raw, str):
        value = raw.strip().lower()
        if value == "open":
            return True
        if value == "closed":
            return False
    return None


def _pointtapi_open_window_binary_sensor_descriptions(
    data: dict[str, Any] | None = None,
) -> tuple["BoschPoinTTAPIBinarySensorEntityDescription", ...]:
    """Return per-zone open-window detection status binary sensors.

    Sensors are created only when the zone references include
    /zones/{id}/openWindowDetection.
    """
    if not data:
        return ()

    zone_ids = _zone_ids_with_reference(data, "openWindowDetection")
    return tuple(
        BoschPoinTTAPIBinarySensorEntityDescription(
            key=f"/zones/{zone_id}/openWindowDetection/status",
            translation_key="open_window_detected",
            device_class=BinarySensorDeviceClass.WINDOW,
            value_fn=lambda d, p=f"/zones/{zone_id}/openWindowDetection/status": _open_window_status(d, p),
        )
        for zone_id in zone_ids
    )


def _gateway_ui_has_eco_reference(data: dict[str, Any]) -> bool:
    """Return True when /gateway/ui references include /gateway/ui/eco."""
    ui = data.get("/gateway/ui") if data else None
    if not isinstance(ui, dict):
        return False
    refs = ui.get("references") or []
    return any(
        isinstance(ref, dict) and ref.get("id") == "/gateway/ui/eco"
        for ref in refs
    )


# Curated POINTTAPI sensors: path, name, device_class, entity_category
def _pointtapi_sensor_descriptions(
    data: dict[str, Any] | None = None,
) -> tuple[BoschPoinTTAPISensorEntityDescription, ...]:
    """Return all curated POINTTAPI sensor descriptions."""
    data = data or {}
    descriptions = [
        # ── Existing sensors ─────────────────────────────────────────────────
        BoschPoinTTAPISensorEntityDescription(
            key="/system/sensors/temperatures/outdoor_t1",
            translation_key="outdoor_temperature",
            device_class=SensorDeviceClass.TEMPERATURE,
            native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        ),
        BoschPoinTTAPISensorEntityDescription(
            key="/system/sensors/humidity/indoor_h1",
            translation_key="indoor_humidity",
            device_class=SensorDeviceClass.HUMIDITY,
            native_unit_of_measurement="%",
        ),
        BoschPoinTTAPISensorEntityDescription(
            key="/system/appliance/systemPressure",
            translation_key="system_pressure",
            device_class=SensorDeviceClass.PRESSURE,
            native_unit_of_measurement=UnitOfPressure.BAR,
            entity_category=EntityCategory.DIAGNOSTIC,
            # Boilers without a pressure sensor flag the path `used: "false"`
            # and serve 25.5, the EMS "no value" byte (0xFF / 10), not a reading (#100).
            value_fn=lambda d: None
            if (d.get("/system/appliance/systemPressure") or {}).get("used") == "false"
            else _val(d, "/system/appliance/systemPressure"),
        ),
        BoschPoinTTAPISensorEntityDescription(
            key="/gateway/wifi/rssi",
            translation_key="wifi_rssi",
            device_class=SensorDeviceClass.SIGNAL_STRENGTH,
            native_unit_of_measurement="dBm",
            entity_category=EntityCategory.DIAGNOSTIC,
        ),
        BoschPoinTTAPISensorEntityDescription(
            key="/gateway/wifi/versionFirmware",
            translation_key="wifi_firmware_version",
            entity_category=EntityCategory.DIAGNOSTIC,
        ),
        BoschPoinTTAPISensorEntityDescription(
            key="/heatingCircuits/hc1/boostRemainingTime",
            translation_key="boost_remaining_time",
            device_class=SensorDeviceClass.DURATION,
            native_unit_of_measurement=UnitOfTime.MINUTES,
            value_fn=_boost_remaining_minutes,
        ),
        # ── Gas usage sensors — daily totals for Energy Dashboard ────────────
        BoschPoinTTAPISensorEntityDescription(
            key="/energy/history_ch",
            translation_key="gas_heating_today",
            native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
            device_class=SensorDeviceClass.ENERGY,
            state_class=SensorStateClass.TOTAL,
            value_fn=_gas_ch_today,
            last_reset_fn=_start_of_today,
        ),
        BoschPoinTTAPISensorEntityDescription(
            key="/energy/history_hw",
            translation_key="gas_hot_water_today",
            native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
            device_class=SensorDeviceClass.ENERGY,
            state_class=SensorStateClass.TOTAL,
            value_fn=_gas_hw_today,
            last_reset_fn=_start_of_today,
        ),
        BoschPoinTTAPISensorEntityDescription(
            key="/energy/history_total",
            translation_key="gas_total_today",
            native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
            device_class=SensorDeviceClass.ENERGY,
            state_class=SensorStateClass.TOTAL,
            value_fn=_gas_total_today,
            last_reset_fn=_start_of_today,
        ),
        # ── Gas usage sensors — hourly breakdown ─────────────────────────────
        BoschPoinTTAPISensorEntityDescription(
            key="/energy/historyHourly_ch",
            translation_key="gas_heating_hourly",
            native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
            state_class=SensorStateClass.MEASUREMENT,
            value_fn=_gas_ch_hourly,
        ),
        BoschPoinTTAPISensorEntityDescription(
            key="/energy/historyHourly_hw",
            translation_key="gas_hot_water_hourly",
            native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
            state_class=SensorStateClass.MEASUREMENT,
            value_fn=_gas_hw_hourly,
        ),
        BoschPoinTTAPISensorEntityDescription(
            key="/energy/historyHourly_total",
            translation_key="gas_total_hourly",
            native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
            state_class=SensorStateClass.MEASUREMENT,
            value_fn=_gas_total_hourly,
        ),
        # ── Error / maintenance diagnostics (1b) ──────────────────────────────
        BoschPoinTTAPISensorEntityDescription(
            key="/system/appliance/blockingError",
            translation_key="blocking_error",
            entity_category=EntityCategory.DIAGNOSTIC,
        ),
        BoschPoinTTAPISensorEntityDescription(
            key="/system/appliance/lockingError",
            translation_key="locking_error",
            entity_category=EntityCategory.DIAGNOSTIC,
        ),
        BoschPoinTTAPISensorEntityDescription(
            key="/system/appliance/maintenanceRequest",
            translation_key="maintenance_request",
            entity_category=EntityCategory.DIAGNOSTIC,
        ),
        BoschPoinTTAPISensorEntityDescription(
            key="/system/appliance/displayCode",
            translation_key="display_code",
            entity_category=EntityCategory.DIAGNOSTIC,
        ),
        BoschPoinTTAPISensorEntityDescription(
            key="/system/appliance/causeCode",
            translation_key="cause_code",
            entity_category=EntityCategory.DIAGNOSTIC,
            value_fn=_appliance_cause_code,
        ),
        BoschPoinTTAPISensorEntityDescription(
            key="/system/appliance/status",
            translation_key="appliance_status",
            entity_category=EntityCategory.DIAGNOSTIC,
            value_fn=_appliance_status_state,
            attributes_fn=_appliance_status_attributes,
            available_fn=_appliance_status_available,
        ),
        # ── Firmware & circuit info (1c) ──────────────────────────────────────
        BoschPoinTTAPISensorEntityDescription(
            key="/gateway/versionFirmware",
            translation_key="firmware_version",
            entity_category=EntityCategory.DIAGNOSTIC,
        ),
        BoschPoinTTAPISensorEntityDescription(
            key="/heatingCircuits/hc1/supplyTemperatureSetpoint",
            translation_key="supply_temp_setpoint",
            device_class=SensorDeviceClass.TEMPERATURE,
            native_unit_of_measurement=UnitOfTemperature.CELSIUS,
            entity_category=EntityCategory.DIAGNOSTIC,
        ),
        BoschPoinTTAPISensorEntityDescription(
            key="/heatingCircuits/hc1/powerSetpoint",
            translation_key="boiler_power",
            native_unit_of_measurement="%",
            entity_category=EntityCategory.DIAGNOSTIC,
        ),
        BoschPoinTTAPISensorEntityDescription(
            key="/heatSources/actualSupplyTemperature",
            translation_key="actual_supply_temperature",
            device_class=SensorDeviceClass.TEMPERATURE,
            native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        ),
        BoschPoinTTAPISensorEntityDescription(
            key="/heatSources/actualModulation",
            translation_key="actual_modulation",
            native_unit_of_measurement="%",
            icon="mdi:signal-cellular-2",
        ),
        BoschPoinTTAPISensorEntityDescription(
            key="/heatSources/flameIndication",
            translation_key="heat_demand_type",
            value_fn=_heat_demand_type_state,
        ),
        BoschPoinTTAPISensorEntityDescription(
            key="/heatSources/returnTemperature",
            translation_key="return_temperature",
            device_class=SensorDeviceClass.TEMPERATURE,
            native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        ),
        # ── Solar circuit sensors ─────────────────────────────────────────────
        BoschPoinTTAPISensorEntityDescription(
            key="/solarCircuits/sc1/collectorTemperature",
            translation_key="collector_temperature",
            device_class=SensorDeviceClass.TEMPERATURE,
            native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        ),
        BoschPoinTTAPISensorEntityDescription(
            key="/solarCircuits/sc1/dhwTankBottomTemperature",
            translation_key="storage_temperature",
            device_class=SensorDeviceClass.TEMPERATURE,
            native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        ),
        BoschPoinTTAPISensorEntityDescription(
            key="/solarCircuits/sc1/pumpModulation",
            translation_key="pump_modulation",
            native_unit_of_measurement="%",
            entity_category=EntityCategory.DIAGNOSTIC,
        ),
        BoschPoinTTAPISensorEntityDescription(
            key="/solarCircuits/sc1/totalSolarGain",
            translation_key="total_gain",
            device_class=SensorDeviceClass.ENERGY,
            native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
            state_class=SensorStateClass.TOTAL_INCREASING,
        ),
        # ── DHW detail sensors (v0.31.0) ──────────────────────────────────────
        BoschPoinTTAPISensorEntityDescription(
            key="/dhwCircuits/dhw1/actualTemp",
            translation_key="dhw_actual_temperature",
            device_class=SensorDeviceClass.TEMPERATURE,
            native_unit_of_measurement=UnitOfTemperature.CELSIUS,
            state_class=SensorStateClass.MEASUREMENT,
            value_fn=_dhw_actual_temperature,
        ),
        # ── Heat-source / burner sensors (v0.31.0) ────────────────────────────
        BoschPoinTTAPISensorEntityDescription(
            key="/heatSources/numberOfStarts",
            translation_key="boiler_ignition_starts",
            state_class=SensorStateClass.TOTAL_INCREASING,
            icon="mdi:reload",
            entity_category=EntityCategory.DIAGNOSTIC,
            value_fn=lambda d: _coerce_int_like(_val(d, "/heatSources/numberOfStarts")),
        ),
        # ── Firmware update diagnostic timestamps (v0.32.0) ──────────────────
        BoschPoinTTAPISensorEntityDescription(
            key="/gateway/update/lastCheck",
            translation_key="last_update_check",
            device_class=SensorDeviceClass.TIMESTAMP,
            entity_category=EntityCategory.DIAGNOSTIC,
            value_fn=lambda d: _parse_update_timestamp(_val(d, "/gateway/update/lastCheck")),
        ),
        BoschPoinTTAPISensorEntityDescription(
            key="/gateway/update/lastUpdate",
            translation_key="last_update_applied",
            device_class=SensorDeviceClass.TIMESTAMP,
            entity_category=EntityCategory.DIAGNOSTIC,
            value_fn=lambda d: _parse_update_timestamp(_val(d, "/gateway/update/lastUpdate")),
        ),
        # ── Notifications (v1.0.0) — POINTTAPI parity with XMPP NotificationSensor ──
        BoschPoinTTAPISensorEntityDescription(
            key="/notifications",
            translation_key="notifications",
            entity_category=EntityCategory.DIAGNOSTIC,
            value_fn=_notifications_count,
            attributes_fn=_notifications_attributes,
            available_fn=lambda d: "/notifications" in (d or {}),
        ),
        # ── DHW thermal disinfect result (v1.0.0) ────────────────────────────
        BoschPoinTTAPISensorEntityDescription(
            key="/dhwCircuits/dhw1/thermalDisinfect/lastResult",
            translation_key="thermal_disinfect_last_result",
            entity_category=EntityCategory.DIAGNOSTIC,
        ),
    ]

    if isinstance(data.get("/gateway/zigbee/versionFirmware"), dict):
        descriptions.append(
            BoschPoinTTAPISensorEntityDescription(
                key="/gateway/zigbee/versionFirmware",
                translation_key="zigbee_firmware_version",
                entity_category=EntityCategory.DIAGNOSTIC,
            )
        )

    if _gateway_ui_has_eco_reference(data):
        descriptions.append(
            BoschPoinTTAPISensorEntityDescription(
                key="/gateway/ui/eco",
                translation_key="energy_efficiency",
                native_unit_of_measurement="%",
                state_class=SensorStateClass.MEASUREMENT,
                device_info_fn=lambda u, d, lang=None: _resolve_device_info(
                    u,
                    kind="energy_efficiency",
                    language=lang,
                    data=d,
                ),
            )
        )

    descriptions.extend(_pointtapi_zone_valve_sensor_descriptions(data))
    descriptions.extend(_pointtapi_zone_actual_temperature_sensor_descriptions(data))
    descriptions.extend(_pointtapi_zone_assigned_program_sensor_descriptions(data))
    descriptions.extend(_pointtapi_zone_optimum_start_state_sensor_descriptions(data))
    descriptions.extend(_pointtapi_electricity_average_sensor_descriptions(data))
    descriptions.extend(_pointtapi_thermostat_valve_sensor_descriptions(data))
    descriptions.extend(_pointtapi_room_thermostat_sensor_descriptions(data))

    if _is_heat_pump(data):
        descriptions = [d for d in descriptions if d.key not in HP_SKIP_SENSOR_KEYS]
        descriptions.extend(_pointtapi_heat_pump_sensor_descriptions())

    seen_keys: set[str] = set()
    deduped: list[BoschPoinTTAPISensorEntityDescription] = []
    for desc in descriptions:
        if desc.key not in seen_keys:
            seen_keys.add(desc.key)
            deduped.append(desc)

    return tuple(deduped)


class BoschPoinTTAPISensorEntity(
    _BoschPoinTTAPICoordinatorEntity, SensorEntity
):
    """Sensor entity for POINTTAPI: one path from coordinator.data; has_entity_name=True."""

    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: PoinTTAPIDataUpdateCoordinator,
        entry_id: str,
        uuid: str,
        description: SensorEntityDescription,
    ) -> None:
        super().__init__(coordinator)
        self.entity_description = description
        self._entry_id = entry_id
        self._uuid = uuid
        self._language = _coordinator_language(coordinator)
        path = description.key
        slug = path.strip("/").replace("/", "_")
        self._attr_unique_id = f"{entry_id}_pointtapi_sensor_{slug}"
        if (
            isinstance(description, BoschPoinTTAPISensorEntityDescription)
            and description.device_info_fn is not None
        ):
            self._attr_device_info = description.device_info_fn(
                uuid, coordinator.data or {}, self._language
            )
        else:
            self._attr_device_info = _resolve_device_info(
                uuid,
                path,
                language=self._language,
                data=coordinator.data or {},
            )
        self._path = path
        self._native_value: Any = None
        self._last_reset: Any = None
        # RSSI was previously disabled by default (task 8.3) — now enabled for monitoring

    @callback
    def _handle_coordinator_update(self) -> None:
        """Read value from coordinator.data for this path."""
        data = self.coordinator.data or {}
        desc = self.entity_description
        # Inject runtime state for value_fns that need cross-entity context
        # (currently: BoostSession for the boost_remaining_time sensor).
        session = getattr(self.coordinator, "boost_session", None)
        if session is not None:
            data = {**data, "__boost_session__": session}
        if isinstance(desc, BoschPoinTTAPISensorEntityDescription) and desc.value_fn is not None:
            self._native_value = desc.value_fn(data)
            if desc.last_reset_fn is not None:
                self._last_reset = desc.last_reset_fn()
        else:
            self._native_value = _val(data, self._path)
        if isinstance(desc, BoschPoinTTAPISensorEntityDescription) and desc.attributes_fn is not None:
            self._attr_extra_state_attributes = desc.attributes_fn(data) or {}
        self.async_write_ha_state()

    @property
    def available(self) -> bool:
        desc = self.entity_description
        if (
            isinstance(desc, BoschPoinTTAPISensorEntityDescription)
            and desc.available_fn is not None
        ):
            return super().available and desc.available_fn(self.coordinator.data or {})
        return super().available

    @property
    def native_value(self) -> Any:
        return self._native_value

    @property
    def last_reset(self) -> Any:
        return self._last_reset


# ── Number entities (boost settings) ─────────────────────────────────────────


POINTTAPI_NUMBER_DESCRIPTIONS: tuple[NumberEntityDescription, ...] = (
    NumberEntityDescription(
        key="/heatingCircuits/hc1/boostTemperature",
        translation_key="boost_temperature",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        native_min_value=5.0,
        native_max_value=30.0,
        native_step=0.5,
    ),
    NumberEntityDescription(
        key="/heatingCircuits/hc1/boostDuration",
        translation_key="boost_duration",
        native_unit_of_measurement=UnitOfTime.HOURS,
        native_min_value=0.5,
        native_max_value=24.0,
        native_step=0.5,
    ),
    # ── Heating circuit configuration (2b) ───────────────────────────────────
    NumberEntityDescription(
        key="/heatingCircuits/hc1/maxSupply",
        translation_key="max_supply_temperature",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        native_min_value=25.0,
        native_max_value=90.0,
        native_step=1.0,
        entity_category=EntityCategory.CONFIG,
    ),
    NumberEntityDescription(
        key="/heatingCircuits/hc1/minSupply",
        translation_key="min_supply_temperature",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        native_min_value=10.0,
        native_max_value=90.0,
        native_step=1.0,
        entity_category=EntityCategory.CONFIG,
    ),
    NumberEntityDescription(
        key="/heatingCircuits/hc1/heatCurveMin",
        translation_key="heat_curve_minimum",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        native_min_value=20.0,
        native_max_value=90.0,
        native_step=1.0,
        entity_category=EntityCategory.CONFIG,
    ),
    NumberEntityDescription(
        key="/heatingCircuits/hc1/heatCurveMax",
        translation_key="heat_curve_maximum",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        native_min_value=40.0,
        native_max_value=90.0,
        native_step=1.0,
        entity_category=EntityCategory.CONFIG,
    ),
    NumberEntityDescription(
        key="/heatingCircuits/hc1/nightThreshold",
        translation_key="night_setback_threshold",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        native_min_value=5.0,
        native_max_value=30.0,
        native_step=0.5,
        entity_category=EntityCategory.CONFIG,
    ),
    NumberEntityDescription(
        key="/heatingCircuits/hc1/suWiThreshold",
        translation_key="summer_winter_threshold",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        native_min_value=10.0,
        native_max_value=30.0,
        native_step=0.5,
        entity_category=EntityCategory.CONFIG,
    ),
    NumberEntityDescription(
        key="/heatingCircuits/hc1/roomInfluence",
        translation_key="room_influence",
        native_min_value=0.0,
        native_max_value=3.0,
        native_step=1.0,
        entity_category=EntityCategory.CONFIG,
    ),
    NumberEntityDescription(
        key="/system/sensors/temperatures/offset",
        translation_key="temperature_calibration_offset",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        native_min_value=-5.0,
        native_max_value=5.0,
        native_step=0.5,
        entity_category=EntityCategory.CONFIG,
    ),
    # ── v1.0.0 comfort controls (constraints from boost-probe-notes.md) ───────
    NumberEntityDescription(
        key="/dhwCircuits/dhw1/extraDhwDuration",
        translation_key="extra_hot_water_duration",
        native_unit_of_measurement=UnitOfTime.MINUTES,
        native_min_value=15.0,
        native_max_value=2880.0,
        native_step=15.0,
    ),
    NumberEntityDescription(
        key="/dhwCircuits/dhw1/thermalDisinfect/time",
        translation_key="thermal_disinfect_time",
        native_unit_of_measurement=UnitOfTime.MINUTES,
        native_min_value=0.0,
        native_max_value=1439.0,
        native_step=1.0,
        entity_category=EntityCategory.CONFIG,
    ),
)


def _float_value(value: Any) -> float | None:
    """Coerce float-like API values to float without accepting booleans."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            return float(text)
        except ValueError:
            return None
    return None


def _thermostat_valve_offset_description(
    data: dict[str, Any],
    path: str,
) -> NumberEntityDescription | None:
    """Return a dynamic thermostat-valve calibration-offset number for a path."""
    obj = data.get(path) if data else None
    if not isinstance(obj, dict):
        return None

    min_value = _float_value(obj.get("minValue"))
    max_value = _float_value(obj.get("maxValue"))
    step_value = _float_value(obj.get("stepSize"))

    return NumberEntityDescription(
        key=path,
        translation_key="thermostat_valve_temperature_offset",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        native_min_value=min_value if min_value is not None else -5.0,
        native_max_value=max_value if max_value is not None else 5.0,
        native_step=step_value if step_value is not None else 0.5,
        entity_category=EntityCategory.CONFIG,
    )


def _number_description_with_api_constraints(
    data: dict[str, Any],
    description: NumberEntityDescription,
) -> NumberEntityDescription:
    """Apply numeric resource limits from POINTTAPI, retaining known fallbacks."""
    resource = data.get(description.key)
    if not isinstance(resource, dict):
        return description

    min_value = _float_value(resource.get("minValue"))
    max_value = _float_value(resource.get("maxValue"))
    step_value = _float_value(resource.get("stepSize"))
    if min_value is not None and max_value is not None and min_value > max_value:
        min_value = max_value = None
    if step_value is not None and step_value <= 0:
        step_value = None

    return replace(
        description,
        native_min_value=(
            min_value if min_value is not None else description.native_min_value
        ),
        native_max_value=(
            max_value if max_value is not None else description.native_max_value
        ),
        native_step=(
            step_value if step_value is not None else description.native_step
        ),
    )


def _path_writable(data: dict[str, Any], path: str) -> bool:
    """Return whether a POINTTAPI resource path is available, used, and writable by the appliance."""
    resource = data.get(path)
    if not isinstance(resource, dict) or not _path_available(data, path):
        return False
    return (
        resource.get("used") not in {0, "0", False, "false"}
        and resource.get("writeable") not in {0, "0", False, "false"}
    )


def _number_path_operable(data: dict[str, Any], path: str) -> bool:
    """Return whether a POINTTAPI number is exposed and writable by the appliance."""
    return _path_writable(data, path)


def _pointtapi_dynamic_number_descriptions(
    data: dict[str, Any] | None = None,
) -> tuple[NumberEntityDescription, ...]:
    """Return dynamic POINTTAPI number descriptions such as valve calibration offsets."""
    data = data or {}
    descriptions: list[NumberEntityDescription] = []

    discovered: set[str] = set()
    for row in _thermostat_valve_rows(data):
        try:
            valve_id = int(row.get("id"))
        except (TypeError, ValueError):
            continue
        path = _thermostat_valve_device_path_from_data(data, valve_id, "etrv/offset")
        if path:
            discovered.add(path)

    for key in sorted((data or {}).keys()):
        if not key.startswith("/devices/device"):
            continue
        if (
            key.endswith("/etrv/offset")
            or key.endswith("/thermostat/offset")
            or key.endswith("/offset")
        ):
            discovered.add(key)

    for path in sorted(discovered):
        description = _thermostat_valve_offset_description(data, path)
        if description is not None:
            descriptions.append(description)

    return tuple(descriptions)


def _pointtapi_number_descriptions(
    data: dict[str, Any] | None = None,
) -> tuple[NumberEntityDescription, ...]:
    """Return all POINTTAPI number descriptions, including dynamic annual goals."""
    data = data or {}
    static_descriptions = tuple(
        _number_description_with_api_constraints(data, description)
        for description in POINTTAPI_NUMBER_DESCRIPTIONS
    )
    return static_descriptions + _pointtapi_dynamic_number_descriptions(data)


class BoschPoinTTAPINumberEntity(
    _BoschPoinTTAPICoordinatorEntity, NumberEntity
):
    """Number entity for POINTTAPI: read/write a single path value."""

    _attr_has_entity_name = True

    entity_description: NumberEntityDescription

    def __init__(
        self,
        coordinator: PoinTTAPIDataUpdateCoordinator,
        entry_id: str,
        uuid: str,
        description: NumberEntityDescription,
    ) -> None:
        super().__init__(coordinator)
        self.entity_description = description
        self._entry_id = entry_id
        self._uuid = uuid
        self._language = _coordinator_language(coordinator)
        self._path = description.key
        slug = description.key.strip("/").replace("/", "_")
        self._attr_unique_id = f"{entry_id}_pointtapi_number_{slug}"
        self._attr_device_info = _resolve_device_info(
            uuid,
            description.key,
            language=self._language,
            data=coordinator.data or {},
        )
        if description.translation_key == "thermostat_valve_temperature_offset":
            self._attr_device_info = _thermostat_valve_device_info_for_path(
                uuid,
                coordinator.data or {},
                description.key,
                self._language,
            )
        self._native_value: float | None = None

    @callback
    def _handle_coordinator_update(self) -> None:
        data = self.coordinator.data or {}
        raw = _val(data, self._path)
        try:
            self._native_value = float(raw) if raw is not None else None
        except (TypeError, ValueError):
            # Malformed API value for a numeric path -> unavailable, don't crash.
            self._native_value = None
        self.async_write_ha_state()

    @property
    def available(self) -> bool:
        """Unavailable when the appliance does not expose a writable number."""
        return super().available and _number_path_operable(
            self.coordinator.data or {}, self._path
        )

    @property
    def native_value(self) -> float | None:
        return self._native_value

    async def async_set_native_value(self, value: float) -> None:
        """Write value to POINTTAPI."""
        if not _number_path_operable(self.coordinator.data or {}, self._path):
            raise HomeAssistantError(f"POINTTAPI number {self._path} is unavailable")
        try:
            await self.coordinator.client.put(self._path, value)
            self._native_value = value
            self.async_write_ha_state()
            await self.coordinator.async_request_refresh()
        except ConfigEntryAuthFailed:
            raise
        except Exception as err:
            await self.coordinator.async_request_refresh()
            raise HomeAssistantError(
                f"POINTTAPI set {self._path} failed: {err}"
            ) from err


# ── Switch entity (per-zone boost toggle) ────────────────────────────────────


def _boost_zone_values(data: dict[str, Any], key: str) -> set[int]:
    """Return valid integer zone ids from the Boost resource."""
    resource = data.get("/heatingCircuits/hc1/boostZones") or {}
    value = resource.get("value") if isinstance(resource, dict) else None
    if not (isinstance(value, list) and value and isinstance(value[0], dict)):
        return set()
    return {
        zone_id
        for zone_id in value[0].get(key, [])
        if isinstance(zone_id, int) and zone_id > 0
    }


def _boost_shortcut_operable(data: dict[str, Any]) -> bool:
    """Return whether Bosch currently permits native Boost commands."""
    return _path_writable(data, "/heatingCircuits/hc1/boostShortcut")


def pointtapi_boost_zone_ids(data: dict[str, Any]) -> list[int]:
    """Return all configured zones that can be represented by a Boost switch."""
    zone_ids = {
        int(path.split("/")[2][2:])
        for path in data
        if path.startswith("/zones/zn")
        and path.endswith("/temperatureHeatingSetpoint")
        and path.split("/")[2][2:].isdigit()
    }
    if zone_ids:
        return sorted(zone_ids)

    boost_zones = _boost_zone_values(data, "zones")
    return sorted(boost_zones | _boost_zone_values(data, "allowedZones"))


ROUTE_SHORTCUT = "boostShortcut"
ROUTE_DIRECT = "boostMode"
ROUTE_FALLBACK = "fallback"


class BoschPoinTTAPIBoostSwitchEntity(
    _BoschPoinTTAPICoordinatorEntity, SwitchEntity
):
    """Switch entity for POINTTAPI: one-tap boost for one heating zone.

    Uses the native boostShortcut / boostMode endpoints via the coordinator's
    probe ladder, falling back to manual-mode setpoint override if native boost
    is rejected.
    """

    _attr_has_entity_name = True
    _attr_translation_key = "boost_zone"
    _attr_name = None

    def __init__(
        self,
        coordinator: PoinTTAPIDataUpdateCoordinator,
        entry_id: str,
        uuid: str,
        zone_id: int,
    ) -> None:
        super().__init__(coordinator)
        self._entry_id = entry_id
        self._uuid = uuid
        self._zone_id = zone_id
        self._language = _coordinator_language(coordinator)
        self._attr_unique_id = f"{entry_id}_pointtapi_boost_zone_{zone_id}"
        self._attr_device_info = _resolve_device_info(
            uuid,
            f"/zones/zn{zone_id}",
            language=self._language,
            data=coordinator.data or {},
        )
        self._is_on: bool = False
        self._boost_set_by_us: bool = False
        self._clear_boost_unsub: Callable[[], None] | None = None

    @property
    def available(self) -> bool:
        """A zone can be boosted only while it is in the API's allowed list."""
        data = self.coordinator.data or {}
        return (
            super().available
            and _boost_shortcut_operable(data)
            and self._zone_id in _boost_zone_values(data, "allowedZones")
        )

    @callback
    def _handle_coordinator_update(self) -> None:
        if not self._boost_set_by_us:
            data = self.coordinator.data or {}
            boost_mode = _val(data, "/heatingCircuits/hc1/boostMode")
            self._is_on = (
                boost_mode == "on"
                and self._zone_id in _boost_zone_values(data, "zones")
            )
        self.async_write_ha_state()

    @property
    def is_on(self) -> bool:
        return self._is_on

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Turn boost on for this zone."""
        if not self.available:
            raise HomeAssistantError("Boost is unavailable for this zone")
        self._boost_set_by_us = True
        self._is_on = True
        self.async_write_ha_state()
        if self._clear_boost_unsub is None:
            self._clear_boost_unsub = self.coordinator.async_add_listener(
                self._clear_boost_flag
            )
        try:
            await self.coordinator.async_set_zone_boost(self._zone_id, True)
        except Exception:
            self._boost_set_by_us = False
            if self._clear_boost_unsub is not None:
                self._clear_boost_unsub()
                self._clear_boost_unsub = None
            self.async_write_ha_state()
            raise

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Turn boost off for this zone."""
        self._boost_set_by_us = True
        self._is_on = False
        self.async_write_ha_state()
        if self._clear_boost_unsub is None:
            self._clear_boost_unsub = self.coordinator.async_add_listener(
                self._clear_boost_flag
            )
        try:
            await self.coordinator.async_set_zone_boost(self._zone_id, False)
        except Exception:
            self._boost_set_by_us = False
            if self._clear_boost_unsub is not None:
                self._clear_boost_unsub()
                self._clear_boost_unsub = None
            self.async_write_ha_state()
            raise

    @callback
    def _clear_boost_flag(self) -> None:
        """Clear the boost override flag after one coordinator cycle."""
        self._boost_set_by_us = False
        if self._clear_boost_unsub is not None:
            self._clear_boost_unsub()
            self._clear_boost_unsub = None


# ── Generic switch entity (firmware update, notification light, etc.) ─────────


@dataclass(frozen=True)
class BoschPoinTTAPISwitchEntityDescription(SwitchEntityDescription):
    """Switch description for POINTTAPI generic boolean ("true"/"false") paths."""

    on_value: str = "true"
    off_value: str = "false"
    device_id_suffix: str | None = None
    device_name_override: str | None = None
    device_info_fn: Callable[[str, dict[str, Any], str | None], DeviceInfo] | None = None


POINTTAPI_SWITCH_DESCRIPTIONS: tuple[BoschPoinTTAPISwitchEntityDescription, ...] = (
    BoschPoinTTAPISwitchEntityDescription(
        key="/heatingCircuits/hc1/boostMode",
        translation_key="boost_mode",
        on_value="on",
        off_value="off",
    ),
    BoschPoinTTAPISwitchEntityDescription(
        key="/gateway/update/enabled",
        translation_key="auto_firmware_update",
        entity_category=EntityCategory.CONFIG,
    ),
    BoschPoinTTAPISwitchEntityDescription(
        key="/gateway/notificationLight/enabled",
        translation_key="notification_light",
        entity_category=EntityCategory.CONFIG,
    ),
    BoschPoinTTAPISwitchEntityDescription(
        key="/dhwCircuits/dhw1/thermalDisinfect/state",
        translation_key="thermal_disinfect",
        on_value="on",
        off_value="off",
        device_id_suffix="dhw1",
        device_name_override="Water heater",
    ),
    # ── v1.0.0 comfort controls (writeable: 1 confirmed, boost-probe-notes.md) ──
    BoschPoinTTAPISwitchEntityDescription(
        key="/system/awayMode/enabled",
        translation_key="away_mode",
    ),
    BoschPoinTTAPISwitchEntityDescription(
        key="/dhwCircuits/dhw1/extraDhw",
        translation_key="extra_hot_water",
        on_value="on",
        off_value="off",
    ),
)


class BoschPoinTTAPIGenericSwitchEntity(
    _BoschPoinTTAPICoordinatorEntity, SwitchEntity
):
    """Generic switch entity for POINTTAPI boolean paths (true/false string values)."""

    _attr_has_entity_name = True
    entity_description: BoschPoinTTAPISwitchEntityDescription

    def __init__(
        self,
        coordinator: PoinTTAPIDataUpdateCoordinator,
        entry_id: str,
        uuid: str,
        description: BoschPoinTTAPISwitchEntityDescription,
    ) -> None:
        super().__init__(coordinator)
        self.entity_description = description
        self._entry_id = entry_id
        self._uuid = uuid
        self._language = _coordinator_language(coordinator)
        self._path = description.key
        slug = description.key.strip("/").replace("/", "_")
        self._attr_unique_id = f"{entry_id}_pointtapi_switch_{slug}"
        if description.device_info_fn is not None:
            self._attr_device_info = description.device_info_fn(
                uuid, coordinator.data or {}, self._language
            )
        else:
            # Path-based routing via _resolve_device_info covers /gateway,
            # /dhwCircuits, etc. device_id_suffix is retained on the
            # description for compatibility but no longer used.
            self._attr_device_info = _resolve_device_info(
                uuid,
                description.key,
                language=self._language,
                data=coordinator.data or {},
            )
        self._is_on: bool = False

    @callback
    def _handle_coordinator_update(self) -> None:
        data = self.coordinator.data or {}
        self._is_on = _resolve_on_off(_val(data, self._path))
        self.async_write_ha_state()

    @property
    def available(self) -> bool:
        """Unavailable when the path is absent, or the appliance reports it so."""
        return super().available and _path_available(
            self.coordinator.data or {}, self._path
        )

    @property
    def is_on(self) -> bool:
        return self._is_on

    async def async_turn_on(self, **kwargs: Any) -> None:
        try:
            await self.coordinator.client.put(self._path, self.entity_description.on_value)
            self._is_on = True
            self.async_write_ha_state()
            await self.coordinator.async_request_refresh()
        except ConfigEntryAuthFailed:
            raise
        except Exception as err:
            await self.coordinator.async_request_refresh()
            raise HomeAssistantError(
                f"POINTTAPI switch {self._path} turn_on failed: {err}"
            ) from err

    async def async_turn_off(self, **kwargs: Any) -> None:
        try:
            await self.coordinator.client.put(self._path, self.entity_description.off_value)
            self._is_on = False
            self.async_write_ha_state()
            await self.coordinator.async_request_refresh()
        except ConfigEntryAuthFailed:
            raise
        except Exception as err:
            await self.coordinator.async_request_refresh()
            raise HomeAssistantError(
                f"POINTTAPI switch {self._path} turn_off failed: {err}"
            ) from err


# ── Select entity ─────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class BoschPoinTTAPISelectEntityDescription(SelectEntityDescription):
    """Select description for POINTTAPI option paths."""

    options: tuple[str, ...] = ()
    options_fn: Callable[[dict[str, Any]], tuple[str, ...]] | None = None
    current_option_fn: Callable[[dict[str, Any]], str | None] | None = None
    option_to_value_fn: Callable[[str, dict[str, Any]], Any] | None = None


def _select_state_key(value: str) -> str:
    """Return the translation-safe Home Assistant representation of an option."""
    return value.strip().lower().replace(" ", "_")


def _normalize_select_option(raw_option: Any, supported_options: set[str]) -> str | None:
    """Map a Bosch API value to a supported select option key, or None if unknown."""
    if not isinstance(raw_option, str):
        return None
    normalized = _select_state_key(raw_option)
    return normalized if normalized in supported_options else None


POINTTAPI_SELECT_DESCRIPTIONS: tuple[BoschPoinTTAPISelectEntityDescription, ...] = (
    BoschPoinTTAPISelectEntityDescription(
        key="/gateway/pirSensitivity",
        translation_key="pir_sensitivity",
        options=("high", "medium", "low"),
        entity_category=EntityCategory.CONFIG,
    ),
    BoschPoinTTAPISelectEntityDescription(
        key="/heatingCircuits/hc1/suWiSwitchMode",
        translation_key="summer_winter_mode",
        options=("off", "automatic", "manual"),
        entity_category=EntityCategory.CONFIG,
    ),
    BoschPoinTTAPISelectEntityDescription(
        key="/heatingCircuits/hc1/nightSwitchMode",
        translation_key="night_switch_mode",
        options=("off", "automatic", "reduced"),
        entity_category=EntityCategory.CONFIG,
    ),
    # ── v1.0.0: DHW thermal disinfect weekday (API values, verified live) ────
    BoschPoinTTAPISelectEntityDescription(
        key="/dhwCircuits/dhw1/thermalDisinfect/weekDay",
        translation_key="thermal_disinfect_weekday",
        options=("Mo", "Tu", "We", "Th", "Fr", "Sa", "Su"),
        entity_category=EntityCategory.CONFIG,
    ),
)


def _pointtapi_select_descriptions(
    data: dict[str, Any] | None = None,
) -> tuple[BoschPoinTTAPISelectEntityDescription, ...]:
    """Return all POINTTAPI select descriptions, including dynamic per-zone ones."""
    data = data or {}
    return (
        _pointtapi_zone_mode_select_descriptions(data)
        + POINTTAPI_SELECT_DESCRIPTIONS
        + _pointtapi_zone_program_select_descriptions(data)
    )


class BoschPoinTTAPISelectEntity(
    _BoschPoinTTAPICoordinatorEntity, SelectEntity
):
    """Select entity for POINTTAPI option paths."""

    _attr_has_entity_name = True
    entity_description: BoschPoinTTAPISelectEntityDescription

    def __init__(
        self,
        coordinator: PoinTTAPIDataUpdateCoordinator,
        entry_id: str,
        uuid: str,
        description: BoschPoinTTAPISelectEntityDescription,
    ) -> None:
        super().__init__(coordinator)
        self.entity_description = description
        self._entry_id = entry_id
        self._uuid = uuid
        self._language = _coordinator_language(coordinator)
        self._path = description.key
        slug = description.key.strip("/").replace("/", "_")
        self._attr_unique_id = f"{entry_id}_pointtapi_select_{slug}"
        self._attr_device_info = _resolve_device_info(
            uuid,
            description.key,
            language=self._language,
            data=coordinator.data or {},
        )
        self._current_option: str | None = None
        self._supported_option_keys: set[str] = set()
        self._refresh_supported_options(coordinator.data or {})

    def _refresh_supported_options(self, data: dict[str, Any]) -> None:
        """Refresh options for static or dynamic select descriptions."""
        if self.entity_description.options_fn is not None:
            options = [opt for opt in self.entity_description.options_fn(data) if isinstance(opt, str)]
            self._attr_options = options
            self._supported_option_keys = set(options)
            return

        self._attr_options = [_select_state_key(option) for option in self.entity_description.options]
        self._supported_option_keys = {
            _select_state_key(option) for option in self.entity_description.options
        }

    @callback
    def _handle_coordinator_update(self) -> None:
        data = self.coordinator.data or {}
        self._refresh_supported_options(data)
        if self.entity_description.current_option_fn is not None:
            option = self.entity_description.current_option_fn(data)
            self._current_option = option if option in self._supported_option_keys else None
        else:
            raw_option = _val(data, self._path)
            self._current_option = _normalize_select_option(
                raw_option, self._supported_option_keys
            )
        self.async_write_ha_state()

    @property
    def available(self) -> bool:
        """Unavailable when the path is absent, the appliance reports it so, or the value is unsupported."""
        return (
            super().available
            and _path_available(self.coordinator.data or {}, self._path)
            and self._current_option is not None
        )

    @property
    def current_option(self) -> str | None:
        return self._current_option

    async def async_select_option(self, option: str) -> None:
        if option not in self._supported_option_keys:
            raise HomeAssistantError(f"Unsupported select option: {option}")
        try:
            data = self.coordinator.data or {}
            if self.entity_description.option_to_value_fn is not None:
                api_option = self.entity_description.option_to_value_fn(option, data)
            else:
                api_option = next(
                    (
                        raw_option
                        for raw_option in self.entity_description.options
                        if _select_state_key(raw_option) == option
                    ),
                    option,
                )
            await self.coordinator.client.put(self._path, api_option)
            if self.entity_description.current_option_fn is not None:
                self._current_option = option
            else:
                self._current_option = _select_state_key(option)
            self.async_write_ha_state()
            await self.coordinator.async_request_refresh()
            if self._path.startswith("/zones/") and self._path.endswith("/userMode"):
                await self.coordinator.async_refresh_boost_state()
        except ConfigEntryAuthFailed:
            raise
        except Exception as err:
            await self.coordinator.async_request_refresh()
            raise HomeAssistantError(
                f"POINTTAPI select {self._path} failed: {err}"
            ) from err


# ── Binary-sensor surface for POINTTAPI ─────────────────────────────────────


@dataclass(frozen=True)
class BoschPoinTTAPIBinarySensorEntityDescription(BinarySensorEntityDescription):
    """Binary-sensor description with optional value_fn override.

    When `value_fn` is None, the entity falls back to the default on/off-string
    resolver on `coordinator.data[key]["value"]`.
    """

    value_fn: Callable[[dict[str, Any]], bool | None] | None = None
    available_fn: Callable[[dict[str, Any]], bool] | None = None
    device_info_fn: Callable[[str, dict[str, Any], str | None], DeviceInfo] | None = None


def _thermostat_valve_warning_state(data: dict[str, Any], valve_id: int) -> bool | None:
    """Map /devices/list warning value to a binary problem state.

    0 means no warning, any other value means attention required.
    """
    warning = _thermostat_valve_field(data, valve_id, "warning")
    if warning is None:
        return None
    try:
        return int(warning) != 0
    except (TypeError, ValueError):
        # Non-numeric warnings still indicate attention required.
        return True


def _pointtapi_thermostat_valve_warning_binary_sensor_descriptions(
    data: dict[str, Any] | None = None,
) -> tuple["BoschPoinTTAPIBinarySensorEntityDescription", ...]:
    """Return one diagnostic warning binary sensor per thermostat valve."""
    data = data or {}
    descriptions: list[BoschPoinTTAPIBinarySensorEntityDescription] = []

    for row in _thermostat_valve_rows(data):
        try:
            valve_id = int(row.get("id"))
        except (TypeError, ValueError):
            continue

        descriptions.append(
            BoschPoinTTAPIBinarySensorEntityDescription(
                key=f"/devices/list/thermostat_valve/{valve_id}/warning",
                translation_key="thermostat_valve_warning",
                device_class=BinarySensorDeviceClass.PROBLEM,
                entity_category=EntityCategory.DIAGNOSTIC,
                value_fn=lambda d, vid=valve_id: _thermostat_valve_warning_state(d, vid),
                available_fn=lambda d, vid=valve_id: _thermostat_valve_row_by_id(d, vid) is not None,
                device_info_fn=lambda u, d, lang=None, vid=valve_id: _thermostat_valve_device_info(u, d, vid, lang),
            )
        )

    return tuple(descriptions)


def _resolve_on_off(raw: Any) -> bool | None:
    """Map an API value to True/False/None.

    Accepts the boolean spellings Bosch uses across the API surface:
    - bool values pass through
    - numeric 1/0 values map to true/false
    - "on"/"off" and "true"/"false"
    - "yes"/"no" and "1"/"0" used by appliance fault flags
    Comparison is case-insensitive after trim. Numeric status codes such as
    358 are still active flag values and should resolve to True because the
    field is reporting an error condition, even though they are not boolean
    values for the pair-based status lookup.
    """
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, (int, float)):
        return raw != 0
    if isinstance(raw, str):
        v = raw.strip().lower()
        if v in ("on", "true", "yes", "1"):
            return True
        if v in ("off", "false", "no", "0"):
            return False
    return None


def _burner_flame_state(data: dict[str, Any]) -> bool | None:
    """Resolve burner flame state from current burner modulation.

    POINTTAPI flameIndication can return multiple string dialects (off/ch/dhw),
    which is not stable enough for a strict on/off parser. actualModulation is
    a numeric signal and better reflects whether the burner is actively firing.
    """
    raw = _val(data, "/heatSources/actualModulation")
    try:
        return float(raw) > 0.0
    except (TypeError, ValueError):
        return None


# ── Boost session: in-memory tracking of HA-triggered boost (v0.33.0) ──────


@dataclass
class BoostSession:
    """In-memory record of an HA-triggered boost session.

    Set by BoschPoinTTAPIBoostSwitchEntity.async_turn_on on the coordinator,
    cleared on async_turn_off. Read by the boost_remaining_time sensor's
    value_fn to derive a synthetic countdown.
    """

    started_at: datetime
    duration_hours: float

    @property
    def remaining_minutes(self) -> float:
        end = self.started_at + timedelta(hours=self.duration_hours)
        return max(0.0, (end - dt_util.utcnow()).total_seconds() / 60.0)


def _boost_remaining_minutes(data: dict[str, Any]) -> float | None:
    """Synthetic boost-remaining-time resolver.

    When a fallback-mode boost session is active (BoschPoinTTAPISensorEntity
    injects it under "__boost_session__"), report the local countdown.
    Otherwise report Bosch's /heatingCircuits/hc1/boostRemainingTime — under
    native boost (v1.0.0 probe ladder) this is the device's real server-side
    countdown; with no boost active it's 0.0.
    """
    session = data.get("__boost_session__")
    if isinstance(session, BoostSession):
        return round(session.remaining_minutes, 1)
    raw = _val(data, "/heatingCircuits/hc1/boostRemainingTime")
    return raw if raw is not None else None


def _parse_update_timestamp(raw: Any) -> datetime | None:
    """Parse a Bosch update timestamp like '2026-05-11T01:02:00+02:00 Mo'.

    The API appends a 2-letter English weekday abbreviation after a space.
    Strip it before fromisoformat. Returns None on any parse failure.
    """
    if not isinstance(raw, str) or not raw.strip():
        return None
    iso = raw.strip().rsplit(" ", 1)[0]
    try:
        return datetime.fromisoformat(iso)
    except ValueError:
        return None


class BoschPoinTTAPIBinarySensorEntity(
    _BoschPoinTTAPICoordinatorEntity, BinarySensorEntity
):
    """Binary sensor entity for POINTTAPI; routes device via _resolve_device_info."""

    _attr_has_entity_name = True
    entity_description: BoschPoinTTAPIBinarySensorEntityDescription

    def __init__(
        self,
        coordinator: PoinTTAPIDataUpdateCoordinator,
        entry_id: str,
        uuid: str,
        description: BoschPoinTTAPIBinarySensorEntityDescription,
    ) -> None:
        super().__init__(coordinator)
        self.entity_description = description
        self._entry_id = entry_id
        self._uuid = uuid
        self._language = _coordinator_language(coordinator)
        self._path = description.key
        slug = description.key.strip("/").replace("/", "_")
        self._attr_unique_id = f"{entry_id}_pointtapi_binary_sensor_{slug}"
        if description.device_info_fn is not None:
            self._attr_device_info = description.device_info_fn(
                uuid, coordinator.data or {}, self._language
            )
        else:
            self._attr_device_info = _resolve_device_info(
                uuid,
                description.key,
                language=self._language,
                data=coordinator.data or {},
            )
        self._is_on: bool | None = None

    @callback
    def _handle_coordinator_update(self) -> None:
        data = self.coordinator.data or {}
        desc = self.entity_description
        if desc.value_fn is not None:
            self._is_on = desc.value_fn(data)
        else:
            self._is_on = _resolve_on_off(_val(data, self._path))
        self.async_write_ha_state()

    @property
    def is_on(self) -> bool | None:
        return self._is_on

    @property
    def available(self) -> bool:
        desc = self.entity_description
        if desc.available_fn is not None:
            return super().available and desc.available_fn(self.coordinator.data or {})
        return super().available


def _dhw_burner_state(data: dict[str, Any]) -> bool | None:
    """True while the burner is firing *for hot water*.

    /dhwCircuits/dhw1/state is an enabled/permitted flag, not a burner signal —
    confirmed on a Nefit Easy by toggling DHW off and back on and watching the
    flag follow the setting while the flame stayed off (#33). The burner fact
    has to be derived: something is firing, and what it is firing for is dhw.
    """
    firing = _burner_flame_state(data)
    if firing is None:
        return None
    return bool(firing) and _heat_demand_type_state(data) == "dhw"


def _dhw_burner_available(data: dict[str, Any]) -> bool:
    """Both inputs must exist; not every appliance exposes /heatSources."""
    return (
        _val(data, "/heatSources/actualModulation") is not None
        and _val(data, "/heatSources/flameIndication") is not None
    )


POINTTAPI_BINARY_SENSOR_DESCRIPTIONS: tuple[BoschPoinTTAPIBinarySensorEntityDescription, ...] = (
    BoschPoinTTAPIBinarySensorEntityDescription(
        key="/dhwCircuits/dhw1/state",
        translation_key="dhw_enabled",
        # Not device_class HEAT: this reports whether hot water is *permitted*,
        # not whether the burner is heating it, so "Heating/Not heating" was a
        # lie whenever DHW was enabled and idle. Plain on/off is honest.
        device_class=None,
    ),
    BoschPoinTTAPIBinarySensorEntityDescription(
        # Derived, not a POINTT path — the protocol has no burner-for-DHW
        # signal, so this is flame AND demand type. Two users built it by hand
        # before it existed here (#31, #33).
        key="/heatSources/dhwBurner",
        translation_key="dhw_burner",
        device_class=BinarySensorDeviceClass.HEAT,
        value_fn=_dhw_burner_state,
        available_fn=_dhw_burner_available,
    ),
    BoschPoinTTAPIBinarySensorEntityDescription(
        key="/heatSources/flameIndication",
        translation_key="burner_flame",
        device_class=BinarySensorDeviceClass.RUNNING,
        value_fn=_burner_flame_state,
    ),
    BoschPoinTTAPIBinarySensorEntityDescription(
        key="/heatSources/refillNeeded",
        translation_key="refill_needed",
        device_class=BinarySensorDeviceClass.PROBLEM,
    ),
)


# ── Update platform surface for POINTTAPI (v0.32.0) ─────────────────────────


@dataclass(frozen=True)
class BoschPoinTTAPIUpdateEntityDescription(UpdateEntityDescription):
    """Update-platform description with version-resolution callables.

    Both functions receive the coordinator.data dict and return a version
    string. installed_version_fn is required; latest_version_fn is required
    too — for read-only Update entities it typically returns either the
    same string (no update) or a distinct sentinel (e.g. installed + ' (update available)').
    """

    installed_version_fn: Callable[[dict[str, Any]], str | None] | None = None
    latest_version_fn: Callable[[dict[str, Any]], str | None] | None = None


def _gateway_installed_version(data: dict[str, Any]) -> str | None:
    return _val(data, "/gateway/versionFirmware")


def _gateway_latest_version(data: dict[str, Any]) -> str | None:
    """Derive latest_version from /gateway/update/state.

    Bosch doesn't expose the available version number (the dedicated fields
    return 403). Map the state string to either "no update" (=> installed)
    or "update available" by returning a distinct synthetic value.
    """
    installed = _val(data, "/gateway/versionFirmware")
    if installed is None:
        return None
    state = _val(data, "/gateway/update/state")
    if isinstance(state, str) and state.strip().lower() != "no update":
        return f"{installed} (update available)"
    return installed


class BoschPoinTTAPIUpdateEntity(
    _BoschPoinTTAPICoordinatorEntity, UpdateEntity
):
    """Read-only Update entity for POINTTAPI gateways.

    No INSTALL or SKIP features — Bosch doesn't expose a programmatic install
    path we can safely call. Surfacing in HA's Updates panel is the goal.
    """

    _attr_has_entity_name = True
    _attr_supported_features = UpdateEntityFeature(0)
    entity_description: BoschPoinTTAPIUpdateEntityDescription

    def __init__(
        self,
        coordinator: PoinTTAPIDataUpdateCoordinator,
        entry_id: str,
        uuid: str,
        description: BoschPoinTTAPIUpdateEntityDescription,
    ) -> None:
        super().__init__(coordinator)
        self.entity_description = description
        self._entry_id = entry_id
        self._uuid = uuid
        self._language = _coordinator_language(coordinator)
        slug = description.key.strip("/").replace("/", "_")
        self._attr_unique_id = f"{entry_id}_pointtapi_update_{slug}"
        self._attr_device_info = _resolve_device_info(
            uuid,
            description.key,
            language=self._language,
            data=coordinator.data or {},
        )

    @property
    def installed_version(self) -> str | None:
        fn = self.entity_description.installed_version_fn
        return fn(self.coordinator.data or {}) if fn else None

    @property
    def latest_version(self) -> str | None:
        fn = self.entity_description.latest_version_fn
        return fn(self.coordinator.data or {}) if fn else None


POINTTAPI_UPDATE_DESCRIPTIONS: tuple[BoschPoinTTAPIUpdateEntityDescription, ...] = (
    BoschPoinTTAPIUpdateEntityDescription(
        key="/gateway/versionFirmware",
        translation_key="firmware_update",
        entity_category=EntityCategory.DIAGNOSTIC,
        installed_version_fn=_gateway_installed_version,
        latest_version_fn=_gateway_latest_version,
    ),
)
