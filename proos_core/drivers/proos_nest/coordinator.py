"""ProOS Nest — one reader for every thermostat in the linked Google home."""
import asyncio
import json
import logging
import time
from datetime import timedelta

from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from . import sdm
from .const import DOMAIN, SCAN_S

_LOGGER = logging.getLogger(__name__)


class NestCoordinator(DataUpdateCoordinator):
    """data: {thermostat id: facts (sdm.read)}"""

    def __init__(self, hass, entry):
        super().__init__(hass, _LOGGER, name=DOMAIN, update_interval=timedelta(seconds=SCAN_S))
        self.entry = entry
        self._pass = None

    def _read_pass(self):
        # ProOS Core writes this: {"access_token", "project_id", "expires_at"} — an hour's pass, never the sign-in itself
        try:
            with open(self.hass.config.path(".storage", "proos_nest.token"), encoding="utf-8") as fh:
                d = json.load(fh)
        except Exception:                                        # noqa: BLE001
            return None
        if not isinstance(d, dict) or not d.get("access_token") or not d.get("project_id"):
            return None
        return d if float(d.get("expires_at") or 0) > time.time() + 30 else None

    async def _get_pass(self):
        if self._pass and float(self._pass.get("expires_at") or 0) > time.time() + 90:
            return self._pass
        self._pass = await self.hass.async_add_executor_job(self._read_pass)
        return self._pass

    async def _async_update_data(self):
        tok = await self._get_pass()
        if not tok:
            raise UpdateFailed("Waiting for the Google sign-in. Link the Google account from ProOS.")
        session = async_get_clientsession(self.hass)
        try:
            async with asyncio.timeout(20):
                resp = await session.get(sdm.url_devices(tok["project_id"]),
                                         headers={"Authorization": "Bearer " + tok["access_token"]})
                if resp.status == 401:
                    self._pass = None
                    raise UpdateFailed("Google did not accept the pass; a fresh one is on its way")
                if resp.status != 200:
                    raise UpdateFailed("Google answered %s" % resp.status)
                body = await resp.json()
        except UpdateFailed:
            raise
        except Exception as e:                                   # noqa: BLE001
            raise UpdateFailed("Google could not be reached: %s" % str(e)[:120]) from e
        return {t["id"]: t for t in sdm.thermostats(body)}

    async def async_command(self, device_name, command):
        """Send one command to one thermostat; Google's own words on a refusal."""
        tok = await self._get_pass()
        if not tok:
            raise HomeAssistantError("The Google account is not linked. Link it from ProOS.")
        session = async_get_clientsession(self.hass)
        try:
            async with asyncio.timeout(20):
                resp = await session.post(sdm.url_command(device_name), json=command,
                                          headers={"Authorization": "Bearer " + tok["access_token"]})
                if resp.status != 200:
                    said = ""
                    try:
                        said = str(((await resp.json()) or {}).get("error", {}).get("message") or "")
                    except Exception:                            # noqa: BLE001
                        pass
                    raise HomeAssistantError(said or "Google answered %s" % resp.status)
        except HomeAssistantError:
            raise
        except Exception as e:                                   # noqa: BLE001
            raise HomeAssistantError("Google could not be reached: %s" % str(e)[:120]) from e
        await self.async_request_refresh()
