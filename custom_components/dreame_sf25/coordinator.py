"""Push-based coordinator for the Dreame SF25.

The SF25 pushes its state over MQTT, but only what changes: the run state, for
instance, is sent at transitions only. This coordinator:
  1. Logs in to DreameHome (to obtain uid + access_token)
  2. Opens an MQTT connection to the device's broker
  3. Reads every property once over HTTP each time that link comes up, so a
     transition missed while it was down does not leave a wrong state
  4. Updates HA entities whenever a `properties_changed` message arrives
  5. Renews the access token when the broker refuses it

It subclasses DataUpdateCoordinator with no polling interval; updates are pushed
via async_set_updated_data() from the MQTT callback thread.
"""
from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator

from .const import DOMAIN, PROPERTY_MAPPING
from .dreame_cloud import AuthenticationException, DreameCloudClient
from .mqtt_client import DreameMqttClient

_LOGGER = logging.getLogger(__name__)

# Reverse lookup: (siid, piid) -> property key
_REVERSE_MAPPING = {(v["siid"], v["piid"]): k for k, v in PROPERTY_MAPPING.items()}


class DreameSF25Coordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Holds the latest SF25 state, fed by MQTT push messages."""

    def __init__(
        self,
        hass: HomeAssistant,
        client: DreameCloudClient,
        device: dict,
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            name=f"{DOMAIN}_{device['did']}",
            update_interval=None,  # push-based; no polling
        )
        self._client = client
        self._device = device
        self._did = str(device["did"])
        self.device_name = (
            device.get("customName")
            or device.get("deviceInfo", {}).get("displayName")
            or "Dreame SF25"
        )
        self.model_id = device.get("model", "dreame.fwd.u2527")
        # Firmware build as the cloud reports it (e.g. "1.8.14_1005"). The device
        # itself only exposes the trailing build number over MIoT (1/4 -> "1005"),
        # and there is no OTA property at all, so the cloud record is the only
        # place the full version string exists.
        self.firmware_version = device.get("ver")
        self._mqtt: DreameMqttClient | None = None
        self._token_renewal: asyncio.Task | None = None
        # Whether the MQTT link is currently up. Entities expose this as their
        # availability: while the link is down we genuinely don't know the
        # device state, so entities should read 'unavailable' rather than show
        # a stale value as if it were live.
        self.mqtt_connected = False
        # Start with an empty state; values fill in as MQTT messages arrive.
        self.data = {}

    async def async_setup(self) -> None:
        """Start the MQTT connection."""
        uid = self._client.uid
        token = self._client.access_token
        bind_domain = self._device.get("bindDomain") or "10000.mt.eu.iot.dreame.tech:19973"

        if not uid or not token:
            raise RuntimeError("Missing uid/access_token after login")

        self._mqtt = DreameMqttClient(
            bind_domain=bind_domain,
            uid=uid,
            access_token=token,
            did=self._did,
            model=self.model_id,
            on_properties=self._handle_properties,
            on_connection_change=self._handle_connection_change,
            on_token_refused=self._handle_token_refused,
        )
        await self.hass.async_add_executor_job(self._mqtt.start)
        _LOGGER.info("SF25 MQTT coordinator started for %s", self.device_name)

    async def async_shutdown(self) -> None:
        """Stop the MQTT connection."""
        if self._mqtt:
            await self.hass.async_add_executor_job(self._mqtt.stop)
            self._mqtt = None

    # ------------------------------------------------------------------
    # MQTT callbacks (run in the paho network thread)
    # ------------------------------------------------------------------

    def _handle_properties(self, updates: list[tuple[int, int, Any]]) -> None:
        """Apply incoming property updates and notify HA (thread-safe)."""
        changes: dict[str, Any] = {}
        for siid, piid, value in updates:
            key = _REVERSE_MAPPING.get((siid, piid))
            if key:
                changes[key] = value
            else:
                _LOGGER.debug("Unmapped property siid=%s piid=%s value=%r", siid, piid, value)

        if changes:
            # Bounce onto the event loop thread.
            self.hass.loop.call_soon_threadsafe(self._async_apply_data, changes)

    @callback
    def _async_apply_data(self, changes: dict[str, Any]) -> None:
        # Merge here, on the loop, so that two updates in flight cannot drop
        # each other's values.
        self.async_set_updated_data({**self.data, **changes})

    async def _async_read_state(self) -> None:
        """Read every property once. Needs the device to be powered and awake."""
        try:
            result = await self.hass.async_add_executor_job(
                self._client.get_properties, self._did, list(PROPERTY_MAPPING.values())
            )
        except Exception as ex:  # noqa: BLE001 - pushes still work without it
            _LOGGER.warning("Could not read the initial state: %s", ex)
            return
        self._handle_properties(
            [(p["siid"], p["piid"], p["value"]) for p in result if p.get("code") == 0]
        )

    def _handle_connection_change(self, connected: bool) -> None:
        """Track MQTT link state (called from the paho network thread)."""
        _LOGGER.debug("MQTT connection changed: connected=%s", connected)
        # Bounce onto the event loop before touching HA state / listeners.
        self.hass.loop.call_soon_threadsafe(self._async_set_connected, connected)

    @callback
    def _async_set_connected(self, connected: bool) -> None:
        if self.mqtt_connected == connected:
            return
        self.mqtt_connected = connected
        # Re-evaluate entity availability without mutating self.data.
        self.async_update_listeners()
        if connected:
            self.hass.async_create_background_task(
                self._async_read_state(), f"{self.name}_read_state"
            )

    def _handle_token_refused(self) -> None:
        """Renew the token the broker refused (called from the paho network thread)."""
        self.hass.loop.call_soon_threadsafe(self._async_start_token_renewal)

    @callback
    def _async_start_token_renewal(self) -> None:
        # paho keeps retrying, and being refused, while a slow renewal runs.
        if self._token_renewal and not self._token_renewal.done():
            return
        self._token_renewal = self.hass.async_create_background_task(
            self._async_renew_token(), f"{self.name}_renew_token"
        )

    async def _async_renew_token(self) -> None:
        try:
            await self.hass.async_add_executor_job(self._client.refresh_token)
        except AuthenticationException:
            # The password changed. Trying again on every refusal would lock the
            # account, so reload: setup then stops on ConfigEntryAuthFailed.
            self.hass.config_entries.async_schedule_reload(self.config_entry.entry_id)
            return
        except Exception as ex:  # noqa: BLE001 - the next refusal tries again
            _LOGGER.warning("Could not renew the access token: %s", ex)
            return
        if self._mqtt:
            self._mqtt.update_token(self._client.access_token)
            _LOGGER.info("Access token renewed, MQTT reconnects with it")

    # ------------------------------------------------------------------
    # Control (best-effort, via DreameHome HTTP relay)
    # ------------------------------------------------------------------

    async def async_set_property(self, prop_key: str, value: Any) -> bool:
        """Attempt to set a property via the HTTP relay.

        NOTE: the device may reject this with error 80001 while asleep. Kept here
        for future control entities; sensor entities do not use it.
        """
        mapping = PROPERTY_MAPPING.get(prop_key)
        if not mapping:
            raise ValueError(f"Unknown property key: {prop_key}")
        return await self.hass.async_add_executor_job(
            self._client.set_property,
            self._did,
            mapping["siid"],
            mapping["piid"],
            value,
        )
