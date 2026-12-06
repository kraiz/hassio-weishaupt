"""Sensor platform for Weishaupt WTC integration."""

from __future__ import annotations

import logging
from functools import cached_property
from typing import Any
from zoneinfo import ZoneInfo

from homeassistant.components.sensor import RestoreSensor, SensorEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .coordinator import WeishauptDataUpdateCoordinator
from .parsing import (
    accumulate_daily_total,
    build_device_time,
    decode_fault_status,
    decode_fault_status_attributes,
    decode_module_attributes,
    extract_value_segment,
)
from .sensors import (
    ALL_SENSORS,
    OPTIONAL_GROUPS,
    WeishauptDeviceGroup,
    WeishauptSensorDefinition,
)

_LOGGER = logging.getLogger(__name__)

DEVICE_GROUP_NAMES = {
    WeishauptDeviceGroup.SG: "Systemgerät",
    WeishauptDeviceGroup.WTC: "WTC Kessel",
    WeishauptDeviceGroup.HK: "Heizkreis 2",
    WeishauptDeviceGroup.HK3: "Heizkreis 3",
    WeishauptDeviceGroup.WW: "Warmwasser",
    WeishauptDeviceGroup.SOL: "Solar",
    WeishauptDeviceGroup.KA: "Kaskade",
    WeishauptDeviceGroup.RF: "Raumfühler",
}

DEVICE_GROUP_MODELS = {
    WeishauptDeviceGroup.SG: "WEM-Systemgerät",
    WeishauptDeviceGroup.WTC: "WTC Brennwertgerät",
    WeishauptDeviceGroup.HK: "EM-HK Heizkreis",
    WeishauptDeviceGroup.HK3: "EM-HK Heizkreis",
    WeishauptDeviceGroup.WW: "EM-WW Warmwasser",
    WeishauptDeviceGroup.SOL: "EM-Sol Solar",
    WeishauptDeviceGroup.KA: "EM-KA Kaskade",
    WeishauptDeviceGroup.RF: "RF Raumfühler",
}


def _device_identifier(entry_id: str, group: WeishauptDeviceGroup) -> tuple[str, str]:
    """Return the device registry identifier for a Weishaupt group."""
    return (DOMAIN, f"{entry_id}_{group.value}")


def _system_device_identifier(entry_id: str) -> tuple[str, str]:
    """Return the device registry identifier for the system device."""
    return _device_identifier(entry_id, WeishauptDeviceGroup.SG)


def _via_device_id(hass: HomeAssistant, entry_id: str) -> str | None:
    """Resolve the SG device's registry id for use as via_device_id."""
    registry = dr.async_get(hass)
    sg_device = registry.async_get_device_by_identifier(
        _system_device_identifier(entry_id), entry_id
    )
    return sg_device.id if sg_device is not None else None


