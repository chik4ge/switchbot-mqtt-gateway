from __future__ import annotations

import logging
import time
from collections.abc import Mapping
from typing import Any

from bleak.backends.device import BLEDevice
from bleak.backends.scanner import AdvertisementData

from switchbot_mqtt_gateway.gateway.inventory import InventoryService
from switchbot_mqtt_gateway.gateway.publisher import GatewayPublisher
from switchbot_mqtt_gateway.gateway.state import GatewayState
from switchbot_mqtt_gateway.switchbot.ble import parse_switchbot_advertisement
from switchbot_mqtt_gateway.switchbot.devices.registry import profile_for_device
from switchbot_mqtt_gateway.switchbot.normalization import build_normalized_state
from switchbot_mqtt_gateway.utils import log, to_jsonable, utc_now


class BleService:
    def __init__(
        self,
        state: GatewayState,
        publisher: GatewayPublisher,
        inventory: InventoryService,
    ) -> None:
        self.state = state
        self.publisher = publisher
        self.inventory = inventory

    def on_advertisement(self, device: BLEDevice, advertisement: AdvertisementData) -> None:
        parsed = parse_switchbot_advertisement(device, advertisement)
        address = getattr(device, "address", "").replace(":", "").upper()
        if parsed:
            device_id = self.resolve_device_id(address, parsed)
        else:
            # pyswitchbot does not recognize every SwitchBot model. Keep the
            # raw advertisement so an inventory device is still forwarded.
            device_id = address if address in self.state.inventory else None
            parsed = self.raw_advertisement(device, advertisement)
        if not device_id or device_id not in self.state.inventory:
            return
        self.publish_state(device_id, parsed, device)

    @staticmethod
    def raw_advertisement(
        device: BLEDevice, advertisement: AdvertisementData
    ) -> dict[str, Any]:
        return to_jsonable(
            {
                "address": device.address,
                "data": {
                    "rawAdvData": advertisement.service_data,
                    "model": advertisement.local_name or device.name,
                    "data": {},
                },
                "rawAdvertisement": {
                    "local_name": advertisement.local_name,
                    "manufacturer_data": advertisement.manufacturer_data,
                    "service_data": advertisement.service_data,
                    "service_uuids": advertisement.service_uuids,
                    "tx_power": advertisement.tx_power,
                    "rssi": advertisement.rssi,
                },
                "rssi": advertisement.rssi,
                "active": bool(advertisement.service_data),
            }
        )

    def publish_state(
        self,
        device_id: str,
        parsed: Mapping[str, Any],
        device: BLEDevice | None,
    ) -> None:
        is_new_ble_device = device_id not in self.state.ble_devices
        self.state.ble_devices.add(device_id)
        address = parsed.get("address")
        if isinstance(address, str):
            self.state.ble_addresses[device_id] = address
        if device is not None:
            self.state.ble_device_objects[device_id] = device
        self.state.seen[device_id] = time.monotonic()
        device_info = self.state.inventory[device_id]
        if is_new_ble_device:
            self.inventory.publish_inventory()
            self.publisher.publish_device_info(device_id, device_info)
            self.publisher.publish_home_assistant_discovery(device_id, device_info)
        self.publisher.publish(f"devices/{device_id}/availability", "online", retain=True)
        rssi_dbm = getattr(device, "rssi", None) if device is not None else None
        normalized = build_normalized_state(
            profile_for_device(device_info),
            parsed,
            rssi_dbm,
        )
        if not self._should_publish_state(device_id, normalized):
            return
        self.state.normalized_states[device_id] = normalized
        state_payload = {
            "device_id": device_id,
            "observed_at": utc_now(),
            "rssi_dbm": rssi_dbm,
            "normalized": normalized,
            "pyswitchbot": parsed,
        }
        self.state.latest_states[device_id] = state_payload
        self.publisher.publish(f"devices/{device_id}/state", state_payload, retain=True)
        log("ble_device_seen", device_id=device_id)

    def _should_publish_state(self, device_id: str, normalized: Mapping[str, Any]) -> bool:
        pending = self.state.pending_power_states.get(device_id)
        if pending is None:
            return True

        now = time.monotonic()
        if now >= pending.expires_at:
            self.state.pending_power_states.pop(device_id, None)
            return True

        observed_is_on = normalized.get("is_on")
        if observed_is_on is None or observed_is_on == pending.expected_is_on:
            if observed_is_on == pending.expected_is_on:
                self.state.pending_power_states.pop(device_id, None)
            return True

        observed_sequence_number = normalized.get("sequence_number")
        if (
            pending.previous_sequence_number is not None
            and observed_sequence_number is not None
            and observed_sequence_number != pending.previous_sequence_number
        ):
            self.state.pending_power_states.pop(device_id, None)
            return True

        log(
            "ble_state_ignored_during_command_grace",
            logging.DEBUG,
            device_id=device_id,
            expected_is_on=pending.expected_is_on,
            observed_is_on=observed_is_on,
            observed_sequence_number=observed_sequence_number,
        )
        return False

    def resolve_device_id(self, address: str, parsed: Mapping[str, Any]) -> str | None:
        if address in self.state.inventory:
            return address
        for key in ("address", "device_id", "deviceId", "mac", "mac_address"):
            value = parsed.get(key)
            if isinstance(value, str) and value.replace(":", "").upper() in self.state.inventory:
                return value.replace(":", "").upper()
        return None
