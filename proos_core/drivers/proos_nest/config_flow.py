"""ProOS Nest — added once, with nothing to fill in. The Google account is linked from ProOS (through ProOS Connect)."""
from homeassistant.config_entries import ConfigFlow

from .const import DOMAIN


class ProosNestFlow(ConfigFlow, domain=DOMAIN):
    VERSION = 1

    async def async_step_user(self, user_input=None):
        await self.async_set_unique_id(DOMAIN)
        self._abort_if_unique_id_configured()
        return self.async_create_entry(title="Google Nest", data={})
