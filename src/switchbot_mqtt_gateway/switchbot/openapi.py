from __future__ import annotations

import base64
import hashlib
import hmac
import time
import uuid
from collections.abc import Mapping
from typing import Any

import aiohttp

from switchbot_mqtt_gateway.settings import Settings

SWITCHBOT_API_BASE_URL = "https://api.switch-bot.com/v1.1"


class SwitchBotOpenApi:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    async def fetch_devices(self) -> dict[str, dict[str, Any]]:
        payload = await self._request("GET", "/devices")
        return self._devices_from_payload(payload)

    async def get_status(self, device_id: str) -> dict[str, Any]:
        payload = await self._request("GET", f"/devices/{device_id}/status")
        body = payload.get("body")
        return dict(body) if isinstance(body, Mapping) else {}

    async def send_command(
        self,
        device_id: str,
        command: str,
        parameter: Any = "default",
    ) -> dict[str, Any]:
        payload = await self._request(
            "POST",
            f"/devices/{device_id}/commands",
            {"command": command, "parameter": parameter, "commandType": "command"},
        )
        body = payload.get("body")
        return dict(body) if isinstance(body, Mapping) else {}

    async def _request(
        self,
        method: str,
        path: str,
        body: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        nonce = str(uuid.uuid4())
        timestamp = str(int(time.time() * 1000))
        message = f"{self.settings.switchbot_api_token}{timestamp}{nonce}".encode()
        secret = self.settings.switchbot_api_secret.encode()
        sign = base64.b64encode(hmac.new(secret, message, hashlib.sha256).digest()).decode()
        headers = {
            "Authorization": self.settings.switchbot_api_token,
            "sign": sign,
            "nonce": nonce,
            "t": timestamp,
        }
        async with aiohttp.ClientSession(headers=headers) as session:
            async with session.request(
                method,
                f"{SWITCHBOT_API_BASE_URL}{path}",
                json=body,
                timeout=30,
            ) as response:
                response.raise_for_status()
                payload = await response.json()
        if not isinstance(payload, dict) or payload.get("statusCode") != 100:
            status_code = payload.get("statusCode") if isinstance(payload, dict) else None
            message = payload.get("message") if isinstance(payload, dict) else None
            raise RuntimeError(
                "SwitchBot API request failed: "
                f"statusCode={status_code}, message={message or 'unknown error'}"
            )
        return payload

    @staticmethod
    def _devices_from_payload(payload: dict[str, Any]) -> dict[str, dict[str, Any]]:
        status_code = payload.get("statusCode")
        if status_code != 100:
            message = str(payload.get("message") or "unknown error")
            raise RuntimeError(
                f"SwitchBot API request failed: statusCode={status_code}, message={message}"
            )
        body = payload.get("body") or {}
        devices = [*body.get("deviceList", []), *body.get("infraredRemoteList", [])]
        return {device["deviceId"].upper(): device for device in devices if device.get("deviceId")}
