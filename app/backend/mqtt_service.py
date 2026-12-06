import asyncio
import json
import logging
from typing import Any, Callable, Coroutine, Optional

import paho.mqtt.client as mqtt_client

from app.backend.storage import ConfigManager

_LOGGER = logging.getLogger("SectorBridge")


class MqttHandler:
    """Manages MQTT connectivity, Home Assistant discovery, and thread-safe command dispatch."""

    def __init__(
        self,
        config: ConfigManager,
        on_force_update: Optional[Callable[[], None]] = None,
        on_arm_command: Optional[Callable[[str], Coroutine[Any, Any, None]]] = None,
        on_connected: Optional[Callable[[], None]] = None,
        on_error: Optional[Callable[[str], None]] = None,
    ):
        self.cfg = config
        self._on_force_update = on_force_update
        self._on_arm_command = on_arm_command
        self._on_connected = on_connected
        self._on_error = on_error
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._published_discovery_keys: set[str] = set()
        self.connected: bool = False
        self.client: mqtt_client.Client = self._create_client()

    def _create_client(self) -> mqtt_client.Client:
        if hasattr(mqtt_client, "CallbackAPIVersion"):
            client = mqtt_client.Client(mqtt_client.CallbackAPIVersion.VERSION2)
        else:
            client = mqtt_client.Client()
        client.on_connect = self.on_connect
        client.on_disconnect = self.on_disconnect
        client.on_message = self.on_message
        return client

    def bind_callbacks(
        self,
        loop: Optional[asyncio.AbstractEventLoop] = None,
        on_force_update: Optional[Callable[[], None]] = None,
        on_arm_command: Optional[Callable[[str], Coroutine[Any, Any, None]]] = None,
        on_connected: Optional[Callable[[], None]] = None,
        on_error: Optional[Callable[[str], None]] = None,
    ) -> None:
        if loop is not None:
            self._loop = loop
        if on_force_update is not None:
            self._on_force_update = on_force_update
        if on_arm_command is not None:
            self._on_arm_command = on_arm_command
        if on_connected is not None:
            self._on_connected = on_connected
        if on_error is not None:
            self._on_error = on_error

    def _base_topic(self) -> str:
        return (self.cfg.data.get("mqtt_prefix") or "sector").strip().strip("/") or "sector"

    def _discovery_prefix(self) -> str:
        return (self.cfg.data.get("discovery_prefix") or "homeassistant").strip().strip("/") or "homeassistant"

    def start(self, loop: Optional[asyncio.AbstractEventLoop] = None) -> None:
        if loop is not None:
            self._loop = loop

        broker = str(self.cfg.data.get("mqtt_broker") or "").strip()
        if not broker:
            _LOGGER.warning("MQTT broker is not configured; skipping MQTT connection.")
            return

        # Recreate a clean client so changed credentials/LWT never carry stale state
        self.client = self._create_client()
        self._published_discovery_keys.clear()
        self.connected = False

        try:
            port = int(self.cfg.data.get("mqtt_port", 1883))
            user = str(self.cfg.data.get("mqtt_username") or "").strip()
            pwd = str(self.cfg.data.get("mqtt_password") or "")
            if user:
                self.client.username_pw_set(user, pwd if pwd else None)

            base = self._base_topic()
            # Must set Last Will BEFORE connecting so broker registers it in CONNECT packet
            self.client.will_set(f"{base}/bridge/status", "offline", retain=True)
            self.client.reconnect_delay_set(min_delay=2, max_delay=60)

            _LOGGER.info(f"MQTT connecting asynchronously to {broker}:{port}...")
            self.client.connect_async(broker, port, 60)
            self.client.loop_start()
        except Exception as exc:
            msg = f"MQTT setup failed ({broker}): {exc}"
            _LOGGER.error(msg)
            if self._on_error:
                self._on_error(msg)

    def stop(self) -> None:
        try:
            base = self._base_topic()
            if self.connected:
                self.client.publish(f"{base}/bridge/status", "offline", retain=True)
            self.client.loop_stop()
            self.client.disconnect()
        except Exception as exc:
            _LOGGER.debug(f"MQTT stop cleanup notice: {exc}")
        finally:
            self.connected = False
            self._published_discovery_keys.clear()

    def on_connect(self, client: Any, userdata: Any, flags: Any, rc: Any, *args: Any) -> None:
        rc_val = getattr(rc, "value", rc)
        if rc_val == 0:
            self.connected = True
            self._published_discovery_keys.clear()
            _LOGGER.info("MQTT Connected!")
            base = self._base_topic()

            client.subscribe(f"{base}/+/set")
            client.subscribe(f"{base}/+/set_switch")
            client.subscribe(f"{base}/bridge/force_update")

            client.publish(f"{base}/bridge/status", "online", retain=True)
            self.publish_discovery(force=True)

            if self._on_connected:
                try:
                    self._on_connected()
                except Exception as exc:
                    _LOGGER.error(f"MQTT post-connect callback error: {exc}")
        else:
            self.connected = False
            msg = f"MQTT broker rejected connection (code={rc})."
            _LOGGER.error(msg)
            if self._on_error:
                self._on_error(msg)

    def on_disconnect(self, client: Any, userdata: Any, *args: Any) -> None:
        self.connected = False
        _LOGGER.debug("MQTT disconnected.")

    def _schedule_threadsafe_call(self, fn: Callable[[], None]) -> None:
        if self._loop and not self._loop.is_closed():
            self._loop.call_soon_threadsafe(fn)
        else:
            fn()

    def _schedule_threadsafe_coro(self, coro: Coroutine[Any, Any, None]) -> None:
        if not self._loop or self._loop.is_closed():
            coro.close()
            _LOGGER.error("Cannot dispatch MQTT command: asyncio event loop is not running.")
            return

        future = asyncio.run_coroutine_threadsafe(coro, self._loop)

        def _log_future_error(done_fut: Any) -> None:
            try:
                done_fut.result()
            except Exception as exc:
                _LOGGER.error(f"Error executing MQTT command coroutine: {exc}")

        future.add_done_callback(_log_future_error)

    def on_message(self, client: Any, userdata: Any, msg: Any) -> None:
        try:
            payload = msg.payload.decode("utf-8", errors="replace").strip().upper()
            topic = str(msg.topic)
            base = self._base_topic()
            _LOGGER.debug(f"MQTT Command Received: {payload} on {topic}")

            if topic == f"{base}/bridge/force_update":
                if payload == "UPDATE" and self._on_force_update:
                    _LOGGER.info("MQTT Command: Force Update")
                    self._schedule_threadsafe_call(self._on_force_update)
                return

            panel_id = str(self.cfg.data.get("panel_id") or "").strip()
            if not panel_id:
                return

            mode: Optional[str] = None
            if topic == f"{base}/{panel_id}/set":
                if payload == "ARM_AWAY":
                    mode = "Total"
                elif payload == "ARM_HOME":
                    mode = "Partial"
                elif payload == "DISARM":
                    mode = "Disarm"
            elif topic == f"{base}/{panel_id}/set_switch":
                if payload == "ON":
                    mode = "Total"
                elif payload == "OFF":
                    mode = "Disarm"
            else:
                _LOGGER.warning(f"Ignoring MQTT message for non-matching panel topic: {topic}")
                return

            if mode and self._on_arm_command:
                _LOGGER.info(f"Dispatching Sector Action from MQTT: {mode}")
                self._schedule_threadsafe_coro(self._on_arm_command(mode))
        except Exception as exc:
            _LOGGER.error(f"MQTT Message Error: {exc}")

    def publish_discovery(self, force: bool = False) -> None:
        p_id = str(self.cfg.data.get("panel_id") or "").strip()
        if not p_id:
            return

        panel_disc_key = f"panel:{p_id}"
        if not force and panel_disc_key in self._published_discovery_keys:
            return

        disc = self._discovery_prefix()
        base = self._base_topic()

        dev = {
            "identifiers": [f"sa_{p_id}"],
            "name": "Sector Alarm",
            "manufacturer": "Sector Alarm",
            "model": "Hub",
            "sw_version": "2.0",
        }

        p_alarm = {
            "name": "Sector Alarm Panel",
            "unique_id": f"sa_panel_{p_id}",
            "command_topic": f"{base}/{p_id}/set",
            "state_topic": f"{base}/{p_id}/state",
            "json_attributes_topic": f"{base}/{p_id}/attributes",
            "availability_topic": f"{base}/bridge/status",
            "code_arm_required": False,
            "code_disarm_required": False,
            "payload_disarm": "DISARM",
            "payload_arm_home": "ARM_HOME",
            "payload_arm_away": "ARM_AWAY",
            "device": dev,
        }
        self.client.publish(f"{disc}/alarm_control_panel/sa_{p_id}/config", json.dumps(p_alarm), retain=True)

        p_last_user = {
            "name": "Sector Alarm Last User",
            "unique_id": f"sa_panel_{p_id}_last_user",
            "state_topic": f"{base}/{p_id}/last_user",
            "json_attributes_topic": f"{base}/{p_id}/attributes",
            "availability_topic": f"{base}/bridge/status",
            "icon": "mdi:shield-account",
            "device": dev,
        }
        self.client.publish(f"{disc}/sensor/sa_{p_id}_last_user/config", json.dumps(p_last_user), retain=True)

        p_switch = {
            "name": "Sector Alarm Toggle",
            "unique_id": f"sa_switch_{p_id}",
            "command_topic": f"{base}/{p_id}/set_switch",
            "state_topic": f"{base}/{p_id}/state_switch",
            "availability_topic": f"{base}/bridge/status",
            "payload_on": "ON",
            "payload_off": "OFF",
            "icon": "mdi:shield-home",
            "device": dev,
        }
        self.client.publish(f"{disc}/switch/sa_{p_id}_switch/config", json.dumps(p_switch), retain=True)

        p_button = {
            "name": "Sector Alarm Force Update",
            "unique_id": f"sa_button_{p_id}_update",
            "command_topic": f"{base}/bridge/force_update",
            "availability_topic": f"{base}/bridge/status",
            "payload_press": "UPDATE",
            "icon": "mdi:update",
            "device": dev,
        }
        self.client.publish(f"{disc}/button/sa_{p_id}_update/config", json.dumps(p_button), retain=True)
        self._published_discovery_keys.add(panel_disc_key)

    def _publish_sensor_discovery(self, serial: str, clean: str, name: str, kind: str) -> None:
        disc_key = f"sensor:{clean}:{kind}"
        if disc_key in self._published_discovery_keys:
            return

        disc = self._discovery_prefix()
        base = self._base_topic()
        p_id = str(self.cfg.data.get("panel_id") or "").strip()
        dev = {
            "identifiers": [f"sa_dev_{serial}"],
            "name": name,
            "manufacturer": "Sector Alarm",
            "via_device": f"sa_{p_id}",
        }

        if kind in ("temp", "hum"):
            t_conf = {
                "temp": {"label": "Temp", "u": "°C", "c": "temperature", "t": "temperature"},
                "hum": {"label": "Hum", "u": "%", "c": "humidity", "t": "humidity"},
            }[kind]
            payload = {
                "name": f"{name} {t_conf['label']}",
                "unique_id": f"sa_{clean}_{kind}",
                "state_topic": f"{base}/sensor/{clean}/state",
                "availability_topic": f"{base}/bridge/status",
                "unit_of_measurement": t_conf["u"],
                "device_class": t_conf["c"],
                "value_template": f"{{{{ value_json.{t_conf['t']} }}}}",
                "device": dev,
            }
            self.client.publish(f"{disc}/sensor/sa_{clean}_{kind}/config", json.dumps(payload), retain=True)
        elif kind == "battery":
            payload = {
                "name": f"{name} Battery",
                "unique_id": f"sa_{clean}_battery",
                "state_topic": f"{base}/sensor/{clean}/state",
                "availability_topic": f"{base}/bridge/status",
                "device_class": "battery",
                "payload_on": "ON",
                "payload_off": "OFF",
                "value_template": "{{ 'ON' if value_json.low_battery else 'OFF' }}",
                "device": dev,
            }
            self.client.publish(
                f"{disc}/binary_sensor/sa_{clean}_battery/config",
                json.dumps(payload),
                retain=True,
            )

        self._published_discovery_keys.add(disc_key)

    def publish_sensors(self, sensors: list[dict[str, Any]]) -> None:
        """Publishes discovery (once per entity) and a single combined JSON state per sensor."""
        base = self._base_topic()
        for sensor in sensors:
            serial = str(sensor.get("serial") or "").strip()
            if not serial:
                continue
            clean = serial.replace(":", "")
            name = str(sensor.get("name") or "Unknown")

            state_payload: dict[str, Any] = {}
            if sensor.get("temperature") is not None:
                self._publish_sensor_discovery(serial, clean, name, "temp")
                state_payload["temperature"] = sensor["temperature"]

            if sensor.get("humidity") is not None:
                self._publish_sensor_discovery(serial, clean, name, "hum")
                state_payload["humidity"] = sensor["humidity"]

            if sensor.get("low_battery") is not None:
                self._publish_sensor_discovery(serial, clean, name, "battery")
                state_payload["low_battery"] = bool(sensor["low_battery"])

            if state_payload:
                self.client.publish(
                    f"{base}/sensor/{clean}/state",
                    json.dumps(state_payload),
                    retain=True,
                )

    def publish_sensor(self, serial: str, name: str, type_: str, val: Any) -> None:
        """Backwards-compatible single-sensor publish helper."""
        sensor_entry: dict[str, Any] = {"serial": serial, "name": name}
        if type_ == "temp":
            sensor_entry["temperature"] = val
        elif type_ == "hum":
            sensor_entry["humidity"] = val
        self.publish_sensors([sensor_entry])

    def publish_state(
        self,
        state: str,
        changed_by: str = "",
        channel: str = "",
        event_time: str = "",
    ) -> None:
        p_id = str(self.cfg.data.get("panel_id") or "").strip()
        if not p_id:
            return
        base = self._base_topic()

        ha_state = "disarmed"
        if state == "armed":
            ha_state = "armed_away"
        elif state == "partialarmed":
            ha_state = "armed_home"

        self.client.publish(f"{base}/{p_id}/state", ha_state, retain=True)

        sw_state = "ON" if state in ("armed", "partialarmed") else "OFF"
        self.client.publish(f"{base}/{p_id}/state_switch", sw_state, retain=True)

        attrs = {
            "changed_by": changed_by or None,
            "channel": channel or None,
            "event_time": event_time or None,
            "raw_state": state,
        }
        self.client.publish(f"{base}/{p_id}/attributes", json.dumps(attrs), retain=True)
        self.client.publish(
            f"{base}/{p_id}/last_user",
            changed_by if changed_by else "Unknown",
            retain=True,
        )
        _LOGGER.debug(
            f"Published State: Panel={ha_state}, Switch={sw_state}, User={changed_by or 'Unknown'}"
        )
