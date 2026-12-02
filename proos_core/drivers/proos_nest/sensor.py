"""ProOS Nest — the room's temperature and humidity, as the thermostat reads them."""
from homeassistant.components.sensor import SensorDeviceClass, SensorEntity, SensorStateClass
from homeassistant.const import PERCENTAGE, UnitOfTemperature
from homeassistant.core import callback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .climate import device_info

KINDS = {"temperature": (SensorDeviceClass.TEMPERATURE, UnitOfTemperature.CELSIUS),
         "humidity": (SensorDeviceClass.HUMIDITY, PERCENTAGE)}


async def async_setup_entry(hass, entry, async_add_entities):
    coord = entry.runtime_data
    known = set()

    @callback
    def _add():
        new = [(i, k) for i, f in (coord.data or {}).items() for k in KINDS if (i, k) not in known and f.get(k) is not None]
        if new:
            known.update(new)
            async_add_entities(NestReading(coord, i, k) for i, k in new)

    _add()
    entry.async_on_unload(coord.async_add_listener(_add))


class NestReading(CoordinatorEntity, SensorEntity):
    _attr_has_entity_name = True
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(self, coord, tid, kind):
        super().__init__(coord)
        self._tid, self._kind = tid, kind
        self._attr_unique_id = "%s_%s" % (tid, kind)
        self._attr_translation_key = kind
        self._attr_device_class, self._attr_native_unit_of_measurement = KINDS[kind]
        self._attr_device_info = device_info(coord.data[tid])

    @property
    def _f(self):
        return (self.coordinator.data or {}).get(self._tid) or {}

    @property
    def available(self):
        return bool(super().available and self._f.get("online") and self._f.get(self._kind) is not None)

    @property
    def native_value(self):
        return self._f.get(self._kind)
