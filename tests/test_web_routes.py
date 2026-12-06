import shutil
import subprocess
from pathlib import Path
from unittest.mock import AsyncMock

from fastapi.testclient import TestClient
import pytest

import app.main as main_mod
from app.backend.security import SecretCipher
from app.backend.storage import ConfigManager, StateManager


def test_web_ui_masks_secrets_and_preserves_blank_passwords(tmp_path: Path, monkeypatch):
    cipher = SecretCipher(key_path=tmp_path / "secrets.key")
    test_cfg = ConfigManager(tmp_path / "user_config.yaml", cipher=cipher)
    test_cfg.data.update(
        {
            "email": "owner@example.com",
            "password": "ultra-secret-password",
            "panel_id": "55555",
            "panel_code": "4321",
            "mqtt_password": "mqtt-hidden-pass",
            "token": "secret-bearer-jwt",
        }
    )
    test_cfg.save()

    test_state = StateManager(tmp_path / "state.json")

    monkeypatch.setattr(main_mod, "cfg", test_cfg)
    monkeypatch.setattr(main_mod, "state_mgr", test_state)
    monkeypatch.setattr(main_mod.bridge, "cfg", test_cfg)
    monkeypatch.setattr(main_mod.bridge, "state_mgr", test_state)
    monkeypatch.setattr(main_mod.bridge, "start", AsyncMock())
    monkeypatch.setattr(main_mod.bridge, "stop", AsyncMock())
    monkeypatch.setattr(main_mod.bridge, "apply_config_update", AsyncMock())

    with TestClient(main_mod.app) as client:
        home_res = client.get("/")
        assert home_res.status_code == 200
        html = home_res.text
        assert 'name="viewport"' in html
        assert "ultra-secret-password" not in html
        assert "4321" not in html
        assert "mqtt-hidden-pass" not in html
        assert "secret-bearer-jwt" not in html

        # Saving settings with blank password fields must keep existing password, PIN, MQTT pass, and token
        save_res = client.post(
            "/save_config",
            headers={"Accept": "application/json"},
            data={
                "email": "owner@example.com",
                "password": "",
                "panel_id": "55555",
                "panel_code": "",
                "mqtt_broker": "192.168.1.50",
                "mqtt_port": "1883",
                "mqtt_username": "ha",
                "mqtt_password": "",
                "mqtt_prefix": "sector",
                "discovery_prefix": "homeassistant",
                "poll_interval": "30",
                "sensor_poll_interval": "900",
                "rate_limit_strategy": "wait_next_hour",
            },
        )
        assert save_res.status_code == 200
        assert save_res.json()["ok"] is True
        assert test_cfg.data["password"] == "ultra-secret-password"
        assert test_cfg.data["panel_code"] == "4321"
        assert test_cfg.data["mqtt_password"] == "mqtt-hidden-pass"
        assert test_cfg.data["token"] == "secret-bearer-jwt"
        assert test_cfg.data["poll_interval"] == 30
        assert test_cfg.data["sensor_poll_interval"] == 900

        # Explicit clear_panel_code clears only panel_code
        clear_res = client.post(
            "/save_config",
            headers={"Accept": "application/json"},
            data={
                "email": "owner@example.com",
                "password": "",
                "panel_id": "55555",
                "panel_code": "",
                "clear_panel_code": "true",
                "mqtt_broker": "192.168.1.50",
                "mqtt_port": "1883",
                "mqtt_username": "ha",
                "mqtt_password": "",
                "mqtt_prefix": "sector",
                "discovery_prefix": "homeassistant",
                "poll_interval": "120",
                "rate_limit_strategy": "wait_next_hour",
            },
        )
        assert clear_res.status_code == 200
        assert test_cfg.data["panel_code"] == ""
        assert test_cfg.data["password"] == "ultra-secret-password"

        status_res = client.get("/api/status")
        assert status_res.status_code == 200
        status_json = status_res.json()
        assert "state" in status_json
        assert "sensors" in status_json
        assert "changed_by" in status_json
        assert "last_sensor_update" in status_json
        assert status_json["rate_limit_hour"] == "?"
        assert status_json["rate_limit_day"] == "?"
        assert 'id="polls-hour"' in html
        assert 'id="polls-day"' in html
        assert 'id="rate-limit-hour"' in html
        assert 'id="rate-limit-day"' in html
        assert 'action="/reset_rate_limit"' in html

        # Proven safe bounds format as '>n'; exact hit formats as 'N'; /reset_rate_limit resets both
        test_state.data["max_safe_hour"] = 72
        test_state.data["max_safe_day"] = 480
        test_state.save()
        bounds_json = client.get("/api/status").json()
        assert bounds_json["rate_limit_hour"] == ">72"
        assert bounds_json["rate_limit_day"] == ">480"

        test_state.data["known_limit_hour"] = 84
        test_state.save()
        known_json = client.get("/api/status").json()
        assert known_json["rate_limit_hour"] == "84"
        assert known_json["rate_limit_day"] == ">480"

        reset_res = client.post("/reset_rate_limit", headers={"Accept": "application/json"})
        assert reset_res.status_code == 200
        reset_json = reset_res.json()
        assert reset_json["ok"] is True
        assert reset_json["rate_limit_hour"] == "?"
        assert reset_json["rate_limit_day"] == "?"
        reloaded_state = StateManager(tmp_path / "state.json")
        assert reloaded_state.data["max_safe_hour"] == 0
        assert reloaded_state.data["known_limit_hour"] is None


