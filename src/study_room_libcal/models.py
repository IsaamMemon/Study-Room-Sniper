"""Core immutable domain models and exceptions for the S-01 LibCal scraper.

Python 3.11 standard library only (compatible with ``python -S`` on Windows).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone, tzinfo
import math
import re
from typing import Any
from urllib.parse import SplitResult, urlsplit


class ScraperError(Exception):
    """Base exception for all S-01 scraper failures."""


class ParseError(ScraperError):
    """Raised when HTML, embedded JS literals, or JSON payloads are malformed."""


class ValidationError(ScraperError):
    """Raised when parsed values or configuration fail schema or invariant checks."""


class AmbiguousLocalTimeError(ValidationError):
    """Raised when a naive local time is repeated or skipped at a DST change."""


class SourcePolicyError(ScraperError):
    """Raised when a live read violates source approval, URL, or credential policy."""


class RedirectError(ScraperError):
    """Raised when an HTTP response attempts a 3xx redirect (fail closed)."""


class RateLimitError(ScraperError):
    """Raised when the shared rolling-minute rate limit or cooldown blocks a request."""

    def __init__(
        self,
        message: str = "Rate limit exceeded",
        retry_after_seconds: float | None = None,
        *,
        is_upstream_429: bool = False,
    ) -> None:
        super().__init__(message)
        if retry_after_seconds is not None and (
            not isinstance(retry_after_seconds, (int, float))
            or isinstance(retry_after_seconds, bool)
            or not math.isfinite(retry_after_seconds)
            or retry_after_seconds < 0
        ):
            raise ValidationError(
                "retry_after_seconds must be a finite non-negative number or None, "
                f"got {retry_after_seconds!r}"
            )
        _require_bool(is_upstream_429, "is_upstream_429")
        self.retry_after_seconds: float | None = (
            None if retry_after_seconds is None else float(retry_after_seconds)
        )
        self.is_upstream_429: bool = is_upstream_429


class FetchError(ScraperError):
    """Raised when an HTTP transport, status, content-type, or size check fails."""


VALID_CONFIRMATION_STATUSES: frozenset[str] = frozenset(
    {"confirmed", "unavailable", "missing", "deferred", "error"}
)

MAX_TIMEOUT_SECONDS: float = 300.0
MAX_RESPONSE_BYTES_LIMIT: int = 50_000_000
MAX_DEFAULT_RETRY_AFTER_SECONDS: float = 86_400.0

_ASCII_HOSTNAME_LABEL_RE = re.compile(
    r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$",
    re.ASCII,
)

_ISO_DATETIME_RE = re.compile(
    r"\d{4}-\d{2}-\d{2}[Tt ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?"
    r"(?:[Zz]|[+-]\d{2}:?[0-5]\d)?",
    re.ASCII,
)


def _require_bool(value: Any, name: str) -> bool:
    if not isinstance(value, bool):
        raise ValidationError(f"{name} must be a bool, got {type(value).__name__}")
    return value


def _require_strict_int(
    value: Any,
    name: str,
    *,
    min_value: int | None = None,
    max_value: int | None = None,
) -> int:
    if not isinstance(value, int) or isinstance(value, bool):
        raise ValidationError(f"{name} must be an int, got {type(value).__name__}")
    if min_value is not None and value < min_value:
        raise ValidationError(f"{name} must be >= {min_value}, got {value}")
    if max_value is not None and value > max_value:
        raise ValidationError(f"{name} must be <= {max_value}, got {value}")
    return value


def _require_positive_number(
    value: Any,
    name: str,
    *,
    max_value: float | None = None,
) -> float:
    if (
        not isinstance(value, (int, float))
        or isinstance(value, bool)
        or not math.isfinite(value)
        or value <= 0
    ):
        raise ValidationError(f"{name} must be a finite positive number, got {value!r}")
    result = float(value)
    if max_value is not None and result > max_value:
        raise ValidationError(f"{name} must be <= {max_value}, got {value!r}")
    return result


def _require_non_empty_str(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValidationError(f"{name} must be a non-empty string")
    return value


def _require_safe_display_text(value: Any, name: str) -> str:
    text = _require_non_empty_str(value, name)
    for ch in text:
        code = ord(ch)
        if code < 0x20 or code == 0x7F:
            raise ValidationError(f"{name} must not contain control characters")
        if 0xD800 <= code <= 0xDFFF:
            raise ValidationError(f"{name} must not contain lone UTF-16 surrogates")
    return text


def _require_aware_datetime(value: Any, name: str) -> datetime:
    if (
        not isinstance(value, datetime)
        or value.tzinfo is None
        or value.utcoffset() is None
    ):
        raise ValidationError(f"{name} must be an offset-aware datetime")
    return value


def _parse_iso_datetime(
    raw: object,
    name: str,
    *,
    default_tz: tzinfo | None = None,
) -> datetime:
    if not isinstance(raw, str) or not _ISO_DATETIME_RE.fullmatch(raw):
        raise ValidationError(f"{name} must be an ISO-8601 datetime: {raw!r}")
    normalized = f"{raw[:-1]}Z" if raw.endswith("z") else raw
    try:
        value = datetime.fromisoformat(normalized)
    except ValueError as exc:
        raise ValidationError(f"{name} has an invalid ISO-8601 datetime: {raw!r}") from exc
    if value.tzinfo is None:
        if default_tz is None:
            raise ValidationError(f"{name} must include an explicit UTC offset")
        local = value.replace(tzinfo=default_tz)
        offset = local.utcoffset()
        if offset is None or offset != local.replace(fold=1).utcoffset():
            raise AmbiguousLocalTimeError(
                f"{name} requires an explicit UTC offset at a time change"
            )
        value = value.replace(tzinfo=timezone(offset))
    try:
        value.astimezone(timezone.utc)
    except (OverflowError, ValueError) as exc:
        raise ValidationError(f"{name} is outside the supported UTC calendar") from exc
    return value


def _validate_hostname(host: Any) -> str:
    """Validate a strict lowercase printable-ASCII RFC 1035/1123 LDH hostname."""
    if not isinstance(host, str) or not host:
        raise ValidationError("allowed_hosts entries must be non-empty strings")
    if len(host) > 253:
        raise ValidationError(f"Hostname exceeds 253 characters: {host!r}")
    if not host.isascii():
        raise ValidationError(f"Hostname must be printable ASCII: {host!r}")
    if host != host.lower():
        raise ValidationError(f"Hostname must be lowercase: {host!r}")
    labels = host.split(".")
    for label in labels:
        if not _ASCII_HOSTNAME_LABEL_RE.fullmatch(label):
            raise ValidationError(f"Hostname is not a valid ASCII LDH hostname: {host!r}")
    return host


def _split_url(value: str, name: str) -> SplitResult:
    try:
        return urlsplit(value)
    except ValueError as exc:
        raise ValidationError(f"{name} is a malformed URL") from exc


def _require_https_booking_url(value: Any, name: str = "booking_url") -> str:
    if not isinstance(value, str) or not value:
        raise ValidationError(f"{name} must be a non-empty HTTPS URL")
    for ch in value:
        code = ord(ch)
        if code < 0x21 or code > 0x7E or ch in "\\?#":
            raise ValidationError(f"{name} contains forbidden characters: {value!r}")
    parsed = _split_url(value, name)
    if parsed.scheme.lower() != "https" or not parsed.netloc:
        raise ValidationError(f"{name} must be an HTTPS URL with a host: {value!r}")
    if "@" in parsed.netloc or parsed.username is not None or parsed.password is not None:
        raise ValidationError(f"{name} must not contain userinfo")
    if ":" in parsed.netloc:
        raise ValidationError(f"{name} must not specify a port or IPv6 literal: {value!r}")
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValidationError(f"{name} has an invalid port: {value!r}") from exc
    if port is not None:
        raise ValidationError(f"{name} must not specify a port: {value!r}")
    host = (parsed.hostname or "").lower()
    _validate_hostname(host)
    if parsed.netloc.lower() != host:
        raise ValidationError(f"{name} netloc must match lowercase hostname: {value!r}")
    if parsed.query or parsed.fragment:
        raise ValidationError(f"{name} must not contain query or fragment: {value!r}")
    if not parsed.path.startswith("/"):
        raise ValidationError(f"{name} must contain an absolute path: {value!r}")
    return value


@dataclass(frozen=True)
class Room:
    """Normalized study room metadata extracted from the public LibCal page."""

    room_id: int
    name: str
    capacity: int
    lid: int
    gid: int
    booking_url: str
    active: bool = True

    def __post_init__(self) -> None:
        _require_strict_int(self.room_id, "room_id", min_value=1)
        _require_safe_display_text(self.name, "name")
        _require_strict_int(self.capacity, "capacity", min_value=1)
        _require_strict_int(self.lid, "lid", min_value=1)
        _require_strict_int(self.gid, "gid", min_value=0)
        _require_https_booking_url(self.booking_url, "booking_url")
        _require_bool(self.active, "active")

    def to_dict(self) -> dict[str, Any]:
        return {
            "room_id": self.room_id,
            "name": self.name,
            "capacity": self.capacity,
            "lid": self.lid,
            "gid": self.gid,
            "booking_url": self.booking_url,
            "active": self.active,
        }


@dataclass(frozen=True)
class Slot:
    """Normalized room availability slot for a single time interval."""

    room_id: int
    room_name: str
    capacity: int
    start: datetime
    end: datetime
    bookable: bool
    checked_at: datetime
    booking_url: str
    raw_class_name: str | None = None

    def __post_init__(self) -> None:
        _require_strict_int(self.room_id, "room_id", min_value=1)
        _require_safe_display_text(self.room_name, "room_name")
        _require_strict_int(self.capacity, "capacity", min_value=1)
        _require_aware_datetime(self.start, "start")
        _require_aware_datetime(self.end, "end")
        if self.end <= self.start:
            raise ValidationError("Slot end must be strictly after start")
        _require_bool(self.bookable, "bookable")
        _require_aware_datetime(self.checked_at, "checked_at")
        _require_https_booking_url(self.booking_url, "booking_url")
        if self.raw_class_name is not None:
            if not isinstance(self.raw_class_name, str):
                raise ValidationError(
                    f"raw_class_name must be str or None, got {type(self.raw_class_name).__name__}"
                )
            if self.raw_class_name != "":
                if not self.raw_class_name.strip():
                    raise ValidationError("raw_class_name must not be whitespace-only")
                if self.bookable:
                    raise ValidationError(
                        "Slot with non-empty raw_class_name cannot have bookable=True"
                    )

    @property
    def key(self) -> tuple[int, datetime, datetime]:
        """Canonical identity key using offset-aware instant equality."""
        return (self.room_id, self.start, self.end)

    def to_dict(self) -> dict[str, Any]:
        return {
            "room_id": self.room_id,
            "room_name": self.room_name,
            "capacity": self.capacity,
            "start": self.start.isoformat(),
            "end": self.end.isoformat(),
            "bookable": self.bookable,
            "checked_at": self.checked_at.isoformat(),
            "booking_url": self.booking_url,
            "raw_class_name": self.raw_class_name,
        }


@dataclass(frozen=True)
class AvailabilitySnapshot:
    """Complete immutable room and slot availability reading for one cycle."""

    checked_at: datetime
    rooms: tuple[Room, ...]
    slots: tuple[Slot, ...]
    source_id: str = "fixture"

    def __post_init__(self) -> None:
        _require_aware_datetime(self.checked_at, "checked_at")
        _require_non_empty_str(self.source_id, "source_id")
        if not isinstance(self.rooms, tuple):
            raise ValidationError("rooms must be a tuple of Room instances")
        seen_rooms: set[int] = set()
        for room in self.rooms:
            if not isinstance(room, Room):
                raise ValidationError(
                    f"rooms must contain Room instances, got {type(room).__name__}"
                )
            if room.room_id in seen_rooms:
                raise ValidationError(f"Duplicate room_id in snapshot: {room.room_id}")
            seen_rooms.add(room.room_id)
        if not isinstance(self.slots, tuple):
            raise ValidationError("slots must be a tuple of Slot instances")
        seen_slots: set[tuple[int, datetime, datetime]] = set()
        for slot in self.slots:
            if not isinstance(slot, Slot):
                raise ValidationError(
                    f"slots must contain Slot instances, got {type(slot).__name__}"
                )
            if slot.room_id not in seen_rooms:
                raise ValidationError(
                    f"Slot references unknown room_id not in snapshot rooms: {slot.room_id}"
                )
            if slot.key in seen_slots:
                raise ValidationError(f"Duplicate slot key in snapshot: {slot.key}")
            seen_slots.add(slot.key)

    def room_map(self) -> dict[int, Room]:
        """Return a mapping of ``room_id`` to ``Room``."""
        return {room.room_id: room for room in self.rooms}

    def slot_map(self) -> dict[tuple[int, datetime, datetime], Slot]:
        """Return a mapping of canonical slot key ``(room_id, start, end)`` to ``Slot``."""
        return {slot.key: slot for slot in self.slots}

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable representation of this snapshot."""
        return {
            "checked_at": self.checked_at.isoformat(),
            "source_id": self.source_id,
            "rooms": [room.to_dict() for room in self.rooms],
            "slots": [slot.to_dict() for slot in self.slots],
        }

    def to_prototype_payload(self) -> dict[str, list[dict[str, Any]]]:
        """Return a watch-service cycle import dictionary containing ``rooms`` and ``slots``."""
        return {
            "rooms": [
                {
                    "source_room_id": str(room.room_id),
                    "name": room.name,
                    "capacity": room.capacity,
                    "active": room.active,
                }
                for room in self.rooms
            ],
            "slots": [
                {
                    "room_id": str(slot.room_id),
                    "slot_start": slot.start.isoformat(),
                    "slot_end": slot.end.isoformat(),
                    "is_free": slot.bookable,
                }
                for slot in self.slots
            ],
        }


