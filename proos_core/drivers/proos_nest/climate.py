"""ProOS Nest — the thermostat."""
from homeassistant.components.climate import (
    ATTR_HVAC_MODE,
    ATTR_TARGET_TEMP_HIGH,
    ATTR_TARGET_TEMP_LOW,
    ClimateEntity,
    ClimateEntityFeature,
    HVACAction,
    HVACMode,
)
from homeassistant.const import ATTR_TEMPERATURE, UnitOfTemperature
from homeassistant.core import callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from . import sdm
from .const import DOMAIN, MAX_C, MIN_C

TO_HA = {"HEAT": HVACMode.HEAT, "COOL": HVACMode.COOL, "HEATCOOL": HVACMode.HEAT_COOL, "OFF": HVACMode.OFF}
TO_NEST = {v: k for k, v in TO_HA.items()}


def device_info(facts):
    return DeviceInfo(identifiers={(DOMAIN, facts["id"])}, manufacturer="Google Nest", model="Thermostat",
                      name=facts["name"], suggested_area=facts["room"] or None)


async def async_setup_entry(hass, entry, async_add_entities):
    coord = entry.runtime_data
    known = set()

    @callback
    def _add():
        new = [i for i in (coord.data or {}) if i not in known]
        if new:
            known.update(new)
            async_add_entities(NestThermostat(coord, i) for i in new)

    _add()
    entry.async_on_unload(coord.async_add_listener(_add))


class NestThermostat(CoordinatorEntity, ClimateEntity):
    _attr_has_entity_name = True
    _attr_name = None
    _attr_temperature_unit = UnitOfTemperature.CELSIUS
    _attr_min_temp = MIN_C
    _attr_max_temp = MAX_C
    _attr_target_temperature_step = 0.5
    _enable_turn_on_off_backwards_compatibility = False

    def __init__(self, coord, tid):
        super().__init__(coord)
        self._tid = tid
        self._attr_unique_id = tid
        self._attr_device_info = device_info(coord.data[tid])
        self._last_on = None

    @property
    def _f(self):
        return (self.coordinator.data or {}).get(self._tid) or {}

    @property
    def available(self):
        return bool(super().available and self._f and self._f.get("online"))

    @property
    def supported_features(self):
        f, feat = self._f, ClimateEntityFeature.TURN_OFF | ClimateEntityFeature.TURN_ON
        feat |= ClimateEntityFeature.TARGET_TEMPERATURE
        if "HEATCOOL" in (f.get("modes") or []):
            feat |= ClimateEntityFeature.TARGET_TEMPERATURE_RANGE
        if f.get("has_eco"):
            feat |= ClimateEntityFeature.PRESET_MODE
        if f.get("has_fan"):
            feat |= ClimateEntityFeature.FAN_MODE
        return feat

    @property
    def hvac_modes(self):
        return [TO_HA[m] for m in (self._f.get("modes") or []) if m in TO_HA] or [HVACMode.OFF]

    @property
    def hvac_mode(self):
        return TO_HA.get(self._f.get("mode"))

    @property
    def hvac_action(self):
        doing = self._f.get("doing")
        if doing == "HEATING":
            return HVACAction.HEATING
        if doing == "COOLING":
            return HVACAction.COOLING
        if doing is None:
            return None
        return HVACAction.OFF if self._f.get("mode") == "OFF" else HVACAction.IDLE

    @property
    def current_temperature(self):
        return self._f.get("temperature")

    @property
    def current_humidity(self):
        h = self._f.get("humidity")
        return None if h is None else round(h)

    @property
    def target_temperature(self):
        m = self._f.get("mode")
        return self._f.get("heat") if m == "HEAT" else self._f.get("cool") if m == "COOL" else None

    @property
    def target_temperature_low(self):
        return self._f.get("heat") if self._f.get("mode") == "HEATCOOL" else None

    @property
    def target_temperature_high(self):
        return self._f.get("cool") if self._f.get("mode") == "HEATCOOL" else None

    @property
    def preset_modes(self):
        return ["none", "eco"] if self._f.get("has_eco") else None

    @property
    def preset_mode(self):
        if not self._f.get("has_eco"):
            return None
        return "eco" if self._f.get("eco") else "none"

    @property
    def fan_modes(self):
        return ["on", "off"] if self._f.get("has_fan") else None

    @property
    def fan_mode(self):
        if not self._f.get("has_fan"):
            return None
        return "on" if self._f.get("fan") else "off"

    @callback
    def _handle_coordinator_update(self):
        if self._f.get("mode") and self._f.get("mode") != "OFF":
            self._last_on = self._f.get("mode")
        super()._handle_coordinator_update()

    async def _send(self, command):
        await self.coordinator.async_command(self._f.get("device_name"), command)

    async def async_set_hvac_mode(self, hvac_mode):
        try:
            await self._send(sdm.cmd_mode(TO_NEST.get(hvac_mode)))
        except ValueError as e:
            raise HomeAssistantError(str(e)) from e

    async def async_turn_off(self):
        await self._send(sdm.cmd_mode("OFF"))

    async def async_turn_on(self):
        modes = [m for m in (self._f.get("modes") or []) if m != "OFF"]
        if not modes:
            raise HomeAssistantError("This thermostat has no mode to turn on.")
        await self._send(sdm.cmd_mode(self._last_on if self._last_on in modes else modes[0]))

    async def async_set_temperature(self, **kwargs):
        mode = TO_NEST.get(kwargs.get(ATTR_HVAC_MODE)) if kwargs.get(ATTR_HVAC_MODE) else None
        try:
            command = sdm.cmd_setpoint(self._f, temperature=kwargs.get(ATTR_TEMPERATURE), low=kwargs.get(ATTR_TARGET_TEMP_LOW),
                                       high=kwargs.get(ATTR_TARGET_TEMP_HIGH), mode=mode)
        except ValueError as e:
            raise HomeAssistantError(str(e)) from e
        if mode and mode != self._f.get("mode"):
            await self._send(sdm.cmd_mode(mode))
        await self._send(command)

    async def async_set_preset_mode(self, preset_mode):
        await self._send(sdm.cmd_eco(preset_mode == "eco"))

    async def async_set_fan_mode(self, fan_mode):
        await self._send(sdm.cmd_fan(fan_mode == "on"))
