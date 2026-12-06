import asyncio
import datetime
import logging
import time
from typing import Any, Optional

from app.backend.mqtt_service import MqttHandler
from app.backend.sector_client import RateLimitedError, SectorAlarmAPI, UnauthorizedError
from app.backend.storage import ConfigManager, StateManager

_LOGGER = logging.getLogger("SectorBridge")


def extract_alarm_status(
    logs: Any,
    panel_status: Optional[dict[str, Any]] = None,
    fallback: str = "Unknown",
) -> str:
    """
    Determines alarm state ("armed", "partialarmed", "disarmed") safely:
    1. Scans log entries in chronological reverse order for the latest arm/disarm event
       (case-insensitive, ignoring unrelated lock/plug/system log events).
    2. Falls back to GetPanelStatus fields ("Status" / "ArmedStatus") if available.
    3. Otherwise preserves the previous known status instead of falsely reporting "disarmed".
    """
    if isinstance(logs, list):
        for entry in logs:
            if not isinstance(entry, dict):
                continue
            ev = str(entry.get("EventType") or entry.get("eventType") or "").strip().lower()
            if not ev:
                continue
            if "disarm" in ev:
                return "disarmed"
            if "partial" in ev:
                return "partialarmed"
            if "arm" in ev:
                return "armed"

    if isinstance(panel_status, dict):
        raw_status = panel_status.get("Status", panel_status.get("ArmedStatus"))
        if raw_status in (1, "1") or str(raw_status).strip().lower() == "disarmed":
            return "disarmed"
        if raw_status in (2, "2") or "partial" in str(raw_status).strip().lower():
            return "partialarmed"
        if raw_status in (3, "3") or str(raw_status).strip().lower() in ("armed", "total"):
            return "armed"

    return fallback


def _extract_component_list(data: Any) -> list[dict[str, Any]]:
    components: list[dict[str, Any]] = []
    if not data:
        return components

    if isinstance(data, list):
        return [item for item in data if isinstance(item, dict)]

    if isinstance(data, dict):
        for sec in data.get("Sections", []):
            if isinstance(sec, dict):
                for place in sec.get("Places", []):
                    if isinstance(place, dict):
                        for comp in place.get("Components", []):
                            if isinstance(comp, dict):
                                components.append(comp)
        for fallback_key in ("Temperatures", "Humidity", "Components", "components"):
            fallback_items = data.get(fallback_key)
            if isinstance(fallback_items, list):
                for comp in fallback_items:
                    if isinstance(comp, dict):
                        components.append(comp)
    return components


def parse_sensors(temps_data: Any, hums_data: Any) -> list[dict[str, Any]]:
    """Normalizes temperature, humidity, and battery readings into one record per sensor serial."""
    sensors: dict[str, dict[str, Any]] = {}

    def _ingest(raw_payload: Any, field_key: str, out_key: str) -> None:
        for comp in _extract_component_list(raw_payload):
            if field_key not in comp:
                continue
            serial = str(comp.get("SerialNo") or comp.get("Id") or "").strip()
            if not serial:
                continue
            label = str(comp.get("Label") or "Unknown").strip() or "Unknown"
            if serial not in sensors:
                sensors[serial] = {
                    "name": label,
                    "serial": serial,
                    "raw": {},
                }
            sensors[serial][out_key] = comp[field_key]
            sensors[serial]["raw"].update(comp)

            low_bat = comp.get("LowBattery")
            if low_bat is None:
                low_bat = comp.get("BatteryLow")
            if low_bat is not None:
                sensors[serial]["low_battery"] = bool(low_bat)

    _ingest(temps_data, "Temperature", "temperature")
    _ingest(hums_data, "Humidity", "humidity")
    return list(sensors.values())