@dataclass(frozen=True)
class SlotOpening:
    """Observed conservative transition of a slot from unavailable to bookable."""

    room_id: int
    room_name: str
    capacity: int
    start: datetime
    end: datetime
    booking_url: str
    observed_at: datetime
    previous_checked_at: datetime

    def __post_init__(self) -> None:
        _require_strict_int(self.room_id, "room_id", min_value=1)
        _require_safe_display_text(self.room_name, "room_name")
        _require_strict_int(self.capacity, "capacity", min_value=1)
        _require_aware_datetime(self.start, "start")
        _require_aware_datetime(self.end, "end")
        if self.end <= self.start:
            raise ValidationError("SlotOpening end must be strictly after start")
        _require_https_booking_url(self.booking_url, "booking_url")
        _require_aware_datetime(self.observed_at, "observed_at")
        _require_aware_datetime(self.previous_checked_at, "previous_checked_at")
        if self.observed_at < self.previous_checked_at:
            raise ValidationError(
                "SlotOpening observed_at must not precede previous_checked_at"
            )

    @property
    def key(self) -> tuple[int, datetime, datetime]:
        return (self.room_id, self.start, self.end)

    def to_dict(self) -> dict[str, Any]:
        return {
            "room_id": self.room_id,
            "room_name": self.room_name,
            "capacity": self.capacity,
            "start": self.start.isoformat(),
            "end": self.end.isoformat(),
            "booking_url": self.booking_url,
            "observed_at": self.observed_at.isoformat(),
            "previous_checked_at": self.previous_checked_at.isoformat(),
        }


