from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Optional

from fastapi import FastAPI, Form, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from app.backend.bridge import BridgeController
from app.backend.logging_handler import configure_logging, logger, memory_handler
from app.backend.mqtt_service import MqttHandler
from app.backend.sector_client import RateLimitedError
from app.backend.storage import (
    ConfigManager,
    StateManager,
    format_rate_limit,
    resolve_config_path,
    resolve_state_path,
)

configure_logging()

APP_DIR = Path(__file__).resolve().parent
FRONTEND_DIR = APP_DIR / "frontend"

CONFIG_FILE = resolve_config_path()
STATE_FILE = resolve_state_path(CONFIG_FILE)

state_mgr = StateManager(STATE_FILE)
cfg = ConfigManager(CONFIG_FILE)
mqtt_handler = MqttHandler(cfg)
bridge = BridgeController(cfg, state_mgr, mqtt_handler)


def _wants_json(request: Request) -> bool:
    accept = request.headers.get("accept", "")
    requested_with = request.headers.get("x-requested-with", "")
    return "application/json" in accept or requested_with.lower() == "fetch"


def _rate_limit_fields() -> dict[str, Any]:
    known_hour = state_mgr.data.get("known_limit_hour")
    known_day = state_mgr.data.get("known_limit_day")
    max_safe_hour = int(state_mgr.data.get("max_safe_hour", 0))
    max_safe_day = int(state_mgr.data.get("max_safe_day", 0))
    return {
        "rate_limit_hour": format_rate_limit(known_hour, max_safe_hour),
        "rate_limit_day": format_rate_limit(known_day, max_safe_day),
        "known_limit_hour": known_hour,
        "known_limit_day": known_day,
        "max_safe_hour": max_safe_hour,
        "max_safe_day": max_safe_day,
    }


def _action_response(
    request: Request,
    ok: bool,
    message: str = "",
    error: Optional[str] = None,
    status_code: int = 200,
) -> Response:
    if _wants_json(request):
        return JSONResponse(
            {
                "ok": ok,
                "message": message,
                "error": error,
                "state": bridge.system_state,
                "mqtt_connected": mqtt_handler.connected,
                **_rate_limit_fields(),
                "config": cfg.public_dict(),
            },
            status_code=status_code if not ok else 200,
        )
    return RedirectResponse("/", status_code=303)


@asynccontextmanager
async def lifespan(app_instance: FastAPI):
    await bridge.start()
    yield
    await bridge.stop()


app = FastAPI(title="Sector Alarm MQTT Bridge", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=str(FRONTEND_DIR / "static")), name="static")
templates = Jinja2Templates(directory=str(FRONTEND_DIR / "templates"))


@app.get("/", response_class=HTMLResponse)
async def home(request: Request):
    return templates.TemplateResponse(
        request=request,
        name="index.html",
        context={
            "request": request,
            "config": cfg.public_dict(),
            "data": bridge.latest_data,
            "state": bridge.system_state,
            "mqtt_connected": mqtt_handler.connected,
            "state_mgr": state_mgr.data,
            **_rate_limit_fields(),
        },
    )


@app.get("/api/status")
async def api_status():
    rl_fields = _rate_limit_fields()
    return JSONResponse(
        {
            "state": bridge.system_state,
            "mqtt_connected": mqtt_handler.connected,
            "last_update": bridge.latest_data.get("last_update"),
            "last_sensor_update": bridge.latest_data.get("last_sensor_update"),
            "next_retry": bridge.latest_data.get("next_retry"),
            "alarm_status": bridge.latest_data.get("status", "Unknown"),
            "changed_by": bridge.latest_data.get("changed_by", ""),
            "changed_channel": bridge.latest_data.get("changed_channel", ""),
            "changed_time": bridge.latest_data.get("changed_time", ""),
            "sensors": bridge.latest_data.get("sensors", []),
            "polls_hour": state_mgr.data.get("polls_hour", 0),
            "polls_day": state_mgr.data.get("polls_day", 0),
            **rl_fields,
            "estimated_rate_limit": rl_fields["rate_limit_hour"],
            "last_error": state_mgr.data.get("last_error"),
        }
    )


