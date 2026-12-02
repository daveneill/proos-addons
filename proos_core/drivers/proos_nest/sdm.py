"""ProOS Nest — reading and commanding a thermostat, as Google's guide spells it (register 1627, 2 Dec 2026).

One plain module with no platform in it, so it can be held to the guide by a bench:
developers.google.com/nest/device-access/api/thermostat (read 2 Dec 2026).
  · modes: HEAT, COOL, HEATCOOL, OFF. Eco is a separate switch: MANUAL_ECO / OFF.
  · a setpoint changes only in HEAT (SetHeat), COOL (SetCool) or HEATCOOL (SetRange) — Celsius — never while OFF or in Eco.
  · Eco's own setpoints are the person's and cannot be changed from here.
  · the fan is a timer.
What a thermostat does not report is None here — never a made-up number.
"""
BASE = "https://smartdevicemanagement.googleapis.com/v1/"
T = "sdm.devices.traits."
C = "sdm.devices.commands."
MODES = ("HEAT", "COOL", "HEATCOOL", "OFF")


def url_devices(project_id):
    return BASE + "enterprises/%s/devices" % project_id


def url_command(device_name):
    """The command address for a device, from the device's own name (enterprises/<project>/devices/<id>)."""
    parts = str(device_name or "").split("/")
    if len(parts) != 4 or parts[0] != "enterprises" or parts[2] != "devices" or not all(
            p and all(ch.isalnum() or ch in "-_" for ch in p) for p in (parts[1], parts[3])):
        raise ValueError("that is not a device")
    return BASE + device_name + ":executeCommand"


def _num(v):
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def read(device):
    """A thermostat, as Google sends it, in plain facts — or None when the device is not a thermostat."""
    if not isinstance(device, dict) or device.get("type") != "sdm.devices.types.THERMOSTAT":
        return None
    tr = device.get("traits") or {}
    g = lambda name: tr.get(T + name) or {}
    room = next((str(p.get("displayName")) for p in (device.get("parentRelations") or []) if p.get("displayName")), "")
    eco_t, mode_t, sp, fan_t, conn = g("ThermostatEco"), g("ThermostatMode"), g("ThermostatTemperatureSetpoint"), g("Fan"), g("Connectivity")
    eco = eco_t.get("mode") == "MANUAL_ECO"
    src = eco_t if eco else sp
    return {
        "id": str(device.get("name") or "").rsplit("/", 1)[-1],
        "device_name": str(device.get("name") or ""),
        "name": str(g("Info").get("customName") or room or "Thermostat"),
        "room": room,
        "online": (conn.get("status") == "ONLINE") if conn else bool(g("Temperature")),
        "mode": mode_t.get("mode") if mode_t.get("mode") in MODES else None,
        "modes": [m for m in (mode_t.get("availableModes") or []) if m in MODES],
        "temperature": _num(g("Temperature").get("ambientTemperatureCelsius")),
        "humidity": _num(g("Humidity").get("ambientHumidityPercent")),
        "doing": g("ThermostatHvac").get("status") or None,
        "eco": eco,
        "has_eco": "MANUAL_ECO" in (eco_t.get("availableModes") or []),
        "heat": _num(src.get("heatCelsius")),
        "cool": _num(src.get("coolCelsius")),
        "fan": fan_t.get("timerMode") == "ON",
        "has_fan": bool(fan_t),
    }


def thermostats(listing):
    """Every thermostat in Google's device list."""
    return [f for f in (read(d) for d in ((listing or {}).get("devices") or [])) if f]


def cmd_mode(mode):
    if mode not in MODES:
        raise ValueError("a Nest thermostat has no %s mode" % mode)
    return {"command": C + "ThermostatMode.SetMode", "params": {"mode": mode}}


def cmd_eco(on):
    return {"command": C + "ThermostatEco.SetMode", "params": {"mode": "MANUAL_ECO" if on else "OFF"}}


def cmd_fan(on, seconds=900):
    if not on:
        return {"command": C + "Fan.SetTimer", "params": {"timerMode": "OFF"}}
    return {"command": C + "Fan.SetTimer", "params": {"timerMode": "ON", "duration": "%ds" % int(seconds)}}


def cmd_setpoint(facts, temperature=None, low=None, high=None, mode=None):
    """The one command that sets the target for the mode the thermostat is in (or is about to be put in: mode=)."""
    mode = mode or (facts or {}).get("mode")
    if (facts or {}).get("eco"):
        raise ValueError("The thermostat is in Eco. Turn Eco off to change the temperature.")
    if mode == "OFF" or mode is None:
        raise ValueError("The thermostat is off. Choose Heat or Cool to set a temperature.")
    pre = C + "ThermostatTemperatureSetpoint."
    if mode == "HEATCOOL":
        if low is None or high is None:
            raise ValueError("Heat and Cool together needs both a low and a high temperature.")
        if float(low) >= float(high):
            raise ValueError("The low temperature must be below the high one.")
        return {"command": pre + "SetRange", "params": {"heatCelsius": float(low), "coolCelsius": float(high)}}
    if temperature is None:
        raise ValueError("One temperature is needed in %s." % ("Heat" if mode == "HEAT" else "Cool"))
    if mode == "HEAT":
        return {"command": pre + "SetHeat", "params": {"heatCelsius": float(temperature)}}
    return {"command": pre + "SetCool", "params": {"coolCelsius": float(temperature)}}