@dataclass(frozen=True)
class ReadHealth:
    """PII-free operator health summary for availability polling (FR-14)."""

    last_successful_read_at: datetime | None
    failed_reads_last_hour: int
    last_error_type: str | None
    total_successful_reads: int
    total_failed_reads: int
    in_cooldown_until_monotonic: float | None = None

    def __post_init__(self) -> None:
        if self.last_successful_read_at is not None:
            _require_aware_datetime(self.last_successful_read_at, "last_successful_read_at")
        _require_strict_int(self.failed_reads_last_hour, "failed_reads_last_hour", min_value=0)
        if self.last_error_type is not None:
            _require_non_empty_str(self.last_error_type, "last_error_type")
        _require_strict_int(self.total_successful_reads, "total_successful_reads", min_value=0)
        _require_strict_int(self.total_failed_reads, "total_failed_reads", min_value=0)
        if self.in_cooldown_until_monotonic is not None:
            if (
                not isinstance(self.in_cooldown_until_monotonic, (int, float))
                or isinstance(self.in_cooldown_until_monotonic, bool)
                or not math.isfinite(self.in_cooldown_until_monotonic)
            ):
                raise ValidationError(
                    "in_cooldown_until_monotonic must be a finite float or None"
                )

    def to_dict(self) -> dict[str, Any]:
        return {
            "last_successful_read_at": (
                None
                if self.last_successful_read_at is None
                else self.last_successful_read_at.isoformat()
            ),
            "failed_reads_last_hour": self.failed_reads_last_hour,
            "last_error_type": self.last_error_type,
            "total_successful_reads": self.total_successful_reads,
            "total_failed_reads": self.total_failed_reads,
            "in_cooldown_until_monotonic": self.in_cooldown_until_monotonic,
        }


