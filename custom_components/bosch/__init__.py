"""Platform to control a Bosch IP thermostats units."""
from __future__ import annotations

import asyncio
import base64
import builtins
import inspect
import logging
import os
import random
import time
from collections.abc import Awaitable
from datetime import timedelta
from functools import partial
from typing import Any

import homeassistant.helpers.config_validation as cv
import voluptuous as vol
from bosch_thermostat_client.const import (
    DHW,
    HC,
    HTTP,
    NUMBER,
    RECORDING,
    SC,
    SELECT,
    SENSOR,
    XMPP,
    ZN,
)
from bosch_thermostat_client.const.easycontrol import DV
from bosch_thermostat_client.exceptions import (
    DeviceException,
    EncryptionException,
    FirmwareException,
    UnknownDevice,
)
from bosch_thermostat_client.version import __version__ as LIBVERSION

# Patch bosch_thermostat_client: remove debug print() in get_sensor_class that
# causes RecursionError in Home Assistant (stdout wrapped by colorama).
def _patch_bosch_sensor_print():
    import bosch_thermostat_client.sensors.sensors as _sensors_mod
    _orig = _sensors_mod.get_sensor_class

    def _get_sensor_class_no_print(device_type, sensor_type):
        _old_print = builtins.print
        builtins.print = lambda *a, **k: None
        try:
            return _orig(device_type, sensor_type)
        finally:
            builtins.print = _old_print

    _sensors_mod.get_sensor_class = _get_sensor_class_no_print


_patch_bosch_sensor_print()

from homeassistant.components.persistent_notification import (
    async_create as async_create_persistent_notification,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    ATTR_ENTITY_ID,
    CONF_ADDRESS,
    CONF_PASSWORD,
    EVENT_HOMEASSISTANT_STOP,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import (
    ConfigEntryAuthFailed,
    ConfigEntryNotReady,
    HomeAssistantError,
)
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.dispatcher import (
    async_dispatcher_connect,
    async_dispatcher_send,
)
from homeassistant.helpers.event import (
    async_call_later,
    async_track_point_in_utc_time,
    async_track_time_interval,
)
from homeassistant.helpers.json import save_json
from homeassistant.helpers.network import get_url
from homeassistant.util import dt as dt_util
from homeassistant.util.json import load_json


from .pointtapi_client import PoinTTAPIClient
from .diagnostics import _redact_path_response
from .pointtapi_coordinator import PoinTTAPIDataUpdateCoordinator, full_resource_scan
from .pointtapi_oauth import ensure_valid_token
from .pointtapi_entities import _device_by_identifier, _gateway_product_info

from .const import (
    ACCESS_KEY,
    ACCESS_TOKEN,
    BINARY_SENSOR,
    SWITCH,
    CLIMATE,
    CONF_DEVICE_TYPE,
    CONF_PROTOCOL,
    DOMAIN,
    FIRMWARE_SCAN_INTERVAL,
    NOTIFICATION_ID,
    POINTTAPI,
    SCAN_INTERVAL,
    SIGNAL_BINARY_SENSOR_UPDATE_BOSCH,
    SIGNAL_BOSCH,
    SIGNAL_CLIMATE_UPDATE_BOSCH,
    SIGNAL_DHW_UPDATE_BOSCH,
    SIGNAL_NUMBER,
    SIGNAL_SELECT,
    SIGNAL_SENSOR_UPDATE_BOSCH,
    SIGNAL_SOLAR_UPDATE_BOSCH,
    SIGNAL_SWITCH,
    SOLAR,
    UUID,
    WATER_HEATER,
)
from .models import BoschConfigEntry, BoschRuntimeData
from .services import (
    async_register_debug_service,
    async_register_services,
    async_remove_services,
)

SIGNALS = {
    CLIMATE: SIGNAL_CLIMATE_UPDATE_BOSCH,
    WATER_HEATER: SIGNAL_DHW_UPDATE_BOSCH,
    SENSOR: SIGNAL_SENSOR_UPDATE_BOSCH,
    BINARY_SENSOR: SIGNAL_BINARY_SENSOR_UPDATE_BOSCH,
    SOLAR: SIGNAL_SOLAR_UPDATE_BOSCH,
    SWITCH: SIGNAL_SWITCH,
    SELECT: SIGNAL_SELECT,
    NUMBER: SIGNAL_NUMBER,
}

SUPPORTED_PLATFORMS = {
    HC: [CLIMATE],
    DHW: [WATER_HEATER],
    SWITCH: [SWITCH],
    SELECT: [SELECT],
    NUMBER: [NUMBER],
    SC: [SENSOR],
    SENSOR: [SENSOR, BINARY_SENSOR],
    ZN: [CLIMATE],
    DV: [SENSOR],
    RECORDING: [SENSOR],
}


CUSTOM_DB = "custom_bosch_db.json"
SERVICE_DEBUG_SCHEMA = vol.Schema({vol.Required(ATTR_ENTITY_ID): cv.entity_ids})
SERVICE_INTEGRATION_SCHEMA = vol.Schema({vol.Required(UUID): int})

TASK = "task"

DATA_CONFIGS = "bosch_configs"

_LOGGER = logging.getLogger(__name__)

AWAY_EVENT_PATH = "/events/ev1"
AWAY_EVENT_READBACK_ATTEMPTS = 3
AWAY_EVENT_READBACK_DELAY = 5  # probe 4: cloud read-back landed within 5 s

# Configure library logger to match component logger level
# This ensures debug logging works for both component and library
_LIBRARY_LOGGER = logging.getLogger("bosch_thermostat_client")

HOUR = timedelta(hours=1)


def _pointtapi_child_device_ids(
    data: dict[str, Any], device_type: str = "thermostat_valve"
) -> set[int]:
    """Return IDs of child devices of one type currently reported by POINTTAPI."""
    device_ids: set[int] = set()
    listing = data.get("/devices/list") if data else None
    values = listing.get("value") if isinstance(listing, dict) else None
    if isinstance(values, list):
        for row in values:
            if not isinstance(row, dict) or row.get("type") != device_type:
                continue
            try:
                device_ids.add(int(row["id"]))
            except (KeyError, TypeError, ValueError):
                continue

    for path, resource in (data or {}).items():
        if not path.startswith("/devices/device") or not path.endswith("/type"):
            continue
        value = resource.get("value") if isinstance(resource, dict) else None
        if value != device_type:
            continue
        try:
            device_ids.add(int(path.removeprefix("/devices/device").removesuffix("/type")))
        except ValueError:
            continue
    return device_ids


async def async_remove_config_entry_device(
    hass: HomeAssistant, entry: BoschConfigEntry, device_entry: dr.DeviceEntry
) -> bool:
    """Allow deleting devices the POINTTAPI gateway no longer reports."""
    if entry.data.get(CONF_PROTOCOL) != POINTTAPI:
        return False

    coordinator = getattr(getattr(entry, "runtime_data", None), "coordinator", None)
    data = getattr(coordinator, "data", None) or {}
    for kind, device_type in (("trv", "thermostat_valve"), ("rth", "room_thermostat")):
        prefix = f"{entry.data.get(UUID)}_{kind}_"
        device_ids = {
            int(identifier.removeprefix(prefix))
            for domain, identifier in device_entry.identifiers
            if domain == DOMAIN
            and identifier.startswith(prefix)
            and identifier.removeprefix(prefix).isdigit()
        }
        if device_ids:
            return not device_ids.intersection(
                _pointtapi_child_device_ids(data, device_type)
            )
    return False


async def async_setup_entry(hass: HomeAssistant, entry: BoschConfigEntry):
    """Create entry for Bosch thermostat device."""
    uuid = entry.data[UUID]
    host = entry.data[CONF_ADDRESS]
    protocol = entry.data[CONF_PROTOCOL]
    device_type = entry.data[CONF_DEVICE_TYPE]

    _LOGGER.info(
        "Setting up Bosch component version %s for device %s (%s) at %s via %s",
        LIBVERSION,
        device_type,
        uuid,
        host,
        protocol,
    )

    # Sync library logger level with component logger level
    # This enables debug logging for the library when component debug is enabled
    log_level = _LOGGER.getEffectiveLevel()
    _LIBRARY_LOGGER.setLevel(log_level)
    _LOGGER.debug("Library logger level set to %s", logging.getLevelName(log_level))

    entry.async_on_unload(entry.add_update_listener(async_update_options))
    gateway_entry = BoschGatewayEntry(
        hass=hass,
        uuid=uuid,
        host=host,
        protocol=protocol,
        device_type=device_type,
        access_key=entry.data[ACCESS_KEY],
        access_token=entry.data[ACCESS_TOKEN],
        entry=entry,
        password=entry.data.get(CONF_PASSWORD),
    )
    runtime_data = BoschRuntimeData(gateway_entry=gateway_entry)
    runtime_data.options_snapshot = dict(entry.options or {})
    entry.runtime_data = runtime_data
    _init_status: bool = await gateway_entry.async_init()
    if not _init_status:
        _LOGGER.error("Failed to initialize Bosch gateway for UUID %s", uuid)
        return _init_status
    async_register_services(hass, entry)
    _LOGGER.debug("Bosch component setup completed successfully for UUID %s", uuid)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: BoschConfigEntry):
    """Unload a config entry."""
    _LOGGER.debug("Removing entry.")
    data = entry.runtime_data

    def cancel_interval(attr):
        value = getattr(data, attr, None)
        if value:
            value()
            setattr(data, attr, None)

    cancel_interval("interval")
    cancel_interval("fw_interval")
    cancel_interval("recording_interval")
    unload_ok = await data.gateway_entry.async_reset()
    async_remove_services(hass, entry)
    return unload_ok


