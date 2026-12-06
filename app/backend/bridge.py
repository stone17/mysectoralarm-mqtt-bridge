import asyncio
import datetime
import logging
import time
from typing import Any, Optional

from app.backend.mqtt_service import MqttHandler
from app.backend.sector_client import RateLimitedError, SectorAlarmAPI, UnauthorizedError
from app.backend.storage import ConfigManager, StateManager

_LOGGER = logging.getLogger("SectorBridge")


def extract_alarm_details(
    logs: Any,
    panel_status: Optional[dict[str, Any]] = None,
    fallback_status: str = "Unknown",
    fallback_details: Optional[dict[str, str]] = None,
) -> dict[str, str]:
    """
    Determines alarm state ("armed", "partialarmed", "disarmed") and who triggered it:
    1. Scans log entries in reverse-chronological order for the latest arm/disarm event,
       extracting User, Channel (App/Keypad/Tag), and Time.
    2. Falls back to GetPanelStatus fields ("Status" / "ArmedStatus") if available.
    3. Otherwise preserves the previous known status and details.
    """
    prev = fallback_details or {}
    if isinstance(logs, list):
        for entry in logs:
            if not isinstance(entry, dict):
                continue
            ev = str(
                entry.get("EventType")
                or entry.get("eventType")
                or entry.get("Message")
                or ""
            ).strip().lower()
            if not ev:
                continue

            matched_status: Optional[str] = None
            if "disarm" in ev:
                matched_status = "disarmed"
            elif "partial" in ev:
                matched_status = "partialarmed"
            elif "arm" in ev:
                matched_status = "armed"

            if matched_status:
                user = str(
                    entry.get("User")
                    or entry.get("UserName")
                    or entry.get("user")
                    or entry.get("userName")
                    or ""
                ).strip()
                channel = str(
                    entry.get("Channel")
                    or entry.get("channel")
                    or entry.get("AccessMethod")
                    or ""
                ).strip()
                ev_time = str(
                    entry.get("Time")
                    or entry.get("time")
                    or entry.get("Timestamp")
                    or ""
                ).strip()
                return {
                    "status": matched_status,
                    "changed_by": user,
                    "channel": channel,
                    "event_time": ev_time,
                }

    if isinstance(panel_status, dict):
        raw_status = panel_status.get("Status", panel_status.get("ArmedStatus"))
        resolved: Optional[str] = None
        if raw_status in (1, "1") or str(raw_status).strip().lower() == "disarmed":
            resolved = "disarmed"
        elif raw_status in (2, "2") or "partial" in str(raw_status).strip().lower():
            resolved = "partialarmed"
        elif raw_status in (3, "3") or str(raw_status).strip().lower() in ("armed", "total"):
            resolved = "armed"

        if resolved:
            if resolved == fallback_status:
                return {
                    "status": resolved,
                    "changed_by": prev.get("changed_by", ""),
                    "channel": prev.get("channel", ""),
                    "event_time": prev.get("event_time", ""),
                }
            return {"status": resolved, "changed_by": "", "channel": "", "event_time": ""}

    return {
        "status": fallback_status,
        "changed_by": prev.get("changed_by", ""),
        "channel": prev.get("channel", ""),
        "event_time": prev.get("event_time", ""),
    }


