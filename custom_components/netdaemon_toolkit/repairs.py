"""Repair flow: overwrite customized toolkit apps with the bundled version (keeping .bak copies)."""
from pathlib import Path

import voluptuous as vol
from homeassistant import data_entry_flow
from homeassistant.components.repairs import ConfirmRepairFlow, RepairsFlow
from homeassistant.core import HomeAssistant

from .app_files import async_apply_when_connected, async_overwrite_customized
from .const import CUSTOMIZED_ISSUE_ID, TOOLKIT_APPS_REL


class OverwriteCustomizedFlow(RepairsFlow):
    def __init__(self, data: dict) -> None:
        self._directory: str = data["directory"]
        self._files: list[str] = list(data["files"])

    async def async_step_init(self, user_input: dict[str, str] | None = None) -> data_entry_flow.FlowResult:
        return await self.async_step_confirm()

    async def async_step_confirm(self, user_input: dict[str, str] | None = None) -> data_entry_flow.FlowResult:
        if user_input is not None:
            await async_overwrite_customized(self.hass, self._directory, self._files)
            self.hass.async_create_task(async_apply_when_connected(self.hass, self._directory))
            return self.async_create_entry(data={})
        return self.async_show_form(
            step_id="confirm",
            data_schema=vol.Schema({}),
            description_placeholders={
                "directory": str(Path(self._directory) / TOOLKIT_APPS_REL),
                "files": ", ".join(self._files),
            },
        )


async def async_create_fix_flow(hass: HomeAssistant, issue_id: str, data: dict | None) -> RepairsFlow:
    if issue_id == CUSTOMIZED_ISSUE_ID and data:
        return OverwriteCustomizedFlow(data)
    return ConfirmRepairFlow()