async def async_update_options(hass: HomeAssistant, entry: ConfigEntry):
    """Reload entry only if options actually changed.

    HA's update_listener fires for both data and options changes. The
    POINTTAPI OAuth path writes refreshed tokens to entry.data every ~55 min
    via async_update_entry, which fires this listener. Reloading on every
    token refresh blew away entity state and re-initialized the integration
    each cycle — comparing options against the setup snapshot suppresses
    that loop while still honoring real options changes from the user.
    """
    runtime = getattr(entry, "runtime_data", None)
    cur = dict(entry.options or {})
    if runtime is not None and cur == runtime.options_snapshot:
        return
    if runtime is not None:
        runtime.options_snapshot = cur
    _LOGGER.debug("Reloading entry %s due to options change", entry.entry_id)
    await hass.config_entries.async_reload(entry.entry_id)


def _via_device_kwargs(
    device_registry: dr.DeviceRegistry, parent_device: Any, uuid: str
) -> dict[str, Any]:
    """Link a child device to the gateway on either side of HA 2026.8.

    2026.8 added ``via_device_id`` and deprecated ``via_device``; older
    releases reject ``via_device_id`` with a TypeError.
    """
    if parent_device is None:
        return {}
    if "via_device_id" in inspect.signature(
        device_registry.async_get_or_create
    ).parameters:
        return {"via_device_id": parent_device.id}
    return {"via_device": (DOMAIN, uuid)}


