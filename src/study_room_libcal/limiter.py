"""Shared rolling-minute rate limiter and Retry-After parser for S-01.

Enforces QR-05 (<= 20 requests in any rolling 60-second window across all
outbound traffic: scheduled polls, fresh confirmations, and retries) and
ADR-02 (per-kind reservation of budget for scheduled polls under load).

Python 3.11 standard library only (compatible with ``python -S`` on Windows).
"""

from __future__ import annotations

from collections import deque
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import math
import re
import threading
import time
from typing import Callable

from .models import RateLimitError, ValidationError


HARD_MAX_REQUESTS_PER_MINUTE: int = 20
WINDOW_SECONDS: float = 60.0
MIN_RETRY_AFTER_SECONDS: float = 1.0
MAX_RETRY_AFTER_SECONDS: float = 86400.0
VALID_REQUEST_KINDS: frozenset[str] = frozenset({"poll", "confirm", "retry"})

_NON_NEGATIVE_DECIMAL_RE = re.compile(r"^[0-9]+(?:\.[0-9]+)?$", re.ASCII)


def _require_aware_datetime(value: object, name: str) -> datetime:
    if (
        not isinstance(value, datetime)
        or value.tzinfo is None
        or value.utcoffset() is None
    ):
        raise ValidationError(f"{name} must be an offset-aware datetime")
    return value