@pytest.mark.skipif(shutil.which("node") is None, reason="node runtime not installed")
def test_log_viewer_preserves_scroll_position_when_scrolled_up():
    app_js = Path(__file__).resolve().parent.parent / "app" / "frontend" / "static" / "js" / "app.js"
    harness = f"""
    const fs = require("fs");
    let domReadyCb = null;
    let refreshClickCb = null;
    let textSetCount = 0;

    const viewer = {{
        _text: "Loading logs...",
        scrollTop: 0,
        scrollHeight: 400,
        clientHeight: 200,
        get textContent() {{ return this._text; }},
        set textContent(v) {{
            this._text = v;
            textSetCount += 1;
            this.scrollHeight = Math.max(400, v.split("\\n").length * 200);
        }}
    }};
    const refreshBtn = {{
        addEventListener(ev, cb) {{ if (ev === "click") refreshClickCb = cb; }}
    }};

    let currentLogs = ["line 1", "line 2"];
    global.window = {{}};
    global.sessionStorage = {{ getItem: () => null, setItem: () => {{}} }};
    global.setInterval = () => 1;
    global.clearInterval = () => {{}};
    global.fetch = async () => ({{
        ok: true,
        json: async () => ({{ logs: currentLogs }})
    }});
    global.document = {{
        addEventListener(ev, cb) {{ if (ev === "DOMContentLoaded") domReadyCb = cb; }},
        getElementById(id) {{
            if (id === "log-viewer") return viewer;
            if (id === "refresh-logs-btn") return refreshBtn;
            return null;
        }},
        querySelectorAll() {{ return []; }}
    }};

    eval(fs.readFileSync({str(app_js)!r}, "utf8"));
    domReadyCb();

    (async () => {{
        // 1. Initial load (2 lines => scrollHeight 400) jumps to bottom
        await refreshClickCb();
        if (viewer.scrollTop !== 400 || textSetCount !== 1) process.exit(10);

        // 2. User scrolls up; polling unchanged logs must neither scroll nor rewrite textContent
        viewer.scrollTop = 40;
        await refreshClickCb();
        if (viewer.scrollTop !== 40 || textSetCount !== 1) process.exit(11);

        // 3. New log arrives (3 lines => scrollHeight 600) while user is scrolled up: scrollTop stays at 40
        currentLogs = ["line 1", "line 2", "line 3"];
        await refreshClickCb();
        if (viewer.scrollTop !== 40 || textSetCount !== 2) process.exit(12);

        // 4. User returns to bottom (600 - 400 - 200 === 0); new log (4 lines => 800) auto-scrolls to 800
        viewer.scrollTop = 400;
        currentLogs = ["line 1", "line 2", "line 3", "line 4"];
        await refreshClickCb();
        if (viewer.scrollTop !== 800 || textSetCount !== 3) process.exit(13);
    }})().catch(err => {{ console.error(err); process.exit(1); }});
    """
    proc = subprocess.run(["node", "-e", harness], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, f"JS scroll regression failed (exit {proc.returncode}): {proc.stderr}"
