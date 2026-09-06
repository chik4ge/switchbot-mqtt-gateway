from __future__ import annotations

import asyncio
import time
from collections.abc import Mapping
from typing import Any

from switchbot_mqtt_gateway.gateway.publisher import GatewayPublisher
from switchbot_mqtt_gateway.gateway.state import (
    COMMAND_RESULT_CACHE_SIZE,
    GatewayState,
    PendingPowerState,
)
from switchbot_mqtt_gateway.switchbot.devices.registry import build_device, profile_for_device
from switchbot_mqtt_gateway.switchbot.dispatcher import execute_command
from switchbot_mqtt_gateway.utils import utc_now

OPTIMISTIC_LIGHT_DEVICE_TYPES = frozenset({"Ceiling Light", "Strip Light"})
OPTIMISTIC_LIGHT_STATE_GRACE_SECONDS = 5.0


class CommandService:
    def __init__(self, state: GatewayState, publisher: GatewayPublisher) -> None:
        self.state = state
        self.publisher = publisher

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
        if device_id not in self.state.ble_addresses or device_id not in self.state.ble_device_objects:
            return {**result, "status": "failed", "error": "device_not_seen"}

        device_info = self.state.inventory[device_id]
        profile = profile_for_device(device_info)
        if profile is None:
            return {**result, "status": "failed", "error": "unsupported_device_type"}
        try:
            device = build_device(
                profile,
                self.state.ble_device_objects[device_id],
                device_info.get("deviceName"),
            )
            ok = await execute_command(profile, device, payload)
        except Exception as exc:
            return {**result, "status": "failed", "error": str(exc)}
        if ok is not False and device_info.get("deviceType") in OPTIMISTIC_LIGHT_DEVICE_TYPES:
            self._publish_optimistic_light_state(device_id, payload)
        return {**result, "status": "succeeded" if ok is not False else "failed"}

    def _publish_optimistic_light_state(
        self, device_id: str, payload: Mapping[str, Any]
    ) -> None:
        normalized = dict(self.state.normalized_states.get(device_id, {}))
        action = str(payload.get("action") or "")
        expected_is_on = self._power_state_from_command(payload)
        if expected_is_on is not None:
            normalized["is_on"] = expected_is_on

        if action == "set_light" and "brightness" in payload:
            normalized["brightness_percent"] = self._ha_brightness_percent(payload["brightness"])
        elif action == "set_color_temperature_light" and "brightness" in payload:
            normalized["brightness_percent"] = self._ha_brightness_percent(payload["brightness"])
        elif action == "set_brightness" and payload.get("value") is not None:
            normalized["brightness_percent"] = max(0, min(100, int(payload["value"])))
        elif action == "set_color_temperature" and payload.get("brightness") is not None:
            normalized["brightness_percent"] = max(0, min(100, int(payload["brightness"])))

        if action in {"set_color_temperature", "set_color_temperature_light"}:
            color_temperature = payload.get(
                "value", payload.get("color_temperature_kelvin")
            )
            if color_temperature is not None:
                normalized["color_temperature_kelvin"] = int(color_temperature)

        previous = self.state.latest_states.get(device_id, {})
        if expected_is_on is not None:
            self.state.pending_power_states[device_id] = PendingPowerState(
                expected_is_on=expected_is_on,
                previous_sequence_number=self.state.normalized_states.get(device_id, {}).get(
                    "sequence_number"
                ),
                expires_at=time.monotonic() + OPTIMISTIC_LIGHT_STATE_GRACE_SECONDS,
            )
        state_payload = {
            "device_id": device_id,
            "observed_at": utc_now(),
            "rssi_dbm": previous.get("rssi_dbm"),
            "normalized": normalized,
            "pyswitchbot": previous.get("pyswitchbot", {}),
        }
        self.state.normalized_states[device_id] = normalized
        self.state.latest_states[device_id] = state_payload
        self.publisher.publish(f"devices/{device_id}/state", state_payload, retain=True)

    @staticmethod
    def _power_state_from_command(payload: Mapping[str, Any]) -> bool | None:
        action = str(payload.get("action") or "")
        if action in {"set_power", "power"}:
            value = str(payload.get("value") or "").lower()
            if value in {"on", "off"}:
                return value == "on"
            return None
        if action == "turn_on":
            return True
        if action == "turn_off":
            return False
        if action in {"set_light", "set_color_temperature_light"}:
            state = str(payload.get("state") or "").lower()
            if state in {"on", "off"}:
                return state == "on"
        return None

    @staticmethod
    def _ha_brightness_percent(value: Any) -> int:
        return max(0, min(100, round(int(value) * 100 / 255)))
