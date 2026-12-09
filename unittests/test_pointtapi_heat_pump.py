"""Heat pump energy sensors on POINTTAPI (/energy/historyHourly electric fields)."""

from unittest.mock import patch

from custom_components.bosch import pointtapi_entities as pe


def _history(*entries):
    return {"/energy/historyHourly": {"value": [{"entries": list(entries)}]}}


HP_TODAY = _history(
    {"d": "09-12-2026", "h": 10, "eCh": 2, "eHw": 0, "eCo": 0, "pChH": 6, "pHwH": 0, "pCo": 0, "aCh": 0, "aHw": 0},
    {"d": "09-12-2026", "h": 11, "eCh": 1, "eHw": 1, "eCo": 0, "pChH": 3, "pHwH": 2, "pCo": 0, "aCh": 1, "aHw": 0},
    {"d": "08-12-2026", "h": 23, "eCh": 5, "eHw": 0, "eCo": 0, "pChH": 9, "pHwH": 0, "pCo": 0, "aCh": 0, "aHw": 0},
)
BOILER = _history({"d": "09-12-2026", "h": 10, "gCh": 1.5, "gHw": 0.5})


def test_heat_pump_detection():
    assert pe._is_heat_pump(HP_TODAY) is True
    assert pe._is_heat_pump(BOILER) is False
    assert pe._is_heat_pump({}) is False
    assert pe._is_heat_pump(None) is False
    # Flat list form (no "entries" wrapper) is accepted too.
    flat = {"/energy/historyHourly": {"value": [{"d": "09-12-2026", "eCh": 1}]}}
    assert pe._is_heat_pump(flat) is True


def test_heat_pump_daily_sums_and_cop():
    with patch.object(pe, "_today_dm", return_value="09-12"):
        assert pe._hp_sum_today("eCh")(HP_TODAY) == 3
        assert pe._hp_sum_today(*pe.HP_ELECTRIC_FIELDS)(HP_TODAY) == 4
        assert pe._hp_sum_today("aCh", "aHw")(HP_TODAY) == 1
        # Heat produced 11 kWh from 4 kWh of electricity today.
        assert pe._hp_cop_today(HP_TODAY) == 2.75
        assert pe._hp_sum_today("eCh")(_history()) is None
    with patch.object(pe, "_today_dm", return_value="10-12"):
        assert pe._hp_sum_today("eCh")(HP_TODAY) is None
        assert pe._hp_cop_today(HP_TODAY) is None


def test_heat_pump_sensor_set_replaces_boiler_only_sensors():
    descriptions = pe._pointtapi_heat_pump_sensor_descriptions()
    keys = {d.key for d in descriptions}
    assert "/energy/hp_cop" in keys
    assert "/energy/hp_backup_heater" in keys
    assert len(keys) == len(descriptions) == 9
    assert not keys & pe.HP_SKIP_SENSOR_KEYS