@app.get("/api/logs")
async def api_logs():
    return JSONResponse({"logs": list(memory_handler.logs)})


@app.get("/api/debug_raw")
async def api_debug_raw(live: bool = Query(False)):
    if not live:
        return JSONResponse(
            {
                "cached": True,
                "last_update": bridge.latest_data.get("last_update"),
                "logs": bridge.latest_data.get("raw_logs"),
                "temps": bridge.latest_data.get("raw_temps"),
                "hums": bridge.latest_data.get("raw_hums"),
            }
        )

    async with bridge._api_lock:
        if not bridge.sector_api or not bridge.sector_api.access_token:
            return JSONResponse({"error": "Not connected to Sector Alarm."}, status_code=400)
        was_rate_limited = bridge.system_state == "RATE_LIMITED"
        bridge._consume_accepted_calls(bridge.sector_api, fallback=0)
        hit_rl = False
        try:
            logs = await bridge.sector_api.get_logs()
            temps = await bridge.sector_api.get_temperatures()
            hums = await bridge.sector_api.get_humidity()
            return JSONResponse(
                {
                    "cached": False,
                    "logs": logs,
                    "temps": temps,
                    "hums": hums,
                }
            )
        except RateLimitedError:
            hit_rl = True
            bridge.system_state = "RATE_LIMITED"
            bridge.record_error("Sector Alarm API rate limit reached during live raw fetch (HTTP 429).")
            bridge.wakeup_event.set()
            return JSONResponse({"error": "Sector Alarm rate limit reached (HTTP 429)."}, status_code=429)
        except Exception as exc:
            logger.error(f"Live debug_raw error: {exc}")
            return JSONResponse({"error": str(exc)}, status_code=502)
        finally:
            accepted = bridge._consume_accepted_calls(bridge.sector_api, fallback=0)
            if accepted > 0 or hit_rl:
                bridge.record_api_activity(
                    accepted,
                    hit_rate_limit=hit_rl,
                    was_already_rate_limited=was_rate_limited,
                )
                state_mgr.save()


@app.post("/override_status")
async def override_status(request: Request, status: str = Form(...)):
    if bridge.override_status(status):
        return _action_response(request, True, message=f"Alarm status overridden to '{status}'.")
    return _action_response(
        request,
        False,
        error=f"Invalid override status '{status}'.",
        status_code=400,
    )


@app.post("/force_update")
async def force_update(request: Request):
    logger.info("Manual Force Update Triggered.")
    bridge.request_force_update()
    return _action_response(request, True, message="Immediate poll scheduled.")


@app.post("/reset_wait")
async def reset_wait(request: Request):
    logger.info("Manual Reset Wait Triggered.")
    bridge.reset_wait()
    return _action_response(request, True, message="Rate-limit wait timer reset.")


@app.post("/reset_rate_limit")
async def reset_rate_limit(request: Request):
    logger.info("Manual Reset of Recorded Rate-Limit Measurements Triggered.")
    bridge.reset_rate_limit()
    return _action_response(request, True, message="Rate-limit measurements reset.")


@app.post("/trigger_2fa")
async def trigger_2fa(request: Request):
    logger.info("Manual 2FA Trigger Requested.")
    res = await bridge.trigger_2fa()
    if res in ("2FA_REQUIRED", "SUCCESS"):
        msg = "2FA code requested — check your SMS/email." if res == "2FA_REQUIRED" else "Connected without requiring 2FA."
        return _action_response(request, True, message=msg)

    err = (state_mgr.data.get("last_error") or {}).get("message") or f"2FA trigger returned {res}."
    return _action_response(request, False, error=err, status_code=400)


@app.post("/submit_2fa")
async def submit_2fa(request: Request, code: str = Form(...)):
    ok = await bridge.submit_2fa(code)
    if ok:
        return _action_response(request, True, message="2FA verified! Polling resumed.")
    err = (state_mgr.data.get("last_error") or {}).get("message") or "2FA verification failed."
    return _action_response(request, False, error=err, status_code=400)