@dataclass(frozen=True)
class ConfirmationResult:
    """Fail-closed outcome of a fresh pre-alert slot confirmation read (FR-05, ADR-02)."""

    room_id: int
    start: datetime
    end: datetime
    confirmed_bookable: bool
    status: str
    checked_at: datetime | None = None
    error_type: str | None = None

    def __post_init__(self) -> None:
        _require_strict_int(self.room_id, "room_id", min_value=1)
        _require_aware_datetime(self.start, "start")
        _require_aware_datetime(self.end, "end")
        if self.end <= self.start:
            raise ValidationError("ConfirmationResult end must be strictly after start")
        _require_bool(self.confirmed_bookable, "confirmed_bookable")
        if not isinstance(self.status, str) or self.status not in VALID_CONFIRMATION_STATUSES:
            raise ValidationError(
                f"status must be one of {sorted(VALID_CONFIRMATION_STATUSES)}, got {self.status!r}"
            )
        expected_confirmed = self.status == "confirmed"
        if self.confirmed_bookable is not expected_confirmed:
            raise ValidationError(
                "confirmed_bookable must be True if and only if status == 'confirmed'"
            )
        if self.checked_at is not None:
            _require_aware_datetime(self.checked_at, "checked_at")
        if self.error_type is not None:
            _require_non_empty_str(self.error_type, "error_type")

    def to_dict(self) -> dict[str, Any]:
        return {
            "room_id": self.room_id,
            "start": self.start.isoformat(),
            "end": self.end.isoformat(),
            "confirmed_bookable": self.confirmed_bookable,
            "status": self.status,
            "checked_at": None if self.checked_at is None else self.checked_at.isoformat(),
            "error_type": self.error_type,
        }