def _require_strict_int(
    value: object,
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


def _require_positive_number(value: object, name: str) -> float:
    if (
        not isinstance(value, (int, float))
        or isinstance(value, bool)
        or not math.isfinite(value)
        or value <= 0
    ):
        raise ValidationError(f"{name} must be a finite positive number, got {value!r}")
    return float(value)


def _validate_kind(kind: object) -> str:
    if not isinstance(kind, str) or kind not in VALID_REQUEST_KINDS:
        raise ValidationError(
            f"kind must be one of {sorted(VALID_REQUEST_KINDS)}, got {kind!r}"
        )
    return kind


def parse_retry_after(
    header_value: str | None,
    *,
    now_utc: datetime,
    default_seconds: float = 60.0,
    max_seconds: float = MAX_RETRY_AFTER_SECONDS,
) -> float:
    """Parse an HTTP ``Retry-After`` header conservatively into bounded positive seconds.

    Supports non-negative ASCII numeric delta-seconds and RFC 9110 HTTP-date
    values with explicit timezone/offset via ``email.utils.parsedate_to_datetime``.
    Missing, negative, NaN, inf, naive/unknown-timezone, overflow, or malformed
    values fall back conservatively to ``default_seconds`` (capped at ``max_seconds``).
    Valid parsed values are clamped to ``[min(MIN_RETRY_AFTER_SECONDS, fallback), max_seconds]``
    so HTTP 429 never triggers sub-second spin-retries or unbounded cooldowns.
    """
    aware_now = _require_aware_datetime(now_utc, "now_utc")
    max_cap = _require_positive_number(max_seconds, "max_seconds")
    raw_default = _require_positive_number(default_seconds, "default_seconds")
    fallback = min(raw_default, max_cap)
    floor = min(MIN_RETRY_AFTER_SECONDS, fallback)

    if header_value is None or not isinstance(header_value, str):
        return fallback

    raw = header_value.strip()
    if not raw:
        return fallback

    if _NON_NEGATIVE_DECIMAL_RE.fullmatch(raw):
        try:
            seconds = float(raw)
        except ValueError:
            return fallback
        if math.isnan(seconds):
            return fallback
        if math.isinf(seconds):
            return max_cap
        return max(floor, min(seconds, max_cap))

    # Reject any other numeric-looking literal (negative, NaN, inf, signed,
    # scientific notation, underscores, etc.) before attempting date parsing.
    try:
        float(raw)
    except ValueError:
        pass
    else:
        return fallback

    try:
        parsed_dt = parsedate_to_datetime(raw)
    except (TypeError, ValueError, IndexError, OverflowError):
        return fallback

    # Reject naive or bogus-timezone HTTP-dates (RFC 9110 requires explicit GMT/offset).
    if parsed_dt is None or parsed_dt.tzinfo is None or parsed_dt.utcoffset() is None:
        return fallback

    try:
        delta = (
            parsed_dt.astimezone(timezone.utc) - aware_now.astimezone(timezone.utc)
        ).total_seconds()
    except OverflowError:
        return fallback

    if not math.isfinite(delta):
        return fallback
    return max(floor, min(float(delta), max_cap))


class RollingRateLimiter:
    """Thread-safe shared rolling-window request limiter with Retry-After cooldown.

    Stores ``(expires_at, kind)`` entries where ``expires_at = now + window_seconds``
    and prunes strictly when ``expires_at <= now``. Enforces both the global
    rolling-minute cap (QR-05, <= 20/min) and per-kind reservation for scheduled
    polls (ADR-02).
    """

    def __init__(
        self,
        max_requests_per_minute: int = HARD_MAX_REQUESTS_PER_MINUTE,
        *,
        window_seconds: float = WINDOW_SECONDS,
        clock: Callable[[], float] = time.monotonic,
        reserved_for_scheduled: int = 0,
    ) -> None:
        self._max_requests_per_minute = _require_strict_int(
            max_requests_per_minute,
            "max_requests_per_minute",
            min_value=1,
            max_value=HARD_MAX_REQUESTS_PER_MINUTE,
        )
        self._window_seconds = _require_positive_number(window_seconds, "window_seconds")
        self._reserved_for_scheduled = _require_strict_int(
            reserved_for_scheduled,
            "reserved_for_scheduled",
            min_value=0,
            max_value=self._max_requests_per_minute - 1,
        )
        if not callable(clock):
            raise ValidationError("clock must be callable")
        self._clock = clock
        self._lock = threading.RLock()
        self._entries: deque[tuple[float, str]] = deque()
        self._non_poll_count: int = 0
        self._last_now: float | None = None
        self._cooldown_until: float | None = None

    @property
    def max_requests_per_minute(self) -> int:
        return self._max_requests_per_minute

    @property
    def window_seconds(self) -> float:
        return self._window_seconds

    @property
    def reserved_for_scheduled(self) -> int:
        return self._reserved_for_scheduled

    @property
    def clock(self) -> Callable[[], float]:
        return self._clock

    @property
    def cooldown_until_monotonic(self) -> float | None:
        with self._lock:
            now = self._now_locked()
            if self._cooldown_until is not None and now < self._cooldown_until:
                return self._cooldown_until
            self._cooldown_until = None
            return None

    def _now_locked(self) -> float:
        value = self._clock()
        if (
            not isinstance(value, (int, float))
            or isinstance(value, bool)
            or not math.isfinite(value)
        ):
            raise ValidationError(f"clock() must return a finite float, got {value!r}")
        now = float(value)
        if self._last_now is not None and now < self._last_now:
            now = self._last_now
        else:
            self._last_now = now
        return now

    def _prune_locked(self, now: float) -> None:
        while self._entries and self._entries[0][0] <= now:
            _, expired_kind = self._entries.popleft()
            if expired_kind != "poll":
                self._non_poll_count -= 1

    def _compute_wait_locked(
        self,
        now: float,
        kind: str,
        required_count: int,
    ) -> tuple[float | None, float | None]:
        cap = self._max_requests_per_minute
        total = len(self._entries)

        wait_global: float | None = None
        if total + required_count > cap:
            need_global = total + required_count - cap
            if need_global > total:
                wait_global = self._window_seconds
            else:
                wait_global = self._entries[need_global - 1][0] - now

        wait_non_poll: float | None = None
        if kind != "poll":
            non_poll_limit = cap - self._reserved_for_scheduled
            if self._non_poll_count + required_count > non_poll_limit:
                need_non_poll = self._non_poll_count + required_count - non_poll_limit
                if need_non_poll > self._non_poll_count:
                    wait_non_poll = self._window_seconds
                else:
                    target_idx = need_non_poll - 1
                    seen = 0
                    for exp, entry_kind in self._entries:
                        if entry_kind != "poll":
                            if seen == target_idx:
                                wait_non_poll = exp - now
                                break
                            seen += 1

        return wait_global, wait_non_poll

    def _check_admission_locked(
        self,
        now: float,
        kind: str,
        required_count: int,
    ) -> None:
        if self._cooldown_until is not None:
            if now < self._cooldown_until:
                retry_after = self._cooldown_until - now
                raise RateLimitError(
                    f"Rate limiter is in Retry-After cooldown for {retry_after:.3f}s",
                    retry_after_seconds=retry_after,
                )
            self._cooldown_until = None

        wait_global, wait_non_poll = self._compute_wait_locked(now, kind, required_count)
        if wait_global is not None or wait_non_poll is not None:
            retry_after = max(wait_global or 0.0, wait_non_poll or 0.0)
            if wait_non_poll is not None and wait_global is None:
                raise RateLimitError(
                    (
                        f"Deferred {kind!r} request to protect "
                        f"{self._reserved_for_scheduled} scheduled poll slot(s)"
                    ),
                    retry_after_seconds=retry_after,
                )
            raise RateLimitError(
                (
                    f"Rolling rate limit reached "
                    f"({len(self._entries)}/{self._max_requests_per_minute} "
                    f"in {self._window_seconds:g}s)"
                ),
                retry_after_seconds=retry_after,
            )

    def acquire_or_raise(
        self,
        kind: str = "poll",
        *,
        min_capacity: int = 1,
    ) -> float:
        """Consume one slot in the shared rolling window or raise ``RateLimitError``.

        When ``min_capacity > 1`` (for example, a 2-request live poll cycle),
        verifies atomically under lock that at least ``min_capacity`` slots are
        available for ``kind`` before consuming token #1 so multi-step callers
        never waste a request when insufficient budget remains.
        """
        validated_kind = _validate_kind(kind)
        required = _require_strict_int(min_capacity, "min_capacity", min_value=1)

        with self._lock:
            now = self._now_locked()
            self._prune_locked(now)
            self._check_admission_locked(now, validated_kind, required)

            expires_at = now + self._window_seconds
            if not math.isfinite(expires_at):
                raise ValidationError("Calculated rate-limit window expiry is non-finite")

            self._entries.append((expires_at, validated_kind))
            if validated_kind != "poll":
                self._non_poll_count += 1
            return now

    def acquire_many_or_raise(self, count: int, kind: str = "poll") -> float:
        """Atomically consume ``count`` slots in the shared rolling window or raise."""
        validated_kind = _validate_kind(kind)
        needed = _require_strict_int(count, "count", min_value=1)

        with self._lock:
            now = self._now_locked()
            self._prune_locked(now)
            self._check_admission_locked(now, validated_kind, needed)

            expires_at = now + self._window_seconds
            if not math.isfinite(expires_at):
                raise ValidationError("Calculated rate-limit window expiry is non-finite")

            for _ in range(needed):
                self._entries.append((expires_at, validated_kind))
            if validated_kind != "poll":
                self._non_poll_count += needed
            return now

    def require_capacity(self, count: int, kind: str = "poll") -> None:
        """Check admission and its retry delay without charging any requests."""
        validated_kind = _validate_kind(kind)
        needed = _require_strict_int(count, "count", min_value=1)

        with self._lock:
            now = self._now_locked()
            self._prune_locked(now)
            self._check_admission_locked(now, validated_kind, needed)

    def has_capacity_for(self, count: int, kind: str = "poll") -> bool:
        """Return True iff ``count`` requests of ``kind`` can currently be admitted."""
        validated_kind = _validate_kind(kind)
        needed = _require_strict_int(count, "count", min_value=1)

        with self._lock:
            now = self._now_locked()
            self._prune_locked(now)
            if self._cooldown_until is not None:
                if now < self._cooldown_until:
                    return False
                self._cooldown_until = None
            wait_global, wait_non_poll = self._compute_wait_locked(
                now,
                validated_kind,
                needed,
            )
            return wait_global is None and wait_non_poll is None

    def apply_cooldown(self, delay_seconds: float) -> float:
        """Extend the active cooldown by at least ``delay_seconds`` and return effective remaining."""
        delay = _require_positive_number(delay_seconds, "delay_seconds")
        with self._lock:
            now = self._now_locked()
            candidate_until = now + delay
            if not math.isfinite(candidate_until):
                raise ValidationError("Calculated cooldown deadline is non-finite")
            if self._cooldown_until is None or candidate_until > self._cooldown_until:
                self._cooldown_until = candidate_until
            return self._cooldown_until - now

    def record_retry_after(
        self,
        header_value: str | None,
        *,
        now_utc: datetime,
        default_seconds: float = 60.0,
        max_seconds: float = MAX_RETRY_AFTER_SECONDS,
    ) -> float:
        """Apply an upstream HTTP 429 ``Retry-After`` cooldown without removing the request.

        Returns the effective remaining cooldown in seconds (preserving any
        longer already-active cooldown).
        """
        delay = parse_retry_after(
            header_value,
            now_utc=now_utc,
            default_seconds=default_seconds,
            max_seconds=max_seconds,
        )
        return self.apply_cooldown(delay)

    def current_count(self) -> int:
        """Return the total number of requests recorded in the active rolling window."""
        with self._lock:
            now = self._now_locked()
            self._prune_locked(now)
            return len(self._entries)

    def remaining(self, kind: str = "poll") -> int:
        """Return remaining rolling-window capacity for ``kind`` (default ``"poll"``)."""
        validated_kind = _validate_kind(kind)
        with self._lock:
            now = self._now_locked()
            self._prune_locked(now)
            total = len(self._entries)
            global_remaining = max(0, self._max_requests_per_minute - total)
            if validated_kind == "poll":
                return global_remaining
            non_poll_limit = self._max_requests_per_minute - self._reserved_for_scheduled
            non_poll_remaining = max(0, non_poll_limit - self._non_poll_count)
            return min(global_remaining, non_poll_remaining)

    def cooldown_remaining(self) -> float:
        """Return remaining ``Retry-After`` cooldown in seconds (0.0 if inactive)."""
        with self._lock:
            now = self._now_locked()
            if self._cooldown_until is None or now >= self._cooldown_until:
                self._cooldown_until = None
                return 0.0
            return self._cooldown_until - now
