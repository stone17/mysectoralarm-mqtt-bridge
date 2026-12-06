from pathlib import Path
from unittest.mock import AsyncMock

from fastapi.testclient import TestClient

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
        assert status_json["max_calls_before_limit"] is None
        assert status_json["estimated_rate_limit"] == "?"
        assert 'action="/reset_rate_limit"' in html

        # Recorded ceiling appears in /api/status and can be reset via /reset_rate_limit
        test_state.data["max_calls_before_limit"] = 84
        test_state.save()

        status_after = client.get("/api/status").json()
        assert status_after["max_calls_before_limit"] == 84
        assert status_after["estimated_rate_limit"] == 84

        reset_res = client.post("/reset_rate_limit", headers={"Accept": "application/json"})
        assert reset_res.status_code == 200
        reset_json = reset_res.json()
        assert reset_json["ok"] is True
        assert reset_json["max_calls_before_limit"] is None
        assert test_state.data["max_calls_before_limit"] is None
        assert StateManager(tmp_path / "state.json").data["max_calls_before_limit"] is None
