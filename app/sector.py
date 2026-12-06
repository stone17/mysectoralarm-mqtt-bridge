"""Backwards-compatible re-export for SectorAlarmAPI."""

from app.backend.sector_client import (
    API_URL,
    RateLimitedError,
    SectorAlarmAPI,
    SectorError,
    UnauthorizedError,
)

__all__ = [
    "API_URL",
    "SectorAlarmAPI",
    "SectorError",
    "RateLimitedError",
    "UnauthorizedError",
]
