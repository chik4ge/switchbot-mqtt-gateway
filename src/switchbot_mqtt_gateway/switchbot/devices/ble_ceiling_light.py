from __future__ import annotations

from switchbot.const.light import DEFAULT_COLOR_TEMP
from switchbot.devices.ceiling_light import SwitchbotCeilingLight as PySwitchbotCeilingLight


class BleCeilingLight(PySwitchbotCeilingLight):
    """Ceiling Light BLE commands without the broken post-command status poll."""

    async def _send_power_command(self, command: str | None, is_on: bool) -> bool:
        self._check_function_support(command)
        if command is None:
            raise RuntimeError("ceiling_light_command_unavailable")
        result = await self._send_command(command)
        success = self._check_command_result(result, 0, {1})
        if self._sb_adv_data is not None:
            self._override_state({"isOn": is_on})
        self._fire_callbacks()
        return success

    async def turn_on(self) -> bool:
        """Turn the light on over BLE without querying malformed basic-info data."""
        return await self._send_power_command(self._turn_on_command, True)

    async def turn_off(self) -> bool:
        """Turn the light off over BLE without querying malformed basic-info data."""
        return await self._send_power_command(self._turn_off_command, False)

    async def set_brightness(self, brightness: int) -> bool:
        """Set brightness over BLE without a post-command status poll."""
        assert 0 <= brightness <= 100, "Brightness must be between 0 and 100"
        color_temp = self._state.get("cw", DEFAULT_COLOR_TEMP)
        hex_data = f"{brightness:02X}{color_temp:04X}"
        result = await self._send_command(self._set_brightness_command.format(hex_data))
        success = self._check_command_result(result, 0, {1})
        if self._sb_adv_data is not None:
            self._override_state({"brightness": brightness, "isOn": True})
        self._fire_callbacks()
        return success

    async def set_color_temp(self, brightness: int, color_temp: int) -> bool:
        """Set color temperature over BLE without a post-command status poll."""
        assert 0 <= brightness <= 100, "Brightness must be between 0 and 100"
        assert 2700 <= color_temp <= 6500, "Color Temp must be between 2700 and 6500"
        hex_data = f"{brightness:02X}{color_temp:04X}"
        result = await self._send_command(self._set_color_temp_command.format(hex_data))
        success = self._check_command_result(result, 0, {1})
        self._state["cw"] = color_temp
        if self._sb_adv_data is not None:
            self._override_state(
                {"brightness": brightness, "isOn": True, "cw": color_temp}
            )
        self._fire_callbacks()
        return success
