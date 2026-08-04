from __future__ import annotations

import asyncio
import logging
from collections.abc import Mapping
from typing import Any

from switchbot_mqtt_gateway.gateway.publisher import GatewayPublisher
from switchbot_mqtt_gateway.gateway.state import COMMAND_RESULT_CACHE_SIZE, GatewayState
from switchbot_mqtt_gateway.switchbot.devices.registry import build_device, profile_for_device
from switchbot_mqtt_gateway.switchbot.dispatcher import execute_command
from switchbot_mqtt_gateway.switchbot.openapi import SwitchBotOpenApi
from switchbot_mqtt_gateway.utils import log, utc_now

CLOUD_COMMAND_DEVICE_TYPES = frozenset({"Ceiling Light", "Strip Light"})


class CommandService:
    def __init__(
        self,
        state: GatewayState,
        publisher: GatewayPublisher,
        cloud_api: SwitchBotOpenApi | None = None,
    ) -> None:
        self.state = state
        self.publisher = publisher
        self.cloud_api = cloud_api

    async def handle(self, device_id: str, payload: Mapping[str, Any]) -> None:
        request_id = str(payload.get("request_id") or "")
        cache_key = (device_id, request_id)
        if request_id and cache_key in self.state.command_results:
            result = self.state.command_results[cache_key]
            self.state.command_results.move_to_end(cache_key)
            self.publisher.publish(
                f"devices/{device_id}/events/command_result",
                result,
            )
            return

        if request_id and cache_key in self.state.inflight_commands:
            result = await self.state.inflight_commands[cache_key]
            self.publisher.publish(f"devices/{device_id}/events/command_result", result)
            return

        command = dict(payload)
        if (
            command.get("action") == "set_color_temperature_light"
            and "brightness" not in command
        ):
            brightness = self.state.normalized_states.get(device_id, {}).get(
                "brightness_percent"
            )
            if brightness is not None:
                command["brightness_percent"] = brightness

        task = asyncio.create_task(self.execute(device_id, command))
        if request_id:
            self.state.inflight_commands[cache_key] = task
        try:
            result = await task
        finally:
            if request_id:
                self.state.inflight_commands.pop(cache_key, None)
        if request_id:
            self.state.command_results[cache_key] = result
            self.state.command_results.move_to_end(cache_key)
            while len(self.state.command_results) > COMMAND_RESULT_CACHE_SIZE:
                self.state.command_results.popitem(last=False)
        self.publisher.publish(f"devices/{device_id}/events/command_result", result)

    async def execute(self, device_id: str, payload: Mapping[str, Any]) -> dict[str, Any]:
        result: dict[str, Any] = {
            "request_id": payload.get("request_id"),
            "action": str(payload.get("action") or ""),
            "completed_at": utc_now(),
        }
        if device_id not in self.state.inventory:
            return {**result, "status": "failed", "error": "device_not_found"}

        device_info = self.state.inventory[device_id]
        profile = profile_for_device(device_info)
        if profile is None:
            return {**result, "status": "failed", "error": "unsupported_device_type"}
        try:
            if self._uses_cloud_commands(device_info):
                ok = await self.execute_cloud_command(device_id, device_info, payload)
                return {**result, "status": "succeeded" if ok is not False else "failed"}
            if (
                device_id not in self.state.ble_addresses
                or device_id not in self.state.ble_device_objects
            ):
                return {**result, "status": "failed", "error": "device_not_seen"}
            device = build_device(
                profile,
                self.state.ble_device_objects[device_id],
                device_info.get("deviceName"),
            )
            ok = await execute_command(profile, device, payload)
        except Exception as exc:
            return {**result, "status": "failed", "error": str(exc)}
        return {**result, "status": "succeeded" if ok is not False else "failed"}

    def _uses_cloud_commands(self, device_info: Mapping[str, Any]) -> bool:
        return (
            device_info.get("deviceType") in CLOUD_COMMAND_DEVICE_TYPES
            and self.cloud_api is not None
            and callable(getattr(self.cloud_api, "send_command", None))
        )

    async def execute_cloud_command(
        self,
        device_id: str,
        device_info: Mapping[str, Any],
        payload: Mapping[str, Any],
    ) -> bool:
        action = str(payload.get("action") or "")
        if action in {"set_power", "power"}:
            value = str(payload.get("value") or "").lower()
            if value not in {"on", "off"}:
                raise ValueError("invalid_power_value")
            await self._send_cloud_command(device_id, "turnOn" if value == "on" else "turnOff")
        elif action == "turn_on":
            await self._send_cloud_command(device_id, "turnOn")
        elif action == "turn_off":
            await self._send_cloud_command(device_id, "turnOff")
        elif action == "set_brightness":
            value = payload.get("value", payload.get("brightness"))
            if value is None:
                raise ValueError("missing_brightness")
            await self._send_cloud_command(device_id, "setBrightness", self._brightness_percent(value))
        elif action == "set_color_temperature":
            await self._send_cloud_command(
                device_id,
                "setColorTemperature",
                self._color_temperature(payload),
            )
        elif action == "set_light":
            await self._execute_cloud_set_light(device_id, payload)
        elif action == "set_color_temperature_light":
            await self._execute_cloud_set_color_temperature_light(device_id, payload)
        else:
            raise ValueError("unsupported_action")

        await self._publish_cloud_state(device_id, device_info)
        return True

    async def _execute_cloud_set_light(
        self, device_id: str, payload: Mapping[str, Any]
    ) -> None:
        state = str(payload.get("state") or "").lower()
        if state == "off":
            await self._send_cloud_command(device_id, "turnOff")
            return
        if state not in {"", "on"}:
            raise ValueError("invalid_power_value")
        await self._send_cloud_command(device_id, "turnOn")
        if "brightness" in payload:
            await self._send_cloud_command(
                device_id,
                "setBrightness",
                self._brightness_percent_from_ha(payload["brightness"]),
            )

    async def _execute_cloud_set_color_temperature_light(
        self, device_id: str, payload: Mapping[str, Any]
    ) -> None:
        state = str(payload.get("state") or "").lower()
        if state == "off":
            await self._send_cloud_command(device_id, "turnOff")
            return
        if state not in {"", "on"}:
            raise ValueError("invalid_power_value")
        if state == "on":
            await self._send_cloud_command(device_id, "turnOn")
        if "brightness" in payload:
            await self._send_cloud_command(
                device_id,
                "setBrightness",
                self._brightness_percent_from_ha(payload["brightness"]),
            )
        if payload.get("color_temperature_kelvin") is not None:
            await self._send_cloud_command(
                device_id,
                "setColorTemperature",
                self._color_temperature(payload),
            )

    async def _send_cloud_command(
        self, device_id: str, command: str, parameter: Any = "default"
    ) -> Any:
        if self.cloud_api is None:
            raise RuntimeError("cloud_api_unavailable")
        return await self.cloud_api.send_command(device_id, command, parameter)

    @staticmethod
    def _brightness_percent(value: Any) -> int:
        percent = int(value)
        if not 0 <= percent <= 100:
            raise ValueError("invalid_brightness")
        return max(1, percent)

    @classmethod
    def _brightness_percent_from_ha(cls, value: Any) -> int:
        brightness = int(value)
        if not 0 <= brightness <= 255:
            raise ValueError("invalid_brightness")
        return cls._brightness_percent(round(brightness * 100 / 255))

    @staticmethod
    def _color_temperature(payload: Mapping[str, Any]) -> int:
        value = payload.get("value", payload.get("color_temperature_kelvin"))
        if value is None:
            raise ValueError("missing_color_temperature")
        temperature = int(value)
        if not 2700 <= temperature <= 6500:
            raise ValueError("invalid_color_temperature")
        return temperature

    async def _publish_cloud_state(
        self, device_id: str, device_info: Mapping[str, Any]
    ) -> None:
        if self.cloud_api is None or not callable(getattr(self.cloud_api, "get_status", None)):
            return
        try:
            status = await self.cloud_api.get_status(device_id)
        except Exception as exc:
            log("cloud_state_refresh_failed", logging.WARNING, device_id=device_id, error=str(exc))
            return
        normalized = self._normalize_cloud_state(device_info, status)
        previous = self.state.latest_states.get(device_id, {})
        state_payload = {
            "device_id": device_id,
            "observed_at": utc_now(),
            "rssi_dbm": previous.get("rssi_dbm"),
            "normalized": normalized,
            "pyswitchbot": {"source": "switchbot_openapi", "status": dict(status)},
        }
        self.state.normalized_states[device_id] = normalized
        self.state.latest_states[device_id] = state_payload
        self.publisher.publish(f"devices/{device_id}/state", state_payload, retain=True)

    @staticmethod
    def _normalize_cloud_state(
        device_info: Mapping[str, Any], status: Mapping[str, Any]
    ) -> dict[str, Any]:
        device_type = str(device_info.get("deviceType") or "SwitchBot")
        model_name = "WoCeiling" if device_type == "Ceiling Light" else "WoStrip"
        normalized: dict[str, Any] = {
            "model": device_type,
            "model_name": model_name,
        }
        power = status.get("power")
        if power is not None:
            normalized["is_on"] = str(power).lower() == "on"
        if status.get("brightness") is not None:
            normalized["brightness_percent"] = int(status["brightness"])
        if status.get("colorTemperature") is not None:
            normalized["color_temperature_kelvin"] = int(status["colorTemperature"])
        if status.get("color") is not None:
            normalized["color"] = status["color"]
        return normalized
