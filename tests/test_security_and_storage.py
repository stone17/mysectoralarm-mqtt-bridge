import os
import stat
from pathlib import Path

import yaml
from cryptography.fernet import Fernet

from app.backend.security import SecretCipher, is_encrypted_value
from app.backend.storage import ConfigManager, StateManager, format_rate_limit, resolve_config_path


def test_secret_cipher_roundtrip_and_permissions(tmp_path: Path):
    key_file = tmp_path / "secrets.key"
    cipher = SecretCipher(key_path=key_file)

    encrypted = cipher.encrypt("super-secret-pin-1234")
    assert encrypted is not None
    assert is_encrypted_value(encrypted)
    assert key_file.exists()

    mode = stat.S_IMODE(key_file.stat().st_mode)
    assert mode == 0o600
    assert cipher.decrypt(encrypted) == "super-secret-pin-1234"


def test_config_migrates_plaintext_and_masks_public_dict(tmp_path: Path):
    cfg_file = tmp_path / "sector_config.yaml"
    cfg_file.write_text(
        yaml.safe_dump(
            {
                "email": "user@example.com",
                "password": "plain-password",
                "panel_id": 123456,
                "panel_code": "9876",
                "token": "legacy-plaintext-bearer-token",
                "mqtt_password": "mqtt-secret",
                "poll_interval": "90",
            }
        ),
        encoding="utf-8",
    )

    cipher = SecretCipher(key_path=tmp_path / "secrets.key")
    mgr = ConfigManager(cfg_file, cipher=cipher)

    assert mgr.data["password"] == "plain-password"
    assert mgr.data["panel_code"] == "9876"
    assert mgr.data["token"] == "legacy-plaintext-bearer-token"
    assert mgr.data["panel_id"] == "123456"
    assert mgr.data["poll_interval"] == 90

    # Verify all 4 sensitive fields were encrypted on disk
    disk_data = yaml.safe_load(cfg_file.read_text(encoding="utf-8"))
    for secret_key in ("password", "panel_code", "token", "mqtt_password"):
        assert is_encrypted_value(disk_data[secret_key])

    # Verify public_dict never leaks secrets
    pub = mgr.public_dict()
    for secret_key in ("password", "panel_code", "token", "mqtt_password"):
        assert secret_key not in pub
    assert pub["has_password"] is True
    assert pub["has_panel_code"] is True
    assert pub["has_mqtt_password"] is True
    assert pub["has_token"] is True


def test_config_key_mismatch_does_not_leak_or_wipe_ciphertext(tmp_path: Path):
    old_cipher = SecretCipher(key_path=tmp_path / "old.key")
    ciphertext = old_cipher.encrypt("original-password")
    assert ciphertext is not None

    cfg_file = tmp_path / "user_config.yaml"
    cfg_file.write_text(
        yaml.safe_dump({"email": "a@b.com", "password": ciphertext, "panel_id": "111"}),
        encoding="utf-8",
    )

    # Load with a different key: must NOT expose ciphertext as plaintext password, and save() must preserve ciphertext
    wrong_key_path = tmp_path / "wrong.key"
    wrong_key_path.write_bytes(Fernet.generate_key())
    mgr = ConfigManager(cfg_file, cipher=SecretCipher(key_path=wrong_key_path))

    assert mgr.data["password"] == ""
    mgr.data["poll_interval"] = 120
    mgr.save()

    after_save = yaml.safe_load(cfg_file.read_text(encoding="utf-8"))
    assert after_save["password"] == ciphertext


def test_resolve_config_path_backwards_compatibility(tmp_path: Path, monkeypatch):
    legacy = tmp_path / "sector_config.yaml"
    user_cfg = tmp_path / "user_config.yaml"
    user_cfg.write_text("email: test@example.com\n", encoding="utf-8")

    # If CONFIG_PATH points to missing sector_config.yaml but sibling user_config.yaml exists, honor user_config.yaml
    monkeypatch.setenv("CONFIG_PATH", str(legacy))
    assert resolve_config_path() == str(user_cfg)

    # If legacy sector_config.yaml exists, honor it directly
    legacy.write_text("email: legacy@example.com\n", encoding="utf-8")
    assert resolve_config_path() == str(legacy)


def test_state_manager_handles_corrupt_json_gracefully(tmp_path: Path):
    state_file = tmp_path / "state.json"
    state_file.write_text("{corrupt json", encoding="utf-8")

    mgr = StateManager(state_file)
    assert mgr.data["latest_data"]["status"] == "Unknown"

    mgr.data["latest_data"]["next_retry"] = 1700000000000
    mgr.save()

    reloaded = StateManager(state_file)
    assert reloaded.data["latest_data"]["next_retry"] == 1700000000000


def test_state_manager_migrates_safe_bounds_and_formats_rate_limits(tmp_path: Path):
    state_file = tmp_path / "state.json"
    state_file.write_text('{"polls_hour": 10, "polls_day": 140, "estimated_rate_limit": 15}', encoding="utf-8")

    mgr = StateManager(state_file)
    assert "estimated_rate_limit" not in mgr.data
    assert mgr.data["max_safe_hour"] == 10
    assert mgr.data["max_safe_day"] == 140
    assert mgr.data["known_limit_hour"] is None
    assert mgr.data["known_limit_day"] is None
    assert format_rate_limit(mgr.data["known_limit_hour"], mgr.data["max_safe_hour"]) == ">10"
    assert format_rate_limit(mgr.data["known_limit_day"], mgr.data["max_safe_day"]) == ">140"

    mgr.data["known_limit_hour"] = 82
    mgr.save()
    reloaded = StateManager(state_file)
    assert reloaded.data["known_limit_hour"] == 82
    assert format_rate_limit(reloaded.data["known_limit_hour"], reloaded.data["max_safe_hour"]) == "82"

    state_file.write_text('{"max_safe_hour": 0, "known_limit_hour": "?"}', encoding="utf-8")
    reset_mgr = StateManager(state_file)
    assert reset_mgr.data["known_limit_hour"] is None
    assert format_rate_limit(reset_mgr.data["known_limit_hour"], reset_mgr.data["max_safe_hour"]) == "?"