@app.post("/save_config")
async def save_config(
    request: Request,
    email: str = Form(...),
    password: str = Form(""),
    panel_id: str = Form(...),
    panel_code: str = Form(""),
    mqtt_broker: str = Form(...),
    mqtt_port: int = Form(...),
    mqtt_username: str = Form(""),
    mqtt_password: str = Form(""),
    mqtt_prefix: str = Form("sector"),
    discovery_prefix: str = Form(...),
    poll_interval: int = Form(...),
    sensor_poll_interval: int = Form(600),
    rate_limit_strategy: str = Form("wait_next_hour"),
    clear_mqtt_password: bool = Form(False),
    clear_panel_code: bool = Form(False),
):
    clean_email = email.strip()
    clean_panel_id = str(panel_id).strip()
    clean_broker = mqtt_broker.strip()
    clean_mqtt_user = mqtt_username.strip()
    clean_mqtt_prefix = mqtt_prefix.strip().strip("/") or "sector"
    clean_disc_prefix = discovery_prefix.strip().strip("/") or "homeassistant"
    clean_interval = max(10, int(poll_interval))
    raw_sensor_interval = int(sensor_poll_interval)
    clean_sensor_interval = 0 if raw_sensor_interval <= 0 else max(10, raw_sensor_interval)
    clean_port = max(1, min(65535, int(mqtt_port)))
    clean_strategy = (
        rate_limit_strategy
        if rate_limit_strategy in ("wait_next_hour", "exponential_backoff")
        else "wait_next_hour"
    )

    new_password = password if password != "" else cfg.data.get("password", "")
    new_mqtt_password = (
        ""
        if clear_mqtt_password
        else (mqtt_password if mqtt_password != "" else cfg.data.get("mqtt_password", ""))
    )
    new_panel_code = (
        ""
        if clear_panel_code
        else (panel_code if panel_code != "" else cfg.data.get("panel_code", ""))
    )

    if not new_password:
        err_msg = "Sector Alarm password is required for initial configuration."
        bridge.record_error(err_msg)
        return _action_response(request, False, error=err_msg, status_code=400)

    sector_auth_changed = (
        cfg.data.get("email") != clean_email
        or cfg.data.get("password") != new_password
        or cfg.data.get("panel_id") != clean_panel_id
    )

    mqtt_changed = (
        cfg.data.get("mqtt_broker") != clean_broker
        or int(cfg.data.get("mqtt_port", 1883)) != clean_port
        or cfg.data.get("mqtt_username") != clean_mqtt_user
        or cfg.data.get("mqtt_password") != new_mqtt_password
        or cfg.data.get("mqtt_prefix") != clean_mqtt_prefix
        or cfg.data.get("discovery_prefix") != clean_disc_prefix
    )

    if sector_auth_changed:
        cfg.clear_secret("token")
    if clear_mqtt_password:
        cfg.clear_secret("mqtt_password")
    if clear_panel_code:
        cfg.clear_secret("panel_code")

    cfg.data.update(
        {
            "email": clean_email,
            "password": new_password,
            "panel_id": clean_panel_id,
            "panel_code": new_panel_code,
            "mqtt_broker": clean_broker,
            "mqtt_port": clean_port,
            "mqtt_username": clean_mqtt_user,
            "mqtt_password": new_mqtt_password,
            "mqtt_prefix": clean_mqtt_prefix,
            "discovery_prefix": clean_disc_prefix,
            "poll_interval": clean_interval,
            "sensor_poll_interval": clean_sensor_interval,
            "rate_limit_strategy": clean_strategy,
        }
    )

    logger.info("Saving configuration...")
    cfg.save()
    await bridge.apply_config_update(sector_changed=sector_auth_changed, mqtt_changed=mqtt_changed)

    return _action_response(request, True, message="Settings saved and applied.")


__all__ = [
    "app",
    "cfg",
    "state_mgr",
    "mqtt_handler",
    "bridge",
    "ConfigManager",
    "StateManager",
    "MqttHandler",
]
