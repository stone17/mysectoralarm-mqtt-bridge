import copy
import json
import logging
import os
import tempfile
from pathlib import Path
from typing import Any, Optional

import yaml

from app.backend.security import SecretCipher, is_encrypted_value

_LOGGER = logging.getLogger("app.backend.storage")

SENSITIVE_CONFIG_FIELDS = ("mqtt_password", "password", "panel_code", "token")


def _safe_int(value: Any, default: int, minimum: Optional[int] = None) -> int:
    try:
        parsed = int(value)
        if minimum is not None and parsed < minimum:
            return minimum
        return parsed
    except (TypeError, ValueError) as exc:
        _LOGGER.warning(f"Invalid integer config value {value!r}, using default {default}: {exc}")
        return default


def _safe_positive_or_none(value: Any) -> Optional[int]:
    if isinstance(value, bool) or value is None:
        return None
    try:
        parsed = int(value)
        return parsed if parsed >= 1 else None
    except (TypeError, ValueError):
        return None


def format_rate_limit(known_limit: Optional[int], max_safe: int) -> str:
    """Formats a rate limit as exact 'N' when hit, '>n' when lower bound is proven, else '?'."""
    if isinstance(known_limit, int) and not isinstance(known_limit, bool) and known_limit >= 1:
        return str(known_limit)
    if isinstance(max_safe, int) and not isinstance(max_safe, bool) and max_safe >= 1:
        return f">{max_safe}"
    return "?"


def _is_parent_writable(filepath: Path) -> bool:
    parent = filepath.resolve().parent
    check = parent
    while not check.exists() and check.parent != check:
        check = check.parent
    return os.access(check, os.W_OK)


def resolve_config_path(explicit_path: Optional[str] = None) -> str:
    """
    Resolves the configuration file path with full backwards compatibility:
    1. Explicit argument if provided.
    2. CONFIG_PATH env var (falling back to sibling user_config.yaml if present,
       or local ./config/user_config.yaml when /config is not writable locally).
    3. Existing sector_config.yaml or user_config.yaml in /config or ./config.
    4. /config/user_config.yaml in writable Docker volumes, else ./config/user_config.yaml.
    """
    if explicit_path:
        return explicit_path

    env_path = os.getenv("CONFIG_PATH")
    if env_path:
        env_p = Path(env_path)
        if env_p.exists():
            return str(env_p)
        sibling_user_cfg = env_p.parent / "user_config.yaml"
        if sibling_user_cfg.exists():
            return str(sibling_user_cfg)
        if _is_parent_writable(env_p):
            return str(env_p)
        fallback = Path("config/user_config.yaml")
        _LOGGER.warning(
            f"Configured CONFIG_PATH '{env_path}' is not writable; falling back to '{fallback}'."
        )
        return str(fallback)

    candidates = [
        Path("/config/sector_config.yaml"),
        Path("/config/user_config.yaml"),
        Path("config/user_config.yaml"),
        Path("config/sector_config.yaml"),
        Path("sector_config.yaml"),
    ]
    for candidate in candidates:
        if candidate.exists():
            return str(candidate)

    if Path("/config").exists() and os.access("/config", os.W_OK):
        return "/config/user_config.yaml"

    return "config/user_config.yaml"


def resolve_state_path(config_path: str, explicit_path: Optional[str] = None) -> str:
    """Resolves state.json path alongside the active config directory unless STATE_PATH is set."""
    if explicit_path:
        return explicit_path

    env_state = os.getenv("STATE_PATH")
    if env_state:
        env_p = Path(env_state)
        if env_p.exists() or _is_parent_writable(env_p):
            return str(env_p)
        fallback = Path(config_path).resolve().parent / "state.json"
        _LOGGER.warning(f"STATE_PATH '{env_state}' is not writable; falling back to '{fallback}'.")
        return str(fallback)

    legacy_state = Path("/config/state.json")
    if legacy_state.exists():
        return str(legacy_state)

    return str(Path(config_path).parent / "state.json")


