"""Public exports for the S-01 McDermott LibCal availability scraper package."""

from __future__ import annotations

import importlib
from typing import Any

from .diff import diff_snapshots
from .models import (
    MAX_DEFAULT_RETRY_AFTER_SECONDS,
    MAX_RESPONSE_BYTES_LIMIT,
    MAX_TIMEOUT_SECONDS,
    VALID_CONFIRMATION_STATUSES,
    AvailabilitySnapshot,
    ConfirmationResult,
    FetchError,
    LiveSourceConfig,
    ParseError,
    RateLimitError,
    ReadHealth,
    RedirectError,
    Room,
    ScraperError,
    Slot,
    SlotOpening,
    SourcePolicyError,
    ValidationError,
)
from .parser import (
    ALLOWED_BOOKING_HOSTS,
    DEFAULT_BASE_URL,
    parse_public_sample,
    parse_rooms_html,
    parse_slots_json,
)

_LAZY_EXPORTS: dict[str, tuple[str, str]] = {
    "HARD_MAX_REQUESTS_PER_MINUTE": (".limiter", "HARD_MAX_REQUESTS_PER_MINUTE"),
    "WINDOW_SECONDS": (".limiter", "WINDOW_SECONDS"),
    "RollingRateLimiter": (".limiter", "RollingRateLimiter"),
    "parse_retry_after": (".limiter", "parse_retry_after"),
    "HttpResponse": (".client", "HttpResponse"),
    "AvailabilityScraper": (".client", "AvailabilityScraper"),
    "validate_live_url": (".client", "validate_live_url"),
}

__all__ = [
    "ALLOWED_BOOKING_HOSTS",
    "AvailabilityScraper",
    "AvailabilitySnapshot",
    "ConfirmationResult",
    "DEFAULT_BASE_URL",
    "FetchError",
    "HARD_MAX_REQUESTS_PER_MINUTE",
    "HttpResponse",
    "LiveSourceConfig",
    "MAX_DEFAULT_RETRY_AFTER_SECONDS",
    "MAX_RESPONSE_BYTES_LIMIT",
    "MAX_TIMEOUT_SECONDS",
    "ParseError",
    "RateLimitError",
    "ReadHealth",
    "RedirectError",
    "RollingRateLimiter",
    "Room",
    "ScraperError",
    "Slot",
    "SlotOpening",
    "SourcePolicyError",
    "VALID_CONFIRMATION_STATUSES",
    "ValidationError",
    "WINDOW_SECONDS",
    "diff_snapshots",
    "parse_public_sample",
    "parse_retry_after",
    "parse_rooms_html",
    "parse_slots_json",
    "validate_live_url",
]


def __getattr__(name: str) -> Any:
    target = _LAZY_EXPORTS.get(name)
    if target is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    module_name, attr_name = target
    module = importlib.import_module(module_name, __name__)
    value = getattr(module, attr_name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(_LAZY_EXPORTS))
