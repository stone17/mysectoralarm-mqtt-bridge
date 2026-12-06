import logging
import os
import tempfile
from pathlib import Path
from typing import Optional

from cryptography.fernet import Fernet, InvalidToken

_LOGGER = logging.getLogger("app.backend.security")
FERNET_PREFIX = "gAAAAAB"


def is_encrypted_value(value: str) -> bool:
    """Returns True if the string looks like a Fernet-encrypted token."""
    return isinstance(value, str) and value.startswith(FERNET_PREFIX) and len(value) > 40


class SecretCipher:
    """Manages symmetric Fernet encryption for persisted secrets without import-time I/O."""

    def __init__(self, key_path: Optional[Path | str] = None, config_dir: Optional[Path | str] = None):
        self._explicit_key_path = Path(key_path) if key_path else None
        self._config_dir = Path(config_dir) if config_dir else None
        self._fernet: Optional[Fernet] = None
        self._resolved_path: Optional[Path] = None

    def resolve_key_path(self) -> Path:
        if self._explicit_key_path:
            return self._explicit_key_path

        env_key_path = os.getenv("SECRET_KEY_PATH")
        if env_key_path:
            return Path(env_key_path)

        if self._config_dir:
            candidate = self._config_dir / "secrets.key"
            if candidate.exists():
                return candidate

        legacy_key = Path("/config/secrets.key")
        if legacy_key.exists():
            return legacy_key

        if self._config_dir:
            return self._config_dir / "secrets.key"

        if Path("/config").exists() and os.access("/config", os.W_OK):
            return legacy_key

        return Path("config/secrets.key")

    def _ensure_fernet(self) -> Optional[Fernet]:
        target_path = self.resolve_key_path()
        if self._fernet is not None and self._resolved_path == target_path:
            return self._fernet

        key = self._load_or_create_key(target_path)
        if not key:
            return None

        try:
            self._fernet = Fernet(key)
            self._resolved_path = target_path
            return self._fernet
        except Exception as exc:
            _LOGGER.critical(f"Invalid encryption key in {target_path}: {exc}")
            return None

    def _load_or_create_key(self, key_path: Path) -> Optional[bytes]:
        if key_path.exists():
            try:
                return key_path.read_bytes().strip()
            except Exception as exc:
                _LOGGER.critical(f"Failed to load encryption key from {key_path}: {exc}")
                return None

        try:
            key_path.parent.mkdir(parents=True, exist_ok=True)
            key = Fernet.generate_key()
            fd, tmp_name = tempfile.mkstemp(dir=str(key_path.parent), prefix=".secrets.key.")
            try:
                with os.fdopen(fd, "wb") as tmp_file:
                    tmp_file.write(key)
                os.chmod(tmp_name, 0o600)
                os.replace(tmp_name, key_path)
            except Exception:
                if os.path.exists(tmp_name):
                    os.unlink(tmp_name)
                raise
            _LOGGER.info(f"New encryption key generated and saved to {key_path}.")
            return key
        except Exception as exc:
            _LOGGER.critical(f"Failed to generate encryption key at {key_path}: {exc}")
            return None

    def encrypt(self, plaintext: str) -> Optional[str]:
        if not plaintext:
            return None
        if is_encrypted_value(plaintext):
            return plaintext
        fernet = self._ensure_fernet()
        if not fernet:
            return None
        try:
            return fernet.encrypt(plaintext.encode("utf-8")).decode("utf-8")
        except Exception as exc:
            _LOGGER.error(f"Encryption failed: {exc}")
            return None

    def decrypt(self, token: str) -> Optional[str]:
        if not token:
            return None
        fernet = self._ensure_fernet()
        if not fernet:
            _LOGGER.error("Decryption unavailable because encryption key could not be loaded.")
            return None
        try:
            return fernet.decrypt(token.encode("utf-8")).decode("utf-8")
        except InvalidToken:
            if is_encrypted_value(token):
                _LOGGER.error("Failed to decrypt stored secret: encryption key does not match secrets.key.")
            else:
                _LOGGER.debug("Stored value is not Fernet-encrypted; treating as plaintext for migration.")
            return None
        except Exception as exc:
            _LOGGER.error(f"Decryption error: {exc}")
            return None