@dataclass(frozen=True)
class LiveSourceConfig:
    """Configuration for optional read-only live LibCal polling (OFF by default)."""

    enabled: bool = False
    library_approved: bool = False
    allowed_hosts: tuple[str, ...] = ("libcal.utdallas.edu",)
    page_url: str | None = None
    slots_url: str | None = None
    max_requests_per_minute: int = 20
    timeout_seconds: float = 10.0
    max_response_bytes: int = 2_000_000
    default_retry_after_seconds: float = 60.0
    slots_format: str = "json-feed"
    expected_room_ids: tuple[int, ...] = ()
    grid_naive_local: bool = False
    ignore_unlisted_grid_rooms: bool = False
    ignored_room_ids: tuple[int, ...] = ()
    allow_known_room_toggles: bool = False

    def __post_init__(self) -> None:
        _require_bool(self.enabled, "enabled")
        _require_bool(self.library_approved, "library_approved")
        if not isinstance(self.allowed_hosts, tuple) or len(self.allowed_hosts) == 0:
            raise ValidationError("allowed_hosts must be a non-empty tuple of lowercase hostnames")
        for host in self.allowed_hosts:
            _validate_hostname(host)
        if self.page_url is not None:
            _require_non_empty_str(self.page_url, "page_url")
        if self.slots_url is not None:
            _require_non_empty_str(self.slots_url, "slots_url")
        if self.slots_format not in ("json-feed", "libcal-grid"):
            raise ValidationError("slots_format must be json-feed or libcal-grid")
        if not isinstance(self.expected_room_ids, tuple):
            raise ValidationError("expected_room_ids must be a tuple of positive room IDs")
        for room_id in self.expected_room_ids:
            _require_strict_int(room_id, "expected_room_ids entry", min_value=1)
        if len(set(self.expected_room_ids)) != len(self.expected_room_ids):
            raise ValidationError("expected_room_ids must not contain duplicates")
        _require_bool(self.grid_naive_local, "grid_naive_local")
        _require_bool(self.ignore_unlisted_grid_rooms, "ignore_unlisted_grid_rooms")
        _require_bool(self.allow_known_room_toggles, "allow_known_room_toggles")
        if not isinstance(self.ignored_room_ids, tuple):
            raise ValidationError("ignored_room_ids must be a tuple of positive room IDs")
        for room_id in self.ignored_room_ids:
            _require_strict_int(room_id, "ignored_room_ids entry", min_value=1)
        if len(set(self.ignored_room_ids)) != len(self.ignored_room_ids):
            raise ValidationError("ignored_room_ids must not contain duplicates")
        if self.expected_room_ids and self.ignored_room_ids:
            overlap = set(self.expected_room_ids).intersection(self.ignored_room_ids)
            if overlap:
                raise ValidationError(
                    f"ignored_room_ids must be disjoint from expected_room_ids: {sorted(overlap)}"
                )
        if self.allow_known_room_toggles and not self.expected_room_ids:
            raise ValidationError(
                "allow_known_room_toggles requires non-empty expected_room_ids"
            )
        if self.slots_format != "libcal-grid" and (
            self.ignore_unlisted_grid_rooms
            or self.ignored_room_ids
            or self.allow_known_room_toggles
        ):
            raise ValidationError(
                "ignore_unlisted_grid_rooms, ignored_room_ids, and allow_known_room_toggles "
                "require slots_format='libcal-grid'"
            )
        _require_strict_int(
            self.max_requests_per_minute,
            "max_requests_per_minute",
            min_value=1,
            max_value=20,
        )
        _require_positive_number(
            self.timeout_seconds,
            "timeout_seconds",
            max_value=MAX_TIMEOUT_SECONDS,
        )
        _require_strict_int(
            self.max_response_bytes,
            "max_response_bytes",
            min_value=1,
            max_value=MAX_RESPONSE_BYTES_LIMIT,
        )
        _require_positive_number(
            self.default_retry_after_seconds,
            "default_retry_after_seconds",
            max_value=MAX_DEFAULT_RETRY_AFTER_SECONDS,
        )