class BridgeController:
    """Coordinates the Sector Alarm polling loop, state persistence, and MQTT updates."""

    def __init__(self, config: ConfigManager, state_mgr: StateManager, mqtt: MqttHandler):
        self.cfg = config
        self.state_mgr = state_mgr
        self.mqtt = mqtt

        self.system_state: str = "STARTING"
        self.sector_api: Optional[SectorAlarmAPI] = None
        self.wakeup_event = asyncio.Event()
        self._api_lock = asyncio.Lock()
        self._poll_task: Optional[asyncio.Task[None]] = None
        self._running = False
        self._manual_force_requested = False

    @property
    def latest_data(self) -> dict[str, Any]:
        return self.state_mgr.data["latest_data"]

    def record_error(self, message: str) -> None:
        self.state_mgr.data["last_error"] = {
            "id": int(time.time() * 1000),
            "message": message,
        }
        self.state_mgr.save()

    def clear_error(self) -> None:
        if self.state_mgr.data.get("last_error") is not None:
            self.state_mgr.data["last_error"] = None
            self.state_mgr.save()

    def republish_cached_state(self) -> None:
        """Called when MQTT connects so Home Assistant receives current cached state immediately."""
        status = self.latest_data.get("status")
        if status and status != "Unknown":
            self.mqtt.publish_state(status)
        sensors = self.latest_data.get("sensors")
        if isinstance(sensors, list) and sensors:
            self.mqtt.publish_sensors(sensors)

    async def start(self) -> None:
        if not self.cfg.filepath.exists():
            self.cfg.save()
        loop = asyncio.get_running_loop()
        self._running = True
        self.mqtt.bind_callbacks(
            loop=loop,
            on_force_update=self.request_force_update,
            on_arm_command=self.handle_arm_command,
            on_connected=self.republish_cached_state,
            on_error=self.record_error,
        )
        self.mqtt.start(loop=loop)
        self._poll_task = asyncio.create_task(self.poll_loop(), name="sector-poll-loop")

    async def stop(self) -> None:
        self._running = False
        self.wakeup_event.set()
        if self._poll_task and not self._poll_task.done():
            self._poll_task.cancel()
            try:
                await self._poll_task
            except asyncio.CancelledError:
                pass
        self.mqtt.stop()
        async with self._api_lock:
            if self.sector_api:
                await self.sector_api.close()
                self.sector_api = None

    def request_force_update(self) -> None:
        self._manual_force_requested = True
        self.wakeup_event.set()

    def reset_wait(self) -> None:
        self.state_mgr.data["backoff_multiplier"] = 1
        self.latest_data["next_retry"] = None
        self.state_mgr.save()
        self._manual_force_requested = True
        self.wakeup_event.set()

    def override_status(self, status: str) -> bool:
        if status not in ("armed", "partialarmed", "disarmed"):
            return False
        _LOGGER.info(f"Manual override of alarm status to: {status}")
        self.latest_data["status"] = status
        self.latest_data["last_update"] = int(time.time() * 1000)
        self.state_mgr.save()
        self.mqtt.publish_state(status)
        return True

    def _ensure_api_locked(self) -> SectorAlarmAPI:
        if self.sector_api is None:
            self.sector_api = SectorAlarmAPI(
                self.cfg.data.get("email", ""),
                self.cfg.data.get("password", ""),
                self.cfg.data.get("panel_id", ""),
                self.cfg.data.get("token") or None,
            )
        return self.sector_api

    async def handle_arm_command(self, mode: str) -> None:
        panel_code = str(self.cfg.data.get("panel_code") or "").strip()
        if not panel_code:
            msg = f"Cannot execute '{mode}': Panel Code is not configured in Settings."
            _LOGGER.warning(msg)
            self.record_error(msg)
            return

        async with self._api_lock:
            api = self._ensure_api_locked()
            try:
                if not api.access_token:
                    login_res = await api.login(force=False)
                    if login_res != "SUCCESS":
                        self.record_error(f"Cannot arm/disarm ({mode}): login returned {login_res}.")
                        return

                ok = await api.arm_system(panel_code, mode)
                if not ok:
                    self.record_error(f"Sector Alarm rejected '{mode}' command.")
                    return

                optimistic_map = {"Total": "armed", "Partial": "partialarmed", "Disarm": "disarmed"}
                new_status = optimistic_map.get(mode)
                if new_status:
                    self.latest_data["status"] = new_status
                    self.latest_data["last_update"] = int(time.time() * 1000)
                    self.state_mgr.save()
                    self.mqtt.publish_state(new_status)

                self.wakeup_event.set()
            except RateLimitedError:
                self.system_state = "RATE_LIMITED"
                self.record_error(f"Rate-limited while attempting to execute '{mode}'.")
            except UnauthorizedError:
                self.cfg.clear_secret("token")
                self.cfg.save()
                self.record_error(f"Token expired while attempting '{mode}'; triggering re-authentication.")
                self.wakeup_event.set()
            except Exception as exc:
                _LOGGER.error(f"Arm/Disarm command error ({mode}): {exc}")
                self.record_error(f"Arm/Disarm error: {exc}")

    async def trigger_2fa(self) -> str:
        if not self.cfg.data.get("email") or not self.cfg.data.get("password") or not self.cfg.data.get("panel_id"):
            msg = "Please save Email, Password, and Panel ID in Settings before triggering 2FA."
            self.record_error(msg)
            return "CONFIG_REQUIRED"

        async with self._api_lock:
            api = self._ensure_api_locked()
            res = await api.login(force=True)
            _LOGGER.debug(f"Manual 2FA Trigger Result: {res}")

            if res == "2FA_REQUIRED":
                self.system_state = "WAITING_2FA"
                self.latest_data["next_retry"] = None
                self.state_mgr.save()
            elif res == "SUCCESS":
                self.system_state = "CONNECTED"
                self.cfg.data["token"] = api.access_token or ""
                self.cfg.save()
                self.clear_error()
                self.mqtt.publish_discovery(force=True)
                self.wakeup_event.set()
            elif res == "RATE_LIMITED":
                self.system_state = "RATE_LIMITED"
                self.record_error("Sector Alarm rate-limited the manual login attempt (HTTP 429).")
                self.wakeup_event.set()
            else:
                self.system_state = "ERROR"
                self.record_error(api.last_error or "Manual login / 2FA trigger failed.")

            return res

    async def submit_2fa(self, code: str) -> bool:
        async with self._api_lock:
            api = self._ensure_api_locked()
            success = await api.validate_2fa(code)
            if success:
                self.system_state = "CONNECTED"
                self.cfg.data["token"] = api.access_token or ""
                self.cfg.save()
                self.clear_error()
                self.mqtt.publish_discovery(force=True)
                self._manual_force_requested = True
                self.wakeup_event.set()
                return True

            self.record_error(api.last_error or "Invalid or expired 2FA code.")
            return False

    async def apply_config_update(self, sector_changed: bool, mqtt_changed: bool) -> None:
        if mqtt_changed:
            _LOGGER.info("MQTT settings changed; restarting MQTT client...")
            self.mqtt.stop()
            self.mqtt.start(loop=asyncio.get_running_loop())

        if sector_changed:
            _LOGGER.info("Sector Alarm credentials changed; resetting API session...")
            async with self._api_lock:
                if self.sector_api:
                    await self.sector_api.close()
                    self.sector_api = None
                self.system_state = "STARTING"
                self.state_mgr.data["backoff_multiplier"] = 1
                self.latest_data["next_retry"] = None
                self.state_mgr.save()

        self.wakeup_event.set()

    def _increment_poll_counters(self) -> None:
        now_dt = datetime.datetime.now()
        current_hour_str = now_dt.strftime("%Y-%m-%d %H")
        current_day_str = now_dt.strftime("%Y-%m-%d")

        if self.state_mgr.data.get("current_hour") != current_hour_str:
            self.state_mgr.data["current_hour"] = current_hour_str
            self.state_mgr.data["polls_hour"] = 0
        if self.state_mgr.data.get("current_day") != current_day_str:
            self.state_mgr.data["current_day"] = current_day_str
            self.state_mgr.data["polls_day"] = 0

        self.state_mgr.data["polls_hour"] = int(self.state_mgr.data.get("polls_hour", 0)) + 1
        self.state_mgr.data["polls_day"] = int(self.state_mgr.data.get("polls_day", 0)) + 1
        self.state_mgr.data["last_poll_try"] = int(time.time() * 1000)

    async def _wait_or_wakeup(self, timeout_seconds: Optional[float]) -> None:
        try:
            if timeout_seconds is None:
                await self.wakeup_event.wait()
            else:
                await asyncio.wait_for(self.wakeup_event.wait(), timeout=max(0.1, timeout_seconds))
        except asyncio.TimeoutError:
            pass
        finally:
            self.wakeup_event.clear()

    async def _run_single_poll(self) -> str:
        """Executes one authenticated poll cycle under _api_lock. Returns resulting system_state."""
        async with self._api_lock:
            api = self._ensure_api_locked()
            if self._manual_force_requested:
                api.reset_endpoint_cache()
                self._manual_force_requested = False

            self._increment_poll_counters()
            self.latest_data["next_retry"] = None
            self.state_mgr.save()

            # 1. Authenticate only if we do not already hold an access token
            if not api.access_token:
                login_res = await api.login(force=False)
                if login_res == "SUCCESS":
                    self.cfg.data["token"] = api.access_token or ""
                    self.cfg.save()
                    self.mqtt.publish_discovery()
                elif login_res == "2FA_REQUIRED":
                    _LOGGER.warning("Polling paused: 2FA verification required.")
                    return "WAITING_2FA"
                elif login_res == "RATE_LIMITED":
                    self.record_error("Sector Alarm API rate limit reached during login.")
                    return "RATE_LIMITED"
                else:
                    self.record_error(api.last_error or "Failed to log in to Sector Alarm.")
                    return "ERROR"

            # 2. Fetch logs (re-authenticating once on HTTP 401/403 token expiry)
            try:
                try:
                    logs = await api.get_logs()
                except UnauthorizedError:
                    _LOGGER.info("Stored token expired; re-authenticating...")
                    self.cfg.clear_secret("token")
                    login_res = await api.login(force=True)
                    if login_res == "SUCCESS":
                        self.cfg.data["token"] = api.access_token or ""
                        self.cfg.save()
                        logs = await api.get_logs()
                    elif login_res == "2FA_REQUIRED":
                        self.cfg.save()
                        return "WAITING_2FA"
                    elif login_res == "RATE_LIMITED":
                        self.cfg.save()
                        self.record_error("Rate-limited while refreshing expired token.")
                        return "RATE_LIMITED"
                    else:
                        self.cfg.save()
                        self.record_error(api.last_error or "Re-authentication failed.")
                        return "ERROR"

                if logs is not None:
                    prev_status = str(self.latest_data.get("status") or "Unknown")
                    panel_status = api.last_panel_status
                    if isinstance(logs, list):
                        status = extract_alarm_status(logs, panel_status=panel_status, fallback=prev_status)
                        if status == "Unknown":
                            # No arm/disarm events in recent logs; query GetPanelStatus once as fallback
                            panel_status = await api.get_panel_status()
                            status = extract_alarm_status(logs, panel_status=panel_status, fallback="disarmed")
                    else:
                        status = prev_status

                    self.latest_data["status"] = status
                    self.latest_data["raw_logs"] = logs
                    self.mqtt.publish_discovery()
                    self.mqtt.publish_state(status)

                # 3. Fetch temperature & humidity sensors (short-circuiting immediately on 429)
                temps = await api.get_temperatures()
                hums = await api.get_humidity()

                if temps is not None:
                    self.latest_data["raw_temps"] = temps
                if hums is not None:
                    self.latest_data["raw_hums"] = hums

                if temps is not None or hums is not None:
                    parsed_sensors = parse_sensors(
                        temps if temps is not None else self.latest_data.get("raw_temps"),
                        hums if hums is not None else self.latest_data.get("raw_hums"),
                    )
                    self.latest_data["sensors"] = parsed_sensors
                    self.mqtt.publish_sensors(parsed_sensors)

                if logs is None and temps is None and hums is None:
                    self.record_error(api.last_error or "All Sector Alarm data requests failed.")
                    return "ERROR"

                self.latest_data["last_update"] = int(time.time() * 1000)
                self.state_mgr.data["backoff_multiplier"] = 1
                self.clear_error()
                self.state_mgr.save()
                return "CONNECTED"

            except RateLimitedError:
                self.record_error("Sector Alarm API rate limit reached (HTTP 429).")
                return "RATE_LIMITED"
            except Exception as exc:
                _LOGGER.error(f"Unexpected poll error: {exc}")
                self.record_error(f"Polling error: {exc}")
                return "ERROR"

    async def poll_loop(self) -> None:
        first_run = True

        while self._running:
            try:
                # 1. Pause cleanly without busy-polling when credentials are missing
                if not self.cfg.data.get("email") or not self.cfg.data.get("panel_id"):
                    if self.system_state != "CONFIG_REQUIRED":
                        self.system_state = "CONFIG_REQUIRED"
                        self.latest_data["next_retry"] = None
                        self.state_mgr.save()
                    await self._wait_or_wakeup(None)
                    continue

                # 2. Pause cleanly when waiting for user 2FA input (never reload-loop or inflate poll counters)
                if self.system_state == "WAITING_2FA" and not self._manual_force_requested:
                    if self.latest_data.get("next_retry") is not None:
                        self.latest_data["next_retry"] = None
                        self.state_mgr.save()
                    await self._wait_or_wakeup(None)
                    continue

                # 3. On startup, honor persisted rate-limit wait window if still in the future
                if first_run:
                    first_run = False
                    now_ms = int(time.time() * 1000)
                    next_retry_ms = self.latest_data.get("next_retry")
                    if isinstance(next_retry_ms, (int, float)) and next_retry_ms > now_ms and not self._manual_force_requested:
                        self.system_state = "RATE_LIMITED"
                        remaining_s = (next_retry_ms - now_ms) / 1000.0
                        _LOGGER.info(f"Resuming persisted wait window ({remaining_s:.1f}s remaining).")
                        await self._wait_or_wakeup(remaining_s)
                        if not self._running:
                            break

                prev_state = self.system_state
                self.system_state = await self._run_single_poll()

                if self.system_state == "WAITING_2FA":
                    self.latest_data["next_retry"] = None
                    self.state_mgr.save()
                    continue

                interval = max(10, int(self.cfg.data.get("poll_interval", 60)))

                if self.system_state == "CONNECTED":
                    sleep_time = float(interval)
                elif self.system_state == "RATE_LIMITED":
                    # Only capture estimated_rate_limit on transition into RATE_LIMITED
                    if prev_state != "RATE_LIMITED" and int(self.state_mgr.data.get("polls_hour", 0)) > 1:
                        self.state_mgr.data["estimated_rate_limit"] = self.state_mgr.data["polls_hour"]

                    strategy = self.cfg.data.get("rate_limit_strategy", "wait_next_hour")
                    if strategy == "wait_next_hour":
                        now_s = time.time()
                        sleep_time = 3600.0 - (now_s % 3600.0) + 60.0
                        _LOGGER.info(f"Rate limited by API; waiting until next hour ({sleep_time:.0f}s).")
                    else:
                        mult = max(1, int(self.state_mgr.data.get("backoff_multiplier", 1)))
                        sleep_time = float(interval * mult)
                        _LOGGER.info(f"Rate limited by API; waiting {sleep_time:.0f}s (multiplier: {mult}).")
                        self.state_mgr.data["backoff_multiplier"] = min(mult * 2, 60)
                else:
                    # ERROR state: back off instead of hammering login every 5 seconds
                    mult = max(1, int(self.state_mgr.data.get("backoff_multiplier", 1)))
                    sleep_time = float(min(max(30, interval) * mult, 900))
                    self.state_mgr.data["backoff_multiplier"] = min(mult * 2, 30)
                    _LOGGER.warning(f"Bridge in {self.system_state} state; retrying in {sleep_time:.0f}s.")

                # Persist next_retry BEFORE sleeping so container restarts preserve the wait window
                self.latest_data["next_retry"] = int(time.time() * 1000) + int(sleep_time * 1000)
                self.state_mgr.save()

                await self._wait_or_wakeup(sleep_time)

            except asyncio.CancelledError:
                _LOGGER.info("Background polling loop cancelled cleanly.")
                break
            except Exception as exc:
                _LOGGER.error(f"Unhandled error in poll_loop: {exc}")
                await self._wait_or_wakeup(15.0)