def _is_group_active(
    coordinator: WeishauptDataUpdateCoordinator, group: WeishauptDeviceGroup
) -> bool:
    """Return whether an optional device group was detected on this device."""
    if group not in OPTIONAL_GROUPS:
        return True
    return coordinator.active_groups is not None and group in coordinator.active_groups


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Weishaupt WTC sensors from a config entry."""
    coordinator: WeishauptDataUpdateCoordinator = hass.data[DOMAIN][entry.entry_id]

    device_registry = dr.async_get(hass)
    device_registry.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={_system_device_identifier(entry.entry_id)},
        name="Weishaupt Systemgerät",
        manufacturer="Weishaupt",
        model=DEVICE_GROUP_MODELS[WeishauptDeviceGroup.SG],
    )

    entities: list[WeishauptSensorEntity] = []
    for sensor_def in ALL_SENSORS:
        # Skip creating a read-only sensor when a writable Select, Button or Switch exists
        if sensor_def.key in {"sg_betriebsart_hk1_vorgabe", "sg_warmwasser_push", "sg_betriebsart_warmwasser"}:
            continue
        if not _is_group_active(coordinator, sensor_def.group):
            continue

        entity_class = (
            WeishauptCumulativeEnergySensor
            if sensor_def.accumulate_from is not None
            else WeishauptSensorEntity
        )
        entities.append(
            entity_class(
                coordinator=coordinator,
                sensor_def=sensor_def,
                entry=entry,
            )
        )

    async_add_entities(entities)


class WeishauptSensorEntity(
    CoordinatorEntity[WeishauptDataUpdateCoordinator], SensorEntity
):
    """Representation of a Weishaupt WTC sensor."""

    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: WeishauptDataUpdateCoordinator,
        sensor_def: WeishauptSensorDefinition,
        entry: ConfigEntry,
    ) -> None:
        """Initialize the sensor."""
        super().__init__(coordinator)
        self._sensor_def = sensor_def
        self._entry = entry

        # Entity attributes
        self._attr_unique_id = f"{entry.entry_id}_{sensor_def.key}"
        self._attr_translation_key = sensor_def.key
        self._attr_native_unit_of_measurement = sensor_def.unit
        self._attr_device_class = sensor_def.device_class
        self._attr_state_class = sensor_def.state_class
        self._attr_icon = sensor_def.icon
        if sensor_def.precision is not None:
            self._attr_suggested_display_precision = sensor_def.precision

        if sensor_def.entity_category == "diagnostic":
            self._attr_entity_category = EntityCategory.DIAGNOSTIC
            if sensor_def.entity_registry_enabled_default is not None:
                self._attr_entity_registry_enabled_default = sensor_def.entity_registry_enabled_default
            else:
                # Disable diagnostic sensors by default in the entity registry
                self._attr_entity_registry_enabled_default = False
        elif sensor_def.entity_category == "config":
            self._attr_entity_category = EntityCategory.CONFIG

    @cached_property
    def device_info(self) -> DeviceInfo:
        """Return device info for this sensor."""
        group = self._sensor_def.group
        if group is WeishauptDeviceGroup.SG:
            return DeviceInfo(
                identifiers={_device_identifier(self._entry.entry_id, group)},
                name=f"Weishaupt {DEVICE_GROUP_NAMES.get(group, group.value)}",
                manufacturer="Weishaupt",
                model=DEVICE_GROUP_MODELS.get(group, "Unknown"),
            )
        return DeviceInfo(
            identifiers={_device_identifier(self._entry.entry_id, group)},
            name=f"Weishaupt {DEVICE_GROUP_NAMES.get(group, group.value)}",
            manufacturer="Weishaupt",
            model=DEVICE_GROUP_MODELS.get(group, "Unknown"),
            via_device_id=_via_device_id(self.hass, self._entry.entry_id),
        )

    @property
    def available(self) -> bool:  # type: ignore[override]
        """Return True if the sensor data is available."""
        if self._sensor_def.key == "sg_device_time":
            required_keys = [
                "sg_uhrzeit_stunden",
                "sg_uhrzeit_minuten",
                "sg_datum_tag",
                "sg_datum_monat",
                "sg_datum_jahr",
            ]
            return (
                super().available
                and self.coordinator.data is not None
                and all(key in self.coordinator.data for key in required_keys)
            )

        data_key = self._sensor_def.source_key or self._sensor_def.key
        return (
            super().available
            and self.coordinator.data is not None
            and data_key in self.coordinator.data
        )

    @callback
    def _handle_coordinator_update(self) -> None:
        """Handle updated data from the coordinator."""
        self.async_write_ha_state()

    @property
    def native_value(self) -> Any:  # type: ignore[override]
        """Return the sensor value."""
        if self.coordinator.data is None:
            return None

        sensor_def = self._sensor_def

        # Special handling for the consolidated device time sensor
        if sensor_def.key == "sg_device_time":
            required_keys = [
                "sg_uhrzeit_stunden",
                "sg_uhrzeit_minuten",
                "sg_datum_tag",
                "sg_datum_monat",
                "sg_datum_jahr",
            ]
            vals: dict[str, int] = {}
            for k in required_keys:
                d = self.coordinator.data.get(k)
                if not d:
                    return None
                vals[k] = d.get("value_int", 0)

            return build_device_time(vals, ZoneInfo(self.hass.config.time_zone))

        data_key = sensor_def.source_key or sensor_def.key
        data = self.coordinator.data.get(data_key)
        if data is None:
            return None

        raw_value = data["value_int"]
        value_size = sensor_def.byte_length or sensor_def.vs

        if sensor_def.source_key is not None:
            extracted = extract_value_segment(
                data.get("value_hex", ""),
                sensor_def.byte_offset,
                value_size,
            )
            if extracted is None:
                return None
            _, raw_value = extracted

        # Signed values: convert first, so a valid -1 (0xFFFF) is not mistaken
        # for a sentinel. The most negative value (0x8000 / 0x80000000) means
        # 'not available'.
        if sensor_def.signed and value_size in (2, 4):
            bits = 8 * value_size
            if raw_value >= 1 << (bits - 1):
                raw_value -= 1 << bits
            if raw_value == -(1 << (bits - 1)):
                return None
        # Unsigned sentinels: 16-bit 0xFFFF, 32-bit 0xFFFFFFFF
        elif (value_size == 2 and raw_value in (0x8000, 0xFFFF)) or (
            value_size == 4 and raw_value in (0x80000000, 0xFFFFFFFF)
        ):
            return None

        if raw_value in sensor_def.none_values:
            return None

        if sensor_def.key == "sg_fehler_warnung_status":
            return decode_fault_status(raw_value)

        # If there's a value map, return the mapped string
        if sensor_def.value_map is not None:
            return sensor_def.value_map.get(raw_value, f"Unknown ({raw_value})")

        # Apply scale factor
        if sensor_def.scale != 1.0:
            if sensor_def.precision == 0:
                return round(raw_value * sensor_def.scale)
            precision = 2 if sensor_def.precision is None else sensor_def.precision
            return round(raw_value * sensor_def.scale, precision)

        return raw_value

    @property
    def extra_state_attributes(self) -> dict[str, Any]:  # type: ignore[override]
        """Return additional state attributes."""
        attrs: dict[str, Any] = {
            "modbus_register": self._sensor_def.modbus_reg,
            "device_group": self._sensor_def.group.value,
        }

        if self._sensor_def.source_key is not None:
            attrs["source_sensor"] = self._sensor_def.source_key

        if self.coordinator.data:
            data_key = self._sensor_def.source_key or self._sensor_def.key
            data = self.coordinator.data.get(data_key)
            if data:
                raw_value_hex = data.get("value_hex", "")
                raw_value_int = data.get("value_int", 0)

                if self._sensor_def.source_key is not None:
                    extracted = extract_value_segment(
                        raw_value_hex,
                        self._sensor_def.byte_offset,
                        self._sensor_def.byte_length or self._sensor_def.vs,
                    )
                    if extracted is not None:
                        raw_value_hex, raw_value_int = extracted

                attrs["raw_value_hex"] = raw_value_hex
                attrs["raw_value_int"] = raw_value_int

                if self._sensor_def.key == "sg_fehler_warnung_status":
                    attrs.update(decode_fault_status_attributes(raw_value_int))
                elif self._sensor_def.key == "sg_fehler_modul":
                    attrs.update(decode_module_attributes(raw_value_int))
                elif self._sensor_def.key == "sg_canopen_fehlerblock":
                    status = extract_value_segment(raw_value_hex, 2, 2)
                    number = extract_value_segment(raw_value_hex, 4, 2)
                    module = extract_value_segment(raw_value_hex, 6, 2)
                    if status is not None:
                        attrs["fault_status"] = decode_fault_status(status[1])
                        attrs.update(decode_fault_status_attributes(status[1]))
                    if number is not None:
                        attrs["fault_number"] = number[1]
                    if module is not None:
                        attrs.update(decode_module_attributes(module[1]))

        return attrs


class WeishauptCumulativeEnergySensor(WeishauptSensorEntity, RestoreSensor):
    """Running energy total from a daily-value source sensor.

    Only the source sensor is used. Its value changes once a day, and each change adds
    the new value to the total. The total and the last source value are restored after
    a restart, so a restart does not count the same day twice. Days when Home Assistant
    was off are lost, because the device only reports yesterday.
    """

    def __init__(
        self,
        coordinator: WeishauptDataUpdateCoordinator,
        sensor_def: WeishauptSensorDefinition,
        entry: ConfigEntry,
    ) -> None:
        """Initialize the cumulative sensor."""
        super().__init__(coordinator=coordinator, sensor_def=sensor_def, entry=entry)
        self._total = 0.0
        self._last_source: int | None = None

    def _read_source(self) -> int | None:
        """Return the raw source value, or None if it is missing or a sentinel."""
        data = self.coordinator.data
        if not data:
            return None
        item = data.get(self._sensor_def.accumulate_from or "")
        if not item:
            return None
        raw = item.get("value_int")
        if raw is None or raw in (0x80000000, 0xFFFFFFFF):
            return None
        return raw

    def _accumulate(self) -> None:
        """Add the source value to the total when it has changed."""
        raw = self._read_source()
        if raw is None:
            return
        self._total, self._last_source = accumulate_daily_total(
            self._total, self._last_source, raw, self._sensor_def.scale
        )

    async def async_added_to_hass(self) -> None:
        """Restore the total and the last source value, then catch up."""
        await super().async_added_to_hass()
        last = await self.async_get_last_state()
        if last is not None:
            try:
                self._total = float(last.state)
            except (TypeError, ValueError):
                self._total = 0.0
            source = last.attributes.get("source_value")
            if isinstance(source, int):
                self._last_source = source
        self._accumulate()

    @property
    def available(self) -> bool:  # type: ignore[override]
        """Return True while the source value is readable."""
        return self.coordinator.last_update_success and self._read_source() is not None

    @property
    def native_value(self) -> float:  # type: ignore[override]
        """Return the running total in kWh."""
        return round(self._total, 2)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:  # type: ignore[override]
        """Return the source value used for the next comparison."""
        attrs: dict[str, Any] = {"source_sensor": self._sensor_def.accumulate_from}
        attrs["source_value"] = self._last_source
        return attrs

    @callback
    def _handle_coordinator_update(self) -> None:
        """Accumulate the new source value and write the state."""
        self._accumulate()
        self.async_write_ha_state()