async def async_migrate_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Migrate POINTTAPI entry versions.

    Every step only touches POINTTAPI entries; XMPP/HTTP entries (including
    ones arriving from upstream at version 1) pass through as version bumps.

        - v1 -> v2: entity_id renames (device-partition scheme)
        - v2 -> v3: unique_id rename for boost switch (per-zone unique_id)
        - v3 -> v4: remove stale per-zone Boost registry entries so HA recreates
            them with the corrected entity name
        - v4 -> v5: clear custom Boost switch names so HA uses translations
        - v5 -> v6: move the regular thermostat child-lock switch to zone 1
        - v6 -> v7: clear all legacy and current Boost switch registry names
        - v7 -> v8: refresh Boost entity naming metadata
        - v8 -> v9: remove obsolete POINTTAPI Boost switch entities
        - v9 -> v10: move away-mode switch to heating installation settings
        - v10 -> v11: move thermostat-specific gateway switches to zone 1
    """
    if entry.version >= 11:
        return True

    if entry.version < 2:
        if entry.data.get(CONF_PROTOCOL) == POINTTAPI:
            from homeassistant.helpers import entity_registry as er
            registry = er.async_get(hass)
            renames = {
                # solar_solar_* doubled prefix cleanup
                "sensor.solar_solar_collector_temperature": "sensor.solar_collector_temperature",
                "sensor.solar_solar_storage_temperature": "sensor.solar_storage_temperature",
                "sensor.solar_solar_pump_modulation": "sensor.solar_pump_modulation",
                "sensor.solar_total_solar_gain": "sensor.solar_total_gain",
                # water_heater rename
                "water_heater.water_heater": "water_heater.hot_water_tank",
            }
            renamed = 0
            for old_id, new_id in renames.items():
                try:
                    if registry.async_get(old_id) and not registry.async_get(new_id):
                        registry.async_update_entity(old_id, new_entity_id=new_id)
                        renamed += 1
                except Exception as err:  # noqa: BLE001 - best-effort registry migration; one bad entity must not abort setup
                    _LOGGER.warning(
                        "Migration could not rename %s -> %s: %s", old_id, new_id, err
                    )
            _LOGGER.info(
                "Migrated POINTTAPI entry from version 1 to 2 (%d entity_ids renamed)",
                renamed,
            )
        hass.config_entries.async_update_entry(entry, version=2)

    if entry.version < 3:
        if entry.data.get(CONF_PROTOCOL) == POINTTAPI:
            from homeassistant.helpers import entity_registry as er
            registry = er.async_get(hass)
            old_unique_id = f"{entry.entry_id}_pointtapi_boost"
            new_unique_id = f"{entry.entry_id}_pointtapi_boost_zone_1"
            try:
                entity_id = registry.async_get_entity_id("switch", DOMAIN, old_unique_id)
                if entity_id:
                    registry.async_update_entity(entity_id, new_unique_id=new_unique_id)
                    _LOGGER.info(
                        "Migrated POINTTAPI boost switch unique_id %s -> %s for entity %s",
                        old_unique_id, new_unique_id, entity_id,
                    )
            except Exception as err:  # noqa: BLE001 - best-effort registry migration; one bad entity must not abort setup
                _LOGGER.warning(
                    "Migration could not update unique_id %s: %s", old_unique_id, err
                )
        hass.config_entries.async_update_entry(entry, version=3)

    if entry.version < 4:
        if entry.data.get(CONF_PROTOCOL) == POINTTAPI:
            from homeassistant.helpers import entity_registry as er

            registry = er.async_get(hass)
            prefix = f"{entry.entry_id}_pointtapi_boost_zone_"
            removed = 0
            for entity in list(registry.entities.values()):
                if (
                    entity.config_entry_id == entry.entry_id
                    and entity.domain == "switch"
                    and entity.unique_id.startswith(prefix)
                ):
                    try:
                        registry.async_remove(entity.entity_id)
                        removed += 1
                    except Exception as err:  # noqa: BLE001 - best-effort registry migration; one bad entity must not abort setup
                        _LOGGER.warning(
                            "Migration could not remove stale Boost entity %s: %s",
                            entity.entity_id,
                            err,
                        )
            _LOGGER.info(
                "Migrated POINTTAPI entry from version 3 to 4 (%d stale Boost entities removed)",
                removed,
            )
        hass.config_entries.async_update_entry(entry, version=4)

    if entry.version < 5:
        if entry.data.get(CONF_PROTOCOL) == POINTTAPI:
            from homeassistant.helpers import entity_registry as er

            registry = er.async_get(hass)
            prefix = f"{entry.entry_id}_pointtapi_boost_zone_"
            cleared = 0
            for entity in list(registry.entities.values()):
                if (
                    entity.config_entry_id == entry.entry_id
                    and entity.domain == "switch"
                    and entity.unique_id.startswith(prefix)
                    and (
                        getattr(entity, "name", None) is not None
                        or getattr(entity, "original_name", None) is not None
                    )
                ):
                    try:
                        registry.async_update_entity(
                            entity.entity_id,
                            name=None,
                            original_name=None,
                        )
                        cleared += 1
                    except Exception as err:  # noqa: BLE001 - best-effort registry migration; one bad entity must not abort setup
                        _LOGGER.warning(
                            "Migration could not clear Boost entity name %s: %s",
                            entity.entity_id,
                            err,
                        )
            _LOGGER.info(
                "Migrated POINTTAPI entry from version 4 to 5 (%d Boost names cleared)",
                cleared,
            )
        hass.config_entries.async_update_entry(entry, version=5)

    if entry.version < 6:
        if entry.data.get(CONF_PROTOCOL) == POINTTAPI:
            from homeassistant.helpers import entity_registry as er

            registry = er.async_get(hass)
            device_registry = dr.async_get(hass)
            uuid = entry.data.get(UUID)
            parent_device = _device_by_identifier(
                device_registry, (DOMAIN, uuid), entry.entry_id
            )
            zone_device_kwargs = {
                "config_entry_id": entry.entry_id,
                "identifiers": {(DOMAIN, f"{uuid}_zn1")},
                "name": "Heating Zone",
                "manufacturer": "Bosch",
            }
            zone_device_kwargs.update(
                _via_device_kwargs(device_registry, parent_device, uuid)
            )
            zone_device = device_registry.async_get_or_create(
                **zone_device_kwargs,
            )
            child_lock_suffix = (
                "_pointtapi_switch_devices_device1_thermostat_childLock_enabled"
            )
            moved = 0
            for entity in list(registry.entities.values()):
                if (
                    entity.config_entry_id == entry.entry_id
                    and entity.domain == "switch"
                    and entity.unique_id.endswith(child_lock_suffix)
                    and entity.device_id != zone_device.id
                ):
                    try:
                        registry.async_update_entity(
                            entity.entity_id,
                            device_id=zone_device.id,
                        )
                        moved += 1
                    except Exception as err:  # noqa: BLE001 - best-effort registry migration; one bad entity must not abort setup
                        _LOGGER.warning(
                            "Migration could not move child-lock entity %s: %s",
                            entity.entity_id,
                            err,
                        )
            _LOGGER.info(
                "Migrated POINTTAPI entry from version 5 to 6 (%d child-lock entities moved)",
                moved,
            )
        hass.config_entries.async_update_entry(entry, version=6)

    if entry.version < 7:
        if entry.data.get(CONF_PROTOCOL) == POINTTAPI:
            from homeassistant.helpers import entity_registry as er

            registry = er.async_get(hass)
            prefix = f"{entry.entry_id}_pointtapi_boost"
            cleared = 0
            for entity in list(registry.entities.values()):
                if (
                    entity.config_entry_id == entry.entry_id
                    and entity.domain == "switch"
                    and entity.unique_id.startswith(prefix)
                    and (
                        getattr(entity, "name", None) is not None
                        or getattr(entity, "original_name", None) is not None
                    )
                ):
                    try:
                        registry.async_update_entity(
                            entity.entity_id,
                            name=None,
                            original_name=None,
                        )
                        cleared += 1
                    except Exception as err:  # noqa: BLE001 - best-effort registry migration; one bad entity must not abort setup
                        _LOGGER.warning(
                            "Migration could not clear legacy Boost name %s: %s",
                            entity.entity_id,
                            err,
                        )
            _LOGGER.info(
                "Migrated POINTTAPI entry from version 6 to 7 (%d Boost names cleared)",
                cleared,
            )
        hass.config_entries.async_update_entry(entry, version=7)

    if entry.version < 8:
        if entry.data.get(CONF_PROTOCOL) == POINTTAPI:
            from homeassistant.helpers import entity_registry as er

            registry = er.async_get(hass)
            prefix = f"{entry.entry_id}_pointtapi_boost"
            cleared = 0
            for entity in list(registry.entities.values()):
                if (
                    entity.config_entry_id == entry.entry_id
                    and entity.domain == "switch"
                    and entity.unique_id.startswith(prefix)
                ):
                    try:
                        registry.async_update_entity(
                            entity.entity_id,
                            name=None,
                            original_name=None,
                        )
                        cleared += 1
                    except Exception as err:  # noqa: BLE001 - best-effort registry migration; one bad entity must not abort setup
                        _LOGGER.warning(
                            "Migration could not refresh Boost name %s: %s",
                            entity.entity_id,
                            err,
                        )
            _LOGGER.info(
                "Migrated POINTTAPI entry from version 7 to 8 (%d Boost names refreshed)",
                cleared,
            )
        hass.config_entries.async_update_entry(entry, version=8)

    if entry.version < 9:
        if entry.data.get(CONF_PROTOCOL) == POINTTAPI:
            from homeassistant.helpers import entity_registry as er

            registry = er.async_get(hass)
            prefix = f"{entry.entry_id}_pointtapi_boost"
            removed = 0
            for entity in list(registry.entities.values()):
                if (
                    entity.config_entry_id == entry.entry_id
                    and entity.domain == "switch"
                    and entity.unique_id.startswith(prefix)
                ):
                    try:
                        registry.async_remove(entity.entity_id)
                        removed += 1
                    except Exception as err:  # noqa: BLE001 - best-effort registry migration; one bad entity must not abort setup
                        _LOGGER.warning(
                            "Migration could not remove obsolete Boost switch %s: %s",
                            entity.entity_id,
                            err,
                        )
            _LOGGER.info(
                "Migrated POINTTAPI entry from version 8 to 9 (%d obsolete Boost switches removed)",
                removed,
            )
        hass.config_entries.async_update_entry(entry, version=9)

    if entry.version < 10:
        if entry.data.get(CONF_PROTOCOL) == POINTTAPI:
            from homeassistant.helpers import entity_registry as er

            registry = er.async_get(hass)
            away_unique_id = (
                f"{entry.entry_id}_pointtapi_switch_system_awayMode_enabled"
            )
            away_entity_id = registry.async_get_entity_id(
                "switch", DOMAIN, away_unique_id
            )
            if away_entity_id:
                device_registry = dr.async_get(hass)
                uuid = entry.data.get(UUID)
                parent_device = _device_by_identifier(
                    device_registry, (DOMAIN, uuid), entry.entry_id
                )
                device_kwargs = {
                    "config_entry_id": entry.entry_id,
                    "identifiers": {(DOMAIN, f"{uuid}_heating_installation_hc1")},
                    "name": "Heating Installation Settings",
                    "manufacturer": "Bosch",
                    "model": "EasyControl",
                }
                device_kwargs.update(
                    _via_device_kwargs(device_registry, parent_device, uuid)
                )
                installation_device = device_registry.async_get_or_create(
                    **device_kwargs,
                )
                try:
                    registry.async_update_entity(
                        away_entity_id,
                        device_id=installation_device.id,
                    )
                except Exception as err:  # noqa: BLE001 - best-effort registry migration; one bad entity must not abort setup
                    _LOGGER.warning(
                        "Migration could not move away-mode entity %s: %s",
                        away_entity_id,
                        err,
                    )
        hass.config_entries.async_update_entry(entry, version=10)

    if entry.version < 11:
        if entry.data.get(CONF_PROTOCOL) == POINTTAPI:
            from homeassistant.helpers import entity_registry as er

            registry = er.async_get(hass)
            device_registry = dr.async_get(hass)
            uuid = entry.data.get(UUID)
            parent_device = _device_by_identifier(
                device_registry, (DOMAIN, uuid), entry.entry_id
            )
            device_kwargs = {
                "config_entry_id": entry.entry_id,
                "identifiers": {(DOMAIN, f"{uuid}_zn1")},
                "name": "Heating Zone",
                "manufacturer": "Bosch",
                "model": "EasyControl",
            }
            device_kwargs.update(
                _via_device_kwargs(device_registry, parent_device, uuid)
            )
            zone_device = device_registry.async_get_or_create(**device_kwargs)
            suffixes = (
                "_pointtapi_switch_gateway_pirSensitivity",
                "_pointtapi_switch_gateway_notificationLight_enabled",
            )
            for entity in list(registry.entities.values()):
                if (
                    entity.config_entry_id == entry.entry_id
                    and entity.domain == "switch"
                    and entity.unique_id.endswith(suffixes)
                ):
                    try:
                        registry.async_update_entity(
                            entity.entity_id,
                            device_id=zone_device.id,
                        )
                    except Exception as err:  # noqa: BLE001 - best-effort registry migration; one bad entity must not abort setup
                        _LOGGER.warning(
                            "Migration could not move thermostat switch %s: %s",
                            entity.entity_id,
                            err,
                        )
        hass.config_entries.async_update_entry(entry, version=11)

    return True


def create_notification_firmware(hass: HomeAssistant, msg):
    """Create notification about firmware to the user."""
    async_create_persistent_notification(
        hass,
        title="Bosch info",
        message=(
            "There are problems with config of your thermostat.\n"
            f"{msg}.\n"
            "You can create issue on Github, but first\n"
            "Go to [Developer Tools/Service](/developer-tools/service) and create bosch.debug_scan.\n"
            "[BoschGithub](https://github.com/bosch-thermostat/home-assistant-bosch-custom-component)"
        ),
        notification_id=NOTIFICATION_ID,
    )


class BoschGatewayEntry:
    """Bosch gateway entry config class."""

    def __init__(
        self, hass, uuid, host, protocol, device_type, access_key, access_token, entry, password=None
    ) -> None:
        """Init Bosch gateway entry config class."""
        self.hass = hass
        self.uuid = uuid
        self._host = host
        self._access_key = access_key
        self._access_token = access_token
        self._password = password
        self._device_type = device_type
        self._protocol = protocol
        self.config_entry = entry
        self._debug_service_registered = False
        self.gateway = None
        self.prefs = None
        self._initial_update = False
        self._signal_registered = False
        self.supported_platforms = []
        self._update_lock = None

    @property
    def device_id(self) -> str:
        return self.config_entry.entry_id

    @property
    def _data(self) -> BoschRuntimeData:
        return self.config_entry.runtime_data

    async def async_init(self) -> bool:
        """Init async items in entry."""
        _LOGGER.debug(
            "Initializing Bosch integration: device_type=%s, protocol=%s, host=%s",
            self._device_type,
            self._protocol,
            self._host,
        )
        self._update_lock = asyncio.Lock()

        if self._protocol == POINTTAPI:
            setup_started = time.monotonic()
            startup_phases: list[tuple[str, float]] = []
            session = async_get_clientsession(self.hass)
            try:
                token_callback = lambda: ensure_valid_token(
                    self.hass, self.config_entry, session
                )
                self.gateway = PoinTTAPIClient(
                    self._host, session, token_callback
                )
                await self.gateway.get("/gateway/DateTime")
                startup_phases.append(
                    ("connection_check", time.monotonic() - setup_started)
                )
            except ConfigEntryAuthFailed:
                raise
            except Exception as err:
                _LOGGER.warning(
                    "POINTTAPI connection check failed: %s",
                    err,
                    exc_info=_LOGGER.isEnabledFor(logging.DEBUG),
                )
                raise ConfigEntryNotReady(
                    f"Could not reach POINTTAPI: {err}"
                ) from err
            self.supported_platforms = [CLIMATE, WATER_HEATER, "sensor", BINARY_SENSOR, NUMBER, SWITCH, "select", "update"]
            self._data.gateway = self.gateway
            coordinator = PoinTTAPIDataUpdateCoordinator(
                self.hass, self.config_entry, self.gateway
            )
            self._data.coordinator = coordinator
            refresh_started = time.monotonic()
            await coordinator.async_config_entry_first_refresh()
            startup_elapsed = time.monotonic() - refresh_started
            timing_summary = "; ".join(
                f"{path}={duration:.3f}s"
                for path, duration in getattr(coordinator, "discovery_timings", [])
            ) or "no discovery path timings recorded"
            _LOGGER.debug(
                "POINTTAPI startup first refresh took %.3fs; historyHourly took %.3fs across %d calls; discovery paths: %s",
                startup_elapsed,
                next(
                    (
                        duration
                        for path, duration in getattr(
                            coordinator, "discovery_timings", []
                        )
                        if path == "/energy/historyHourly"
                    ),
                    0.0,
                ),
                getattr(coordinator, "history_hourly_calls", 0),
                timing_summary,
            )
            startup_phases.append(("first_refresh", startup_elapsed))
            manufacturer, model = _gateway_product_info(
                getattr(coordinator, "data", None)
            )
            registry_started = time.monotonic()
            device_registry = dr.async_get(self.hass)
            device_registry.async_get_or_create(
                config_entry_id=self.config_entry.entry_id,
                identifiers={(DOMAIN, self.uuid)},
                manufacturer=manufacturer,
                model=model,
                name=f"EasyControl (POINTTAPI) {self._host}",
                sw_version="",
            )
            startup_phases.append(
                ("device_registry", time.monotonic() - registry_started)
            )
            platforms_started = time.monotonic()
            await self.hass.config_entries.async_forward_entry_setups(
                self.config_entry,
                [p for p in self.supported_platforms if p],
            )
            startup_phases.append(
                ("platform_setups", time.monotonic() - platforms_started)
            )
            async_register_debug_service(hass=self.hass, entry=self)
            phase_summary = "; ".join(
                f"{name}={elapsed:.3f}s" for name, elapsed in startup_phases
            )
            _LOGGER.debug(
                "POINTTAPI startup complete in %.3fs; phases: %s; device_id=%s",
                time.monotonic() - setup_started,
                phase_summary,
                self._host,
            )
            return True

        import bosch_thermostat_client as bosch
        BoschGateway = bosch.gateway_chooser(device_type=self._device_type)
        
        # Get session: event loop for XMPP, aiohttp session for HTTP
        session = None
        if self._protocol == HTTP:
            session = async_get_clientsession(self.hass, verify_ssl=False)
            _LOGGER.debug("Created HTTP session for gateway connection")
        elif self._protocol == XMPP:
            session = self.hass.loop
        
        # Wrap gateway instantiation in executor to avoid blocking SSL operations
        # SSL operations (set_default_verify_paths, load_default_certs, load_verify_locations)
        # happen during gateway creation and must run in executor thread
        def _create_gateway():
            _LOGGER.debug("Creating gateway instance in executor thread")
            gateway = BoschGateway(
                session=session,
                session_type=self._protocol,
                host=self._host,
                access_key=self._access_key,
                access_token=self._access_token,
                password=self._password,
            )
            # Log XMPP endpoint for EasyControl devices
            if self._protocol == XMPP and hasattr(gateway, '_connector'):
                connector = gateway._connector
                if hasattr(connector, 'xmpp_host'):
                    _LOGGER.info(
                        "XMPP endpoint configured: host=%s, device_type=%s",
                        connector.xmpp_host,
                        self._device_type,
                    )
                elif hasattr(connector, '__class__'):
                    # Try to get from class if instance doesn't have it
                    connector_class = connector.__class__
                    if hasattr(connector_class, 'xmpp_host'):
                        _LOGGER.info(
                            "XMPP endpoint configured: host=%s, device_type=%s",
                            connector_class.xmpp_host,
                            self._device_type,
                        )
            return gateway
        
        try:
            # slixmpp must be created on HA's event loop: built in the executor
            # (Python 3.14) it binds to another loop and never connects
            # ("Can't connect to XMPP server"). HTTP keeps the executor path.
            if self._protocol == XMPP:
                self.gateway = _create_gateway()
            else:
                self.gateway = await self.hass.async_add_executor_job(_create_gateway)
            _LOGGER.debug("Gateway instance created successfully")
        except Exception as err:
            _LOGGER.error(
                "Failed to create Bosch gateway: device_type=%s, protocol=%s, host=%s, error=%s",
                self._device_type,
                self._protocol,
                self._host,
                err,
                exc_info=True,
            )
            raise ConfigEntryNotReady(
                f"Failed to initialize Bosch gateway: {err}"
            ) from err

        async def close_connection(event) -> None:
            """Close connection with server."""
            _LOGGER.debug("Closing connection to Bosch")
            await self.gateway.close()

        if await self.async_init_bosch():
            self.hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, close_connection)
            async_dispatcher_connect(
                self.hass, SIGNAL_BOSCH, self.async_get_signals
            )
            device_registry = dr.async_get(self.hass)
            device_registry.async_get_or_create(
                config_entry_id=self.config_entry.entry_id,
                identifiers={(DOMAIN, self.uuid)},
                manufacturer=self.gateway.device_model,
                model=self.gateway.device_type,
                name=self.gateway.device_name,
                sw_version=self.gateway.firmware,
            )
            await self.hass.config_entries.async_forward_entry_setups(
                self.config_entry,
                [component for component in self.supported_platforms if component != SOLAR]
            )
            if self._data.gateway:
                _LOGGER.debug("Registering debug services.")
                async_register_debug_service(hass=self.hass, entry=self)
            _LOGGER.debug(
                "Bosch component registered with platforms %s.",
                self.supported_platforms,
            )
            return True
        return False

    @callback
    def async_get_signals(self) -> None:
        """Prepare update after all entities are loaded."""
        if not self._signal_registered:
            _LOGGER.debug("Registering thermostat update interval.")
            self._signal_registered = True
            self._data.interval = async_track_time_interval(
                self.hass, self.thermostat_refresh, SCAN_INTERVAL
            )
            self._data.fw_interval = async_track_time_interval(
                self.hass,
                self.firmware_refresh,
                FIRMWARE_SCAN_INTERVAL,
            )
            async_call_later(self.hass, 1, self.thermostat_refresh)
            self.hass.async_create_task(self.recording_sensors_update())

    async def async_init_bosch(self) -> bool:
        """Initialize Bosch gateway module."""
        _LOGGER.debug(
            "Checking connection to Bosch gateway: host=%s, protocol=%s, device_type=%s",
            self._host,
            self._protocol,
            self._device_type,
        )
        try:
            await self.gateway.check_connection()
            _LOGGER.debug("Gateway connection check completed successfully")
        except (FirmwareException) as err:
            create_notification_firmware(hass=self.hass, msg=err)
            _LOGGER.error(
                "Firmware exception during connection check: host=%s, error=%s",
                self._host,
                err,
                exc_info=True,
            )
            return False
        except (UnknownDevice, EncryptionException) as err:
            _LOGGER.error(
                "Authentication/connection error: host=%s, protocol=%s, error=%s",
                self._host,
                self._protocol,
                err,
                exc_info=True,
            )
            _LOGGER.warning(
                "You might need to check your password or access token for host %s",
                self._host,
            )
            raise ConfigEntryNotReady(
                f"Cannot connect to Bosch gateway, host {self._host} with UUID: {self.uuid}"
            ) from err
        if not self.gateway.uuid:
            _LOGGER.error(
                "Gateway UUID not found after connection: host=%s",
                self._host,
            )
            raise ConfigEntryNotReady(
                f"Cannot connect to Bosch gateway, host {self._host} with UUID: {self.uuid}"
            )
        _LOGGER.debug(
            "Bosch BUS detected: type=%s, uuid=%s, device_name=%s",
            self.gateway.bus_type,
            self.gateway.uuid,
            getattr(self.gateway, "device_name", "Unknown"),
        )
        if not self.gateway.database:
            custom_db = load_json(self.hass.config.path(CUSTOM_DB), default=None)
            if custom_db:
                _LOGGER.info("Loading custom db file.")
                await self.gateway.custom_initialize(custom_db)
        if self.gateway.database:
            # Suppress debug print() in bosch_thermostat_client (get_sensor_class + Sensors.__init__)
            # which causes RecursionError in HA when stdout is wrapped by colorama.
            _old_print = builtins.print
            builtins.print = lambda *a, **k: None
            try:
                supported_bosch = await self.gateway.get_capabilities()
            finally:
                builtins.print = _old_print
            _LOGGER.debug(
                "Bosch supported capabilities retrieved: %s",
                supported_bosch,
            )
            for supported in supported_bosch:
                elements = SUPPORTED_PLATFORMS[supported]
                for element in elements:
                    if element not in self.supported_platforms:
                        self.supported_platforms.append(element)
            _LOGGER.debug(
                "Supported platforms determined: %s",
                self.supported_platforms,
            )
        self._data.gateway = self.gateway
        _LOGGER.info(
            "Bosch initialized successfully: uuid=%s, device_name=%s, platforms=%s",
            self.gateway.uuid,
            getattr(self.gateway, "device_name", "Unknown"),
            self.supported_platforms,
        )
        return True

    async def recording_sensors_update(self, now=None) -> bool | None:
        """Update of 1-hour sensors.

        It suppose to be called only once an hour
        so sensor get's average data from Bosch.
        """
        entities = self._data.recording
        if not entities:
            return
        recording_callback = self._data.recording_interval
        if recording_callback is not None:
            recording_callback()
            self._data.recording_interval = None
        updated = False
        signals = []
        now = dt_util.now()
        for entity in entities:
            if entity.enabled:
                try:
                    _LOGGER.debug("Updating component 1-hour Sensor by %s", id(self))
                    await entity.bosch_object.update(time=now)
                    updated = True
                    if entity.signal not in signals:
                        signals.append(entity.signal)
                except DeviceException as err:
                    _LOGGER.warning(
                        "Bosch object of entity %s is no longer available. %s",
                        entity.name,
                        err,
                    )
                except Exception:
                    # Anything else must not skip the reschedule below, or the
                    # 1-hour sensors stop until restart. CancelledError still
                    # propagates, so unload leaves no timer behind.
                    _LOGGER.exception(
                        "Unexpected error updating 1-hour sensor %s", entity.name
                    )

        def rounder(t):
            matching_seconds = [0]
            matching_minutes = [6]  # 6
            matching_hours = dt_util.parse_time_expression("*", 0, 23)
            return dt_util.find_next_time_expression_time(
                t, matching_seconds, matching_minutes, matching_hours
            )

        nexti = rounder(now + timedelta(seconds=1))
        self._data.recording_interval = async_track_point_in_utc_time(
            self.hass, self.recording_sensors_update, nexti
        )
        _LOGGER.debug("Next update of 1-hour sensors scheduled at: %s", nexti)
        if updated:
            _LOGGER.debug("Bosch 1-hour entitites updated.")
            for signal in signals:
                async_dispatcher_send(self.hass, signal)
            return True

    async def custom_put(self, path: str, value: Any) -> Any:
        """Send PUT directly to gateway without parsing."""
        if self._protocol == POINTTAPI:
            return await self.gateway.put(uri=path, value=value)
        return await self.gateway.raw_put(path=path, value=value)

    async def set_away_event(
        self, name: str, start: str, end: str
    ) -> dict[str, Any]:
        """Move the standing away event (slot ev1) and verify it on read-back (PoinTTAPI)."""
        if self._protocol != POINTTAPI:
            raise HomeAssistantError("set_away_event needs a PoinTTAPI gateway")
        wanted = {"name": name, "start": start, "end": end}
        async with self._update_lock:
            try:
                current = await self.gateway.get(uri=AWAY_EVENT_PATH)
            except RuntimeError as err:  # client raises RuntimeError on any non-200
                raise HomeAssistantError(
                    f"Standing event slot {AWAY_EVENT_PATH} is unavailable: {err}"
                ) from err
            events = current.get("value") if isinstance(current, dict) else None
            if not isinstance(events, list) or not events:
                raise HomeAssistantError(f"{AWAY_EVENT_PATH} holds no event to move")
            event = dict(events[0])
            event["name"] = base64.b64encode(name.encode()).decode()
            event["start"], event["end"] = start, end
            await self.gateway.put(uri=AWAY_EVENT_PATH, value=[event])
            seen = None
            for attempt in range(AWAY_EVENT_READBACK_ATTEMPTS):
                await asyncio.sleep(AWAY_EVENT_READBACK_DELAY)
                seen = await self._read_away_event()
                if seen == wanted:
                    return {**wanted, "verified": True}
        raise HomeAssistantError(
            f"{AWAY_EVENT_PATH} did not reflect the write after "
            f"{AWAY_EVENT_READBACK_ATTEMPTS} reads (device shows {seen})"
        )

    async def _read_away_event(self) -> dict[str, str] | None:
        try:
            got = await self.gateway.get(uri=AWAY_EVENT_PATH)
            e = got["value"][0]
            return {
                "name": base64.b64decode(e["name"]).decode(),
                "start": e["start"],
                "end": e["end"],
            }
        except (RuntimeError, KeyError, IndexError, TypeError, ValueError):
            return None  # treated as "not yet"; the caller retries then raises

    async def custom_get(self, path) -> Any:
        """Fetch value from gateway."""
        async with self._update_lock:
            if self._protocol == POINTTAPI:
                return await self.gateway.get(uri=path)
            return await self.gateway.raw_query(path=path)

    async def component_update(self, component_type=None, event_time=None):
        """Update data from HC, DHW, ZN, Sensors, Switch."""
        if component_type in self.supported_platforms:
            updated = False
            entities = getattr(self._data, component_type, [])
            entity_count = len(entities)
            _LOGGER.debug(
                "Updating component type %s: uuid=%s, entity_count=%d",
                component_type,
                self.uuid,
                entity_count,
            )
            for entity in entities:
                if entity.enabled:
                    try:
                        _LOGGER.debug(
                            "Updating entity: component=%s, entity_id=%s, name=%s",
                            component_type,
                            entity.entity_id,
                            entity.name,
                        )
                        await entity.bosch_object.update()
                        updated = True
                    except DeviceException as err:
                        _LOGGER.warning(
                            "Bosch object of entity %s (%s) is no longer available: %s",
                            entity.name,
                            entity.entity_id,
                            err,
                            exc_info=_LOGGER.isEnabledFor(logging.DEBUG),
                        )
            if updated:
                _LOGGER.debug(
                    "Bosch %s entities updated successfully: uuid=%s, updated_count=%d",
                    component_type,
                    self.uuid,
                    sum(1 for e in entities if e.enabled),
                )
                async_dispatcher_send(self.hass, SIGNALS[component_type])
                return True
            else:
                _LOGGER.debug(
                    "No updates for component type %s: uuid=%s",
                    component_type,
                    self.uuid,
                )
        else:
            _LOGGER.debug(
                "Component type %s not in supported platforms: uuid=%s, supported=%s",
                component_type,
                self.uuid,
                self.supported_platforms,
            )
        return False

    async def thermostat_refresh(self, event_time=None):
        """Call Bosch to refresh information."""
        if self._update_lock.locked():
            _LOGGER.debug(
                "Update already in progress for UUID %s. Skipping this update cycle.",
                self.uuid,
            )
            return
        _LOGGER.debug(
            "Starting Bosch thermostat refresh: uuid=%s, event_time=%s",
            self.uuid,
            event_time,
        )
        if self._protocol == POINTTAPI:
            if coordinator := getattr(self._data, "coordinator", None):
                await coordinator.async_request_refresh()
            return
        async with self._update_lock:
            await self.component_update(SENSOR, event_time)
            await self.component_update(BINARY_SENSOR, event_time)
            await self.component_update(CLIMATE, event_time)
            await self.component_update(WATER_HEATER, event_time)
            await self.component_update(SWITCH, event_time)
            await self.component_update(NUMBER, event_time)
            _LOGGER.debug(
                "Completed Bosch thermostat refresh: uuid=%s",
                self.uuid,
            )

    async def firmware_refresh(self, event_time=None):
        """Call Bosch to refresh firmware info."""
        if self._update_lock.locked():
            _LOGGER.debug("Update already in progress. Not updating.")
            return
        _LOGGER.debug("Updating info about Bosch firmware.")
        try:
            async with self._update_lock:
                await self.gateway.check_firmware_validity()
        except FirmwareException as err:
            create_notification_firmware(hass=self.hass, msg=err)

    async def make_rawscan(self, filename: str) -> dict:
        """Create rawscan from service."""
        rawscan = {}
        _LOGGER.info("Starting rawscan of Bosch component")
        async_create_persistent_notification(
            self.hass,
            title="Bosch scan",
            message=(
                "Starting rawscan. On a cloud (POINTTAPI) entry this walks "
                "every resource and can take several minutes."
                if self._protocol == POINTTAPI
                else "Starting rawscan"
            ),
            notification_id=NOTIFICATION_ID,
        )
        if self._protocol == POINTTAPI:
            # No update lock: the crawl can run for minutes and the coordinator
            # keeps polling beside it. Redacted like a diagnostics download, so
            # the file can be attached to an issue as it is (#63).
            rawscan = await full_resource_scan(self.gateway)
            rawscan["resources"] = {
                path: _redact_path_response(path, resp)
                for path, resp in rawscan["resources"].items()
            }
        else:
            async with self._update_lock:
                rawscan = await self.gateway.rawscan()
        try:
            # HA doesn't create www/ by default (#78).
            await self.hass.async_add_executor_job(
                partial(os.makedirs, os.path.dirname(filename), exist_ok=True)
            )
            await self.hass.async_add_executor_job(save_json, filename, rawscan)
        except (OSError, HomeAssistantError) as err:  # save_json raises WriteError
            # The scan still comes back as the action response.
            _LOGGER.error("Can't create file. %s", err)
            return rawscan
        url = "{}{}{}".format(
            get_url(self.hass),
            "/local/bosch_scan.json?v",
            random.randint(0, 5000),
        )
        _LOGGER.info(f"Rawscan success. Your URL: {url}")
        partial_note = (
            " The scan hit its 10-minute ceiling, so the file is partial."
            if isinstance(rawscan, dict) and rawscan.get("partial")
            else ""
        )
        async_create_persistent_notification(
            self.hass,
            title="Bosch scan",
            message=(f"[{url}]({url}) (saved to `{filename}`){partial_note}"),
            notification_id=NOTIFICATION_ID,
        )
        return rawscan

    async def async_reset(self) -> bool:
        """Reset this device to default state."""
        _LOGGER.debug("Unloading Bosch module.")
        _LOGGER.debug("Closing connection to gateway.")
        tasks: list[Awaitable] = [
            self.hass.config_entries.async_forward_entry_unload(
                self.config_entry, platform
            )
            for platform in self.supported_platforms
        ]
        unload_ok = await asyncio.gather(*tasks)
        await self.gateway.close(force=False)
        return all(unload_ok)
