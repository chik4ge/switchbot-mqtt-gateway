from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from bleak.backends.device import BLEDevice
from bleak.backends.scanner import AdvertisementData

from switchbot_mqtt_gateway.gateway import Gateway


UUID = "0000fd3d-0000-1000-8000-00805f9b34fb"
DEVICE_ID = "B0E9FE50553F"


class FakeApi:
    def __init__(self, devices: dict[str, dict[str, Any]]) -> None:
        self.devices = devices

    async def fetch_devices(self) -> dict[str, dict[str, Any]]:
        return self.devices


class RecordingMqtt:
    def __init__(self) -> None:
        self.published: list[tuple[str, Any, bool]] = []

    def publish(self, topic: str, payload: Any, retain: bool = False) -> None:
        self.published.append((topic, payload, retain))

    def publish_raw(self, topic: str, payload: Any, retain: bool = False) -> None:
        self.published.append((topic, payload, retain))


def gateway_with_inventory() -> tuple[Gateway, RecordingMqtt]:
    settings = SimpleNamespace(
        device_offline_after_seconds=300,
        discovery_prefix="homeassistant",
        inventory_refresh_seconds=3600,
        topic_prefix="switchbot",
    )
    gateway = Gateway(
        settings,
        api=FakeApi(
            {
                DEVICE_ID: {
                    "deviceId": DEVICE_ID,
                    "deviceName": "WoKTPB",
                    "deviceType": "Vacuum",
                }
            }
        ),
    )  # type: ignore[arg-type]
    mqtt = RecordingMqtt()
    gateway.mqtt = mqtt  # type: ignore[assignment]
    gateway.inventory = gateway.api.devices  # type: ignore[attr-defined]
    return gateway, mqtt


def target_advertisement() -> AdvertisementData:
    return AdvertisementData(
        local_name="WoKTPB",
        manufacturer_data={2409: bytes([176, 233, 254, 80, 85, 63, 226, 226])},
        service_data={UUID: bytes([41, 0, 100, 226])},
        service_uuids=[UUID],
        tx_power=None,
        rssi=-61,
        platform_data=(),
    )


def test_unparsed_advertisement_is_published_as_raw_data() -> None:
    gateway, mqtt = gateway_with_inventory()
    device = BLEDevice("B0:E9:FE:50:55:3F", "WoKTPB", {})

    gateway.on_advertisement(device, target_advertisement())

    state_messages = [
        payload
        for topic, payload, _ in mqtt.published
        if topic == f"devices/{DEVICE_ID}/state"
    ]
    assert len(state_messages) == 1
    payload = state_messages[0]
    assert payload["device_id"] == DEVICE_ID
    assert payload["pyswitchbot"]["address"] == "B0:E9:FE:50:55:3F"
    assert payload["pyswitchbot"]["data"]["rawAdvData"][UUID] == "290064e2"
    assert payload["pyswitchbot"]["rawAdvertisement"]["service_data"][UUID] == "290064e2"
    assert DEVICE_ID in gateway.state.ble_devices


def test_unparsed_advertisement_still_requires_inventory_membership() -> None:
    gateway, mqtt = gateway_with_inventory()
    device = BLEDevice("AA:BB:CC:DD:EE:FF", "Unknown", {})

    gateway.on_advertisement(device, target_advertisement())

    assert not any(
        topic == "devices/AABBCCDDEEFF/state" for topic, _, _ in mqtt.published
    )
    assert "AABBCCDDEEFF" not in gateway.state.ble_devices