def extract_alarm_status(
    logs: Any,
    panel_status: Optional[dict[str, Any]] = None,
    fallback: str = "Unknown",
) -> str:
    """Backwards-compatible helper returning only the normalized alarm status string."""
    return extract_alarm_details(logs, panel_status=panel_status, fallback_status=fallback)["status"]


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
            self.mqtt.publish_state(
                status,
                changed_by=str(self.latest_data.get("changed_by") or ""),
                channel=str(self.latest_data.get("changed_channel") or ""),
                event_time=str(self.latest_data.get("changed_time") or ""),
            )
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

    def reset_rate_limit(self) -> None:
        """Clears recorded hourly and daily rate-limit measurements so they can be measured again."""
        self.state_mgr.data["max_safe_hour"] = 0
        self.state_mgr.data["max_safe_day"] = 0
        self.state_mgr.data["known_limit_hour"] = None
        self.state_mgr.data["known_limit_day"] = None
        self.state_mgr.save()

    def override_status(self, status: str) -> bool:
        if status not in ("armed", "partialarmed", "disarmed"):
            return False
        _LOGGER.info(f"Manual override of alarm status to: {status}")
        now_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        self.latest_data["status"] = status
        self.latest_data["changed_by"] = "Manual Override"
        self.latest_data["changed_channel"] = "Web UI"
        self.latest_data["changed_time"] = now_str
        self.latest_data["last_update"] = int(time.time() * 1000)
        self.state_mgr.save()
        self.mqtt.publish_state(
            status,
            changed_by="Manual Override",
            channel="Web UI",
            event_time=now_str,
        )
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
            was_rate_limited = self.system_state == "RATE_LIMITED"
            self._consume_accepted_calls(api, fallback=0)
            hit_rl = False
            try:
                if not api.access_token:
                    login_res = await api.login(force=False)
                    if login_res == "RATE_LIMITED":
                        hit_rl = True
                        self.system_state = "RATE_LIMITED"
                        self.record_error(f"Rate-limited while logging in to execute '{mode}'.")
                        self.wakeup_event.set()
                        return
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
                    now_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                    self.latest_data["status"] = new_status
                    self.latest_data["changed_by"] = "MQTT"
                    self.latest_data["changed_channel"] = "Automation"
                    self.latest_data["changed_time"] = now_str
                    self.latest_data["last_update"] = int(time.time() * 1000)
                    self.state_mgr.save()
                    self.mqtt.publish_state(
                        new_status,
                        changed_by="MQTT",
                        channel="Automation",
                        event_time=now_str,
                    )

                self.wakeup_event.set()
            except RateLimitedError:
                hit_rl = True
                self.system_state = "RATE_LIMITED"
                self.record_error(f"Rate-limited while attempting to execute '{mode}'.")
                self.wakeup_event.set()
            except UnauthorizedError:
                self.cfg.clear_secret("token")
                self.cfg.save()
                self.record_error(f"Token expired while attempting '{mode}'; triggering re-authentication.")
                self.wakeup_event.set()
            except Exception as exc:
                _LOGGER.error(f"Arm/Disarm command error ({mode}): {exc}")
                self.record_error(f"Arm/Disarm error: {exc}")
            finally:
                accepted = self._consume_accepted_calls(api, fallback=0)
                if accepted > 0 or hit_rl:
                    self.record_api_activity(
                        accepted,
                        hit_rate_limit=hit_rl,
                        was_already_rate_limited=was_rate_limited,
                    )
                    self.state_mgr.save()

    async def trigger_2fa(self) -> str:
        if not self.cfg.data.get("email") or not self.cfg.data.get("password") or not self.cfg.data.get("panel_id"):
            msg = "Please save Email, Password, and Panel ID in Settings before triggering 2FA."
            self.record_error(msg)
            return "CONFIG_REQUIRED"

        async with self._api_lock:
            api = self._ensure_api_locked()
            was_rate_limited = self.system_state == "RATE_LIMITED"
            self._consume_accepted_calls(api, fallback=0)
            res = "FAILED"
            try:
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
            finally:
                accepted = self._consume_accepted_calls(api, fallback=0)
                hit_rl = res == "RATE_LIMITED"
                if accepted > 0 or hit_rl:
                    self.record_api_activity(
                        accepted,
                        hit_rate_limit=hit_rl,
                        was_already_rate_limited=was_rate_limited,
                    )
                    self.state_mgr.save()

    async def submit_2fa(self, code: str) -> bool:
        async with self._api_lock:
            api = self._ensure_api_locked()
            was_rate_limited = self.system_state == "RATE_LIMITED"
            self._consume_accepted_calls(api, fallback=0)
            hit_rl = False
            try:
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

                if "429" in str(api.last_error or ""):
                    hit_rl = True
                    self.system_state = "RATE_LIMITED"
                    self.wakeup_event.set()
                self.record_error(api.last_error or "Invalid or expired 2FA code.")
                return False
            finally:
                accepted = self._consume_accepted_calls(api, fallback=0)
                if accepted > 0 or hit_rl:
                    self.record_api_activity(
                        accepted,
                        hit_rate_limit=hit_rl,
                        was_already_rate_limited=was_rate_limited,
                    )
                    self.state_mgr.save()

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

    @staticmethod
    def _consume_accepted_calls(api: Any, fallback: int = 0) -> int:
        consume_fn = getattr(api, "consume_request_count", None)
        if callable(consume_fn):
            raw_cnt = consume_fn()
            if isinstance(raw_cnt, int) and not isinstance(raw_cnt, bool) and raw_cnt >= 0:
                return raw_cnt
        return fallback

    def _increment_poll_counters(self, request_count: int = 1) -> None:
        now_dt = datetime.datetime.now()
        current_hour_str = now_dt.strftime("%Y-%m-%d %H")
        current_day_str = now_dt.strftime("%Y-%m-%d")

        if self.state_mgr.data.get("current_hour") != current_hour_str:
            self.state_mgr.data["current_hour"] = current_hour_str
            self.state_mgr.data["polls_hour"] = 0
        if self.state_mgr.data.get("current_day") != current_day_str:
            self.state_mgr.data["current_day"] = current_day_str
            self.state_mgr.data["polls_day"] = 0

        delta = max(0, int(request_count))
        if delta > 0:
            self.state_mgr.data["polls_hour"] = int(self.state_mgr.data.get("polls_hour", 0)) + delta
            self.state_mgr.data["polls_day"] = int(self.state_mgr.data.get("polls_day", 0)) + delta
        self.state_mgr.data["last_poll_try"] = int(time.time() * 1000)

    def record_api_activity(
        self,
        accepted_calls: int,
        *,
        hit_rate_limit: bool = False,
        was_already_rate_limited: bool = False,
    ) -> None:
        """Updates hourly/daily counters and refines lower-bound (>n) or exact (N) rate limits."""
        self._increment_poll_counters(accepted_calls)
        polls_hour = int(self.state_mgr.data.get("polls_hour", 0))
        polls_day = int(self.state_mgr.data.get("polls_day", 0))

        max_safe_hour = int(self.state_mgr.data.get("max_safe_hour", 0))
        max_safe_day = int(self.state_mgr.data.get("max_safe_day", 0))
        known_hour = self.state_mgr.data.get("known_limit_hour")
        known_day = self.state_mgr.data.get("known_limit_day")

        if accepted_calls > 0:
            if polls_hour > max_safe_hour:
                max_safe_hour = polls_hour
                self.state_mgr.data["max_safe_hour"] = max_safe_hour
            if polls_day > max_safe_day:
                max_safe_day = polls_day
                self.state_mgr.data["max_safe_day"] = max_safe_day

            if not hit_rate_limit:
                if isinstance(known_hour, int) and polls_hour > known_hour:
                    known_hour = None
                    self.state_mgr.data["known_limit_hour"] = None
                if isinstance(known_day, int) and polls_day > known_day:
                    known_day = None
                    self.state_mgr.data["known_limit_day"] = None

        if hit_rate_limit:
            fresh_hit = (not was_already_rate_limited) or (accepted_calls > 0)
            if fresh_hit and polls_hour >= 1 and polls_hour >= max_safe_hour:
                self.state_mgr.data["known_limit_hour"] = (
                    max(known_hour, polls_hour) if isinstance(known_hour, int) else polls_hour
                )
            if polls_hour == 0 and polls_day >= 1 and polls_day >= max_safe_day:
                self.state_mgr.data["known_limit_day"] = (
                    max(known_day, polls_day) if isinstance(known_day, int) else polls_day
                )

    def _should_poll_sensors(self, now_ms: int, force_sensors: bool) -> bool:
        sensor_interval = int(self.cfg.data.get("sensor_poll_interval", 600))
        if sensor_interval <= 0:
            return False
        if force_sensors:
            return True
        last_sensor_ms = int(self.state_mgr.data.get("last_sensor_poll") or 0)
        if last_sensor_ms <= 0:
            return True
        return (now_ms - last_sensor_ms) >= (sensor_interval * 1000)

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
            was_rate_limited = self.system_state == "RATE_LIMITED"
            force_this_cycle = self._manual_force_requested
            if force_this_cycle:
                api.reset_endpoint_cache()
                self._manual_force_requested = False

            self._consume_accepted_calls(api, fallback=0)
            self.latest_data["next_retry"] = None
            result_state = "ERROR"

            try:
                # 1. Authenticate only if we do not already hold an access token
                if not api.access_token:
                    login_res = await api.login(force=False)
                    if login_res == "SUCCESS":
                        self.cfg.data["token"] = api.access_token or ""
                        self.cfg.save()
                        self.mqtt.publish_discovery()
                    elif login_res == "2FA_REQUIRED":
                        _LOGGER.warning("Polling paused: 2FA verification required.")
                        result_state = "WAITING_2FA"
                        return result_state
                    elif login_res == "RATE_LIMITED":
                        self.record_error("Sector Alarm API rate limit reached during login.")
                        result_state = "RATE_LIMITED"
                        return result_state
                    else:
                        self.record_error(api.last_error or "Failed to log in to Sector Alarm.")
                        result_state = "ERROR"
                        return result_state

                # 2. Fast Tier: Always fetch logs for alarm status + who armed/disarmed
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
                        result_state = "WAITING_2FA"
                        return result_state
                    elif login_res == "RATE_LIMITED":
                        self.cfg.save()
                        self.record_error("Rate-limited while refreshing expired token.")
                        result_state = "RATE_LIMITED"
                        return result_state
                    else:
                        self.cfg.save()
                        self.record_error(api.last_error or "Re-authentication failed.")
                        result_state = "ERROR"
                        return result_state

                if logs is not None:
                    prev_status = str(self.latest_data.get("status") or "Unknown")
                    prev_details = {
                        "changed_by": str(self.latest_data.get("changed_by") or ""),
                        "channel": str(self.latest_data.get("changed_channel") or ""),
                        "event_time": str(self.latest_data.get("changed_time") or ""),
                    }
                    panel_status = api.last_panel_status if isinstance(getattr(api, "last_panel_status", None), dict) else None

                    if isinstance(logs, list):
                        details = extract_alarm_details(
                            logs,
                            panel_status=panel_status,
                            fallback_status=prev_status,
                            fallback_details=prev_details,
                        )
                        if details["status"] == "Unknown":
                            panel_status = await api.get_panel_status()
                            details = extract_alarm_details(
                                logs,
                                panel_status=panel_status if isinstance(panel_status, dict) else None,
                                fallback_status="disarmed",
                                fallback_details=prev_details,
                            )
                    else:
                        details = {
                            "status": prev_status,
                            "changed_by": prev_details["changed_by"],
                            "channel": prev_details["channel"],
                            "event_time": prev_details["event_time"],
                        }

                    self.latest_data["status"] = details["status"]
                    self.latest_data["changed_by"] = details["changed_by"]
                    self.latest_data["changed_channel"] = details["channel"]
                    self.latest_data["changed_time"] = details["event_time"]
                    self.latest_data["raw_logs"] = logs
                    self.mqtt.publish_discovery()
                    self.mqtt.publish_state(
                        details["status"],
                        changed_by=details["changed_by"],
                        channel=details["channel"],
                        event_time=details["event_time"],
                    )

                # 3. Slow Tier: Fetch temperature & humidity sensors only when sensor_poll_interval elapses
                now_ms = int(time.time() * 1000)
                temps: Any = None
                hums: Any = None
                polled_sensors = False

                if self._should_poll_sensors(now_ms, force_sensors=force_this_cycle):
                    polled_sensors = True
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
                        self.state_mgr.data["last_sensor_poll"] = now_ms
                        self.latest_data["last_sensor_update"] = now_ms
                        self.mqtt.publish_sensors(parsed_sensors)

                if logs is None and (not polled_sensors or (temps is None and hums is None)):
                    self.record_error(api.last_error or "Sector Alarm status request failed.")
                    result_state = "ERROR"
                    return result_state

                self.latest_data["last_update"] = now_ms
                self.state_mgr.data["backoff_multiplier"] = 1
                self.clear_error()
                result_state = "CONNECTED"
                return result_state

            except RateLimitedError:
                self.record_error("Sector Alarm API rate limit reached (HTTP 429).")
                result_state = "RATE_LIMITED"
                return result_state
            except Exception as exc:
                _LOGGER.error(f"Unexpected poll error: {exc}")
                self.record_error(f"Polling error: {exc}")
                result_state = "ERROR"
                return result_state
            finally:
                accepted = self._consume_accepted_calls(
                    api,
                    fallback=1 if result_state == "CONNECTED" else 0,
                )
                self.record_api_activity(
                    accepted,
                    hit_rate_limit=(result_state == "RATE_LIMITED"),
                    was_already_rate_limited=was_rate_limited,
                )
                self.state_mgr.save()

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

                self.system_state = await self._run_single_poll()

                if self.system_state == "WAITING_2FA":
                    self.latest_data["next_retry"] = None
                    self.state_mgr.save()
                    continue

                interval = max(10, int(self.cfg.data.get("poll_interval", 60)))

                if self.system_state == "CONNECTED":
                    sleep_time = float(interval)
                elif self.system_state == "RATE_LIMITED":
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