class BaseFileStore:
    """Parent class providing atomic, crash-safe file persistence for stores."""

    def __init__(self, filepath: str | Path, file_mode: int = 0o644):
        self.filepath = Path(filepath)
        self.file_mode = file_mode
        self.data: dict[str, Any] = {}

    def _atomic_write_text(self, content: str) -> None:
        self.filepath.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(
            dir=str(self.filepath.parent),
            prefix=f".{self.filepath.name}.",
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as tmp_file:
                tmp_file.write(content)
                tmp_file.flush()
                os.fsync(tmp_file.fileno())
            os.chmod(tmp_name, self.file_mode)
            os.replace(tmp_name, self.filepath)
        except Exception:
            if os.path.exists(tmp_name):
                os.unlink(tmp_name)
            raise

    def load(self) -> None:
        raise NotImplementedError

    def save(self) -> None:
        raise NotImplementedError


class StateManager(BaseFileStore):
    """Persists runtime polling counters, backoff state, and cached sensor readings."""

    def __init__(self, filepath: str | Path):
        super().__init__(filepath, file_mode=0o600)
        self.data = {
            "latest_data": {
                "status": "Unknown",
                "changed_by": "",
                "changed_channel": "",
                "changed_time": "",
                "sensors": [],
                "temps": [],
                "humidity": [],
                "last_update": None,
                "last_sensor_update": None,
                "next_retry": None,
            },
            "last_sensor_poll": 0,
            "backoff_multiplier": 1,
            "last_poll_try": 0,
            "polls_hour": 0,
            "polls_day": 0,
            "current_hour": "",
            "current_day": "",
            "max_safe_hour": 0,
            "max_safe_day": 0,
            "known_limit_hour": None,
            "known_limit_day": None,
            "last_error": None,
        }
        self.load()

    def load(self) -> None:
        if not self.filepath.exists():
            return
        try:
            with open(self.filepath, "r", encoding="utf-8") as handle:
                file_data = json.load(handle)
            if not isinstance(file_data, dict):
                _LOGGER.error(f"State file {self.filepath} root is not a JSON object.")
                return
            for key in self.data:
                if key in file_data:
                    if key == "latest_data" and isinstance(file_data[key], dict):
                        self.data["latest_data"].update(file_data[key])
                    else:
                        self.data[key] = file_data[key]

            self.data["polls_hour"] = _safe_int(self.data.get("polls_hour", 0), 0, minimum=0)
            self.data["polls_day"] = _safe_int(self.data.get("polls_day", 0), 0, minimum=0)

            if "max_safe_hour" in file_data:
                self.data["max_safe_hour"] = _safe_int(self.data.get("max_safe_hour", 0), 0, minimum=0)
            else:
                self.data["max_safe_hour"] = self.data["polls_hour"]

            if "max_safe_day" in file_data:
                self.data["max_safe_day"] = _safe_int(self.data.get("max_safe_day", 0), 0, minimum=0)
            else:
                self.data["max_safe_day"] = self.data["polls_day"]

            self.data["known_limit_hour"] = _safe_positive_or_none(self.data.get("known_limit_hour"))
            self.data["known_limit_day"] = _safe_positive_or_none(self.data.get("known_limit_day"))
        except Exception as exc:
            _LOGGER.error(f"State Load Error ({self.filepath}): {exc}")

    def save(self) -> None:
        try:
            serialized = json.dumps(self.data, indent=2)
            self._atomic_write_text(serialized)
        except Exception as exc:
            _LOGGER.error(f"State Save Error ({self.filepath}): {exc}")


class ConfigManager(BaseFileStore):
    """Manages YAML configuration with transparent Fernet encryption for sensitive fields."""

    def __init__(self, filepath: str | Path, cipher: Optional[SecretCipher] = None):
        super().__init__(filepath, file_mode=0o600)
        self.cipher = cipher or SecretCipher(config_dir=self.filepath.parent)
        self._unreadable_encrypted_backup: dict[str, str] = {}
        self.data = {
            "mqtt_broker": os.getenv("MQTT_BROKER", "192.168.0.100"),
            "mqtt_port": _safe_int(os.getenv("MQTT_PORT", 1883), 1883, minimum=1),
            "mqtt_username": os.getenv("MQTT_USERNAME", ""),
            "mqtt_password": os.getenv("MQTT_PASSWORD", ""),
            "mqtt_prefix": os.getenv("MQTT_PREFIX", "sector"),
            "discovery_prefix": os.getenv("DISCOVERY_PREFIX", "homeassistant"),
            "poll_interval": _safe_int(os.getenv("POLL_INTERVAL", 60), 60, minimum=10),
            "sensor_poll_interval": _safe_int(os.getenv("SENSOR_POLL_INTERVAL", 600), 600, minimum=0),
            "rate_limit_strategy": "wait_next_hour",
            "email": "",
            "password": "",
            "panel_id": "",
            "panel_code": "",
            "token": "",
        }
        needs_migration_save = self.load()
        # Only write during __init__ when migrating plaintext secrets from an existing file
        if self.filepath.exists() and needs_migration_save:
            self.save()

    def load(self) -> bool:
        """Loads YAML config from disk. Returns True if plaintext secrets were found and should be encrypted."""
        if not self.filepath.exists():
            return bool(any(self.data.get(f) for f in SENSITIVE_CONFIG_FIELDS))

        needs_reencrypt = False
        try:
            with open(self.filepath, "r", encoding="utf-8") as handle:
                file_data = yaml.safe_load(handle) or {}

            if not isinstance(file_data, dict):
                _LOGGER.error(f"Config file {self.filepath} does not contain a YAML mapping.")
                return False

            for key, value in file_data.items():
                if key not in SENSITIVE_CONFIG_FIELDS and value is not None:
                    self.data[key] = value

            for field in SENSITIVE_CONFIG_FIELDS:
                raw_val = file_data.get(field)
                if not raw_val:
                    self.data[field] = ""
                    continue

                raw_str = str(raw_val)
                if is_encrypted_value(raw_str):
                    decrypted = self.cipher.decrypt(raw_str)
                    if decrypted is not None:
                        self.data[field] = decrypted
                        self._unreadable_encrypted_backup.pop(field, None)
                    else:
                        # Do not feed ciphertext as a password; keep ciphertext backup so save() doesn't wipe it
                        self.data[field] = ""
                        self._unreadable_encrypted_backup[field] = raw_str
                else:
                    # Plaintext value in config file (manual edit or legacy token): migrate on save
                    self.data[field] = raw_str
                    needs_reencrypt = True

            self.data["poll_interval"] = _safe_int(self.data.get("poll_interval", 60), 60, minimum=10)
            raw_sensor_int = _safe_int(self.data.get("sensor_poll_interval", 600), 600, minimum=0)
            self.data["sensor_poll_interval"] = 0 if raw_sensor_int == 0 else max(10, raw_sensor_int)
            self.data["mqtt_port"] = _safe_int(self.data.get("mqtt_port", 1883), 1883, minimum=1)
            self.data["panel_id"] = str(self.data.get("panel_id") or "").strip()
            self.data["mqtt_prefix"] = str(self.data.get("mqtt_prefix") or "sector").strip().strip("/") or "sector"
            self.data["discovery_prefix"] = (
                str(self.data.get("discovery_prefix") or "homeassistant").strip().strip("/") or "homeassistant"
            )
            if self.data.get("rate_limit_strategy") not in ("wait_next_hour", "exponential_backoff"):
                self.data["rate_limit_strategy"] = "wait_next_hour"

        except Exception as exc:
            _LOGGER.error(f"Config Load Error ({self.filepath}): {exc}")

        return needs_reencrypt

    def save(self) -> None:
        try:
            storage_data = copy.deepcopy(self.data)

            # Read existing raw values on disk as a fallback so encryption failures never wipe stored secrets
            existing_disk_data: dict[str, Any] = {}
            if self.filepath.exists():
                try:
                    with open(self.filepath, "r", encoding="utf-8") as handle:
                        loaded = yaml.safe_load(handle)
                        if isinstance(loaded, dict):
                            existing_disk_data = loaded
                except Exception as exc:
                    _LOGGER.warning(f"Could not read existing config prior to save: {exc}")

            for field in SENSITIVE_CONFIG_FIELDS:
                plain = storage_data.get(field)
                if plain:
                    self._unreadable_encrypted_backup.pop(field, None)
                    encrypted = self.cipher.encrypt(str(plain))
                    if encrypted:
                        storage_data[field] = encrypted
                    elif field in existing_disk_data:
                        _LOGGER.error(
                            f"Encryption unavailable for '{field}'; preserving previous on-disk value."
                        )
                        storage_data[field] = existing_disk_data[field]
                    else:
                        _LOGGER.error(
                            f"Encryption unavailable for '{field}'; omitting from disk to avoid plaintext leak."
                        )
                        storage_data[field] = ""
                elif field in self._unreadable_encrypted_backup:
                    storage_data[field] = self._unreadable_encrypted_backup[field]
                else:
                    storage_data[field] = ""

            serialized = yaml.safe_dump(storage_data, default_flow_style=False, sort_keys=False)
            self._atomic_write_text(serialized)
            _LOGGER.debug(f"Config saved to {self.filepath}")
        except Exception as exc:
            _LOGGER.error(f"Config Save Error ({self.filepath}): {exc}")

    def clear_secret(self, field: str) -> None:
        """Explicitly clears a secret field and removes any backup ciphertext."""
        if field in SENSITIVE_CONFIG_FIELDS:
            self.data[field] = ""
            self._unreadable_encrypted_backup.pop(field, None)

    def public_dict(self) -> dict[str, Any]:
        """Returns a sanitized dictionary safe to render in HTML/JSON without exposing secrets."""
        sanitized = {
            k: v for k, v in self.data.items() if k not in SENSITIVE_CONFIG_FIELDS
        }
        sanitized["has_password"] = bool(self.data.get("password"))
        sanitized["has_mqtt_password"] = bool(self.data.get("mqtt_password"))
        sanitized["has_panel_code"] = bool(self.data.get("panel_code"))
        sanitized["has_token"] = bool(self.data.get("token"))
        sanitized["config_filepath"] = str(self.filepath)
        return sanitized
