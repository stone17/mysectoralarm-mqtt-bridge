import json
import logging
from contextlib import asynccontextmanager
from typing import Any, Optional

import aiohttp

try:
    from asyncio import timeout as _asyncio_timeout

    @asynccontextmanager
    async def request_timeout(seconds: float):
        async with _asyncio_timeout(seconds):
            yield
except ImportError:  # Python 3.10 compatibility
    import async_timeout

    @asynccontextmanager
    async def request_timeout(seconds: float):
        async with async_timeout.timeout(seconds):
            yield


_LOGGER = logging.getLogger("app.sector")
API_URL = "https://mypagesapi.sectoralarm.net"


class SectorError(Exception):
    """Base exception for Sector Alarm API errors."""


class RateLimitedError(SectorError):
    """Raised when Sector Alarm responds with HTTP 429 Too Many Requests."""

    def __init__(self, message: str = "RATE_LIMITED"):
        super().__init__(message)


class UnauthorizedError(SectorError):
    """Raised when Sector Alarm responds with HTTP 401/403 (expired or invalid token)."""

    def __init__(self, message: str = "UNAUTHORIZED"):
        super().__init__(message)


class SectorAlarmAPI:
    """Async client for the Sector Alarm MyPages API."""

    def __init__(self, email: str, password: str, panel_id: str, token: Optional[str] = None):
        self.email = email
        self.password = password
        self.panel_id = str(panel_id)
        self.access_token: Optional[str] = None
        self.session: Optional[aiohttp.ClientSession] = None
        self.headers: dict[str, str] = {
            "Accept": "application/json",
            "Content-Type": "application/json",
        }
        self.last_error: Optional[str] = None
        self.last_panel_status: Optional[dict[str, Any]] = None
        self._use_v1_temps = False
        self._use_v1_humidity = False
        self._humidity_unsupported = False
        self._pending_request_count = 0

        if token:
            self._update_headers(token)

    def _update_headers(self, token: Optional[str]) -> None:
        self.access_token = token or None
        self.headers = {
            "Accept": "application/json",
            "Content-Type": "application/json",
        }
        if self.access_token:
            self.headers["Authorization"] = f"Bearer {self.access_token}"

    def reset_endpoint_cache(self) -> None:
        """Resets cached v1/v2 endpoint preferences (e.g. on manual force update)."""
        self._use_v1_temps = False
        self._use_v1_humidity = False
        self._humidity_unsupported = False

    def consume_request_count(self) -> int:
        """Returns and resets the number of HTTP requests made since last call."""
        count = self._pending_request_count
        self._pending_request_count = 0
        return count

    async def ensure_session(self) -> None:
        if self.session is None or self.session.closed:
            self.session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30))

    async def login(self, force: bool = False) -> str:
        """
        Authenticates against Sector Alarm.
        Returns: "SUCCESS", "2FA_REQUIRED", "RATE_LIMITED", or "FAILED".
        """
        if not self.email or not self.password:
            self.last_error = "Missing Sector Alarm email or password."
            _LOGGER.error(self.last_error)
            return "FAILED"

        _LOGGER.info(f"Starting Login for {self.email} (Force={force})...")
        await self.ensure_session()

        # 1. Validate existing token first unless forced
        if not force and self.access_token:
            _LOGGER.debug("Checking existing token before logging in...")
            val_res = await self.validate_token()
            if val_res == "SUCCESS":
                _LOGGER.info("Existing token is valid. Skipping login.")
                self.last_error = None
                return "SUCCESS"
            if val_res == "RATE_LIMITED":
                _LOGGER.warning("Token check hit 429 rate limit.")
                self.last_error = "Sector Alarm API rate limit reached during token validation."
                return "RATE_LIMITED"
            if val_res == "ERROR":
                _LOGGER.warning("Transient error validating existing token; deferring re-login.")
                return "FAILED"
            _LOGGER.info("Existing token is invalid or expired; performing fresh login.")

        # 2. Perform fresh login
        url = f"{API_URL}/api/Login/Login"
        payload = {"userId": self.email, "password": self.password}

        try:
            _LOGGER.debug(f"POST {url}")
            assert self.session is not None
            async with request_timeout(15):
                async with self.session.post(url, json=payload) as response:
                    _LOGGER.debug(f"Login Response Status: {response.status}")

                    if response.status == 429:
                        self.last_error = "Login rate-limited by Sector Alarm (HTTP 429)."
                        _LOGGER.warning(self.last_error)
                        return "RATE_LIMITED"

                    self._pending_request_count += 1

                    if response.status == 200:
                        data = await response.json(content_type=None)
                        token = None
                        if isinstance(data, dict):
                            token = data.get("AuthorizationToken") or data.get("authorizationToken")
                        if not token:
                            self.last_error = "Login returned HTTP 200 without an AuthorizationToken."
                            _LOGGER.error(self.last_error)
                            return "FAILED"
                        _LOGGER.info("Login 200 OK. Token received.")
                        self._update_headers(token)
                        self.last_error = None
                        return "SUCCESS"

                    if response.status == 204:
                        _LOGGER.info("Login 204 No Content. 2FA Triggered (SMS/email code sent).")
                        self.last_error = None
                        return "2FA_REQUIRED"

                    if response.status == 401:
                        self.last_error = "Login unauthorized (HTTP 401). Verify password or trigger 2FA."
                        _LOGGER.error(self.last_error)
                        return "FAILED"

                    body_preview = (await response.text())[:300]
                    self.last_error = f"Login failed with HTTP {response.status}."
                    _LOGGER.error(f"Login Failed. Status: {response.status}, Body: {body_preview}")
                    return "FAILED"

        except Exception as exc:
            self.last_error = f"Login request error: {exc}"
            _LOGGER.error(f"Login Exception: {exc}")
            return "FAILED"

    async def validate_2fa(self, code: str) -> bool:
        """Submits a 2FA verification code without logging the code itself."""
        clean_code = str(code or "").strip()
        if not clean_code:
            self.last_error = "2FA verification code cannot be empty."
            return False

        _LOGGER.info("Submitting 2FA verification code...")
        await self.ensure_session()

        url = f"{API_URL}/api/Login/ValidateTwoWayVerificationCode"
        payload = {
            "UserId": self.email,
            "Password": self.password,
            "Code": clean_code,
        }

        try:
            assert self.session is not None
            async with request_timeout(15):
                async with self.session.post(url, json=payload) as response:
                    _LOGGER.debug(f"Validate 2FA Status: {response.status}")
                    if response.status == 429:
                        self.last_error = "2FA verification rate-limited (HTTP 429)."
                        _LOGGER.warning(self.last_error)
                        return False

                    self._pending_request_count += 1

                    if response.status == 200:
                        data = await response.json(content_type=None)
                        token = data.get("AuthorizationToken") if isinstance(data, dict) else None
                        if token:
                            _LOGGER.info("2FA Success! Authorization token obtained.")
                            self._update_headers(token)
                            self.last_error = None
                            return True
                        self.last_error = "2FA response succeeded without returning a token."
                        _LOGGER.error(self.last_error)
                        return False

                    body_preview = (await response.text())[:300]
                    self.last_error = f"2FA verification rejected (HTTP {response.status})."
                    _LOGGER.error(f"2FA Failed (HTTP {response.status}): {body_preview}")
        except Exception as exc:
            self.last_error = f"2FA verification error: {exc}"
            _LOGGER.error(f"2FA Exception: {exc}")
        return False

    async def validate_token(self) -> str:
        """
        Validates the current bearer token via GetPanelStatus.
        Returns: "SUCCESS", "INVALID", "RATE_LIMITED", or "ERROR".
        """
        if not self.access_token:
            return "INVALID"
        try:
            res = await self.get_panel_status()
            if res is not None:
                if isinstance(res, dict):
                    self.last_panel_status = res
                return "SUCCESS"
            return "ERROR"
        except RateLimitedError:
            return "RATE_LIMITED"
        except UnauthorizedError:
            return "INVALID"
        except Exception as exc:
            _LOGGER.error(f"Token validation error: {exc}")
            return "ERROR"

    async def get_panel_status(self) -> Any:
        res = await self._get(f"{API_URL}/api/panel/GetPanelStatus?panelId={self.panel_id}")
        if isinstance(res, dict):
            self.last_panel_status = res
        return res

    async def get_temperatures(self) -> Any:
        if not self._use_v1_temps:
            res, status = await self._request(
                "POST",
                f"{API_URL}/api/v2/housecheck/temperatures",
                payload={"PanelId": self.panel_id},
            )
            if res is not None:
                return res
            if status not in (404, 405):
                return None

        v1_res, v1_status = await self._request(
            "GET",
            f"{API_URL}/api/panel/GetTemperatures?panelId={self.panel_id}",
        )
        if v1_res is not None:
            self._use_v1_temps = True
        elif v1_status == 404:
            return []
        return v1_res

    async def get_humidity(self) -> Any:
        if self._humidity_unsupported:
            return []

        v2_status = None
        if not self._use_v1_humidity:
            res, v2_status = await self._request(
                "GET",
                f"{API_URL}/api/housecheck/panels/{self.panel_id}/humidity",
            )
            if res is not None:
                return res
            if v2_status not in (404, 405):
                return None

        v1_res, v1_status = await self._request(
            "GET",
            f"{API_URL}/api/panel/GetHumidity?panelId={self.panel_id}",
        )
        if v1_res is not None:
            self._use_v1_humidity = True
            return v1_res

        if v2_status in (404, 405, None) and v1_status in (404, 405):
            _LOGGER.info("Panel does not expose humidity endpoints; skipping until next forced refresh.")
            self._humidity_unsupported = True
            return []

        return None

    async def get_logs(self) -> Any:
        return await self._get(f"{API_URL}/api/panel/GetLogs?panelId={self.panel_id}")

    async def arm_system(self, code: str, mode: str = "Total") -> Any:
        cmd_map = {"Total": "Arm", "Partial": "PartialArm", "Disarm": "Disarm"}
        cmd = cmd_map.get(mode)
        if not cmd:
            _LOGGER.error(f"Unsupported arm mode requested: {mode}")
            return False
        res = await self._post(
            f"{API_URL}/api/panel/{cmd}",
            {"PanelCode": str(code), "PanelId": self.panel_id},
        )
        return bool(res)

    async def _request(
        self,
        method: str,
        url: str,
        payload: Optional[dict[str, Any]] = None,
    ) -> tuple[Any, Optional[int]]:
        await self.ensure_session()
        assert self.session is not None
        try:
            async with request_timeout(20):
                req_kwargs: dict[str, Any] = {"headers": self.headers}
                if payload is not None:
                    req_kwargs["json"] = payload

                async with self.session.request(method, url, **req_kwargs) as resp:
                    status = resp.status
                    if status == 429:
                        _LOGGER.warning(f"{method} {url} failed: 429 Rate Limited")
                        raise RateLimitedError()

                    self._pending_request_count += 1

                    if status == 200:
                        text = await resp.text()
                        if not text.strip():
                            return True, status
                        try:
                            return json.loads(text), status
                        except json.JSONDecodeError as exc:
                            _LOGGER.warning(f"Non-JSON 200 body from {url}: {exc}")
                            return True, status

                    if status == 204:
                        return True, status

                    if status in (401, 403):
                        _LOGGER.warning(f"{method} {url} failed: {status} Unauthorized")
                        self._update_headers(None)
                        raise UnauthorizedError()

                    if status in (404, 405):
                        _LOGGER.debug(f"{method} {url} returned {status}")
                        return None, status

                    _LOGGER.error(f"{method} {url} failed with HTTP {status}")
                    return None, status

        except (RateLimitedError, UnauthorizedError):
            raise
        except Exception as exc:
            self.last_error = f"{method} error ({url}): {exc}"
            _LOGGER.error(f"{method} Error {url}: {exc}")
            return None, None

    async def _get(self, url: str) -> Any:
        data, _ = await self._request("GET", url)
        return data

    async def _post(self, url: str, payload: dict[str, Any]) -> Any:
        data, _ = await self._request("POST", url, payload=payload)
        return data

    async def close(self) -> None:
        if self.session and not self.session.closed:
            await self.session.close()
