"""Adapt the configured LibCal sources to one application read cycle."""

from __future__ import annotations

from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date
import inspect
import math
import time
from typing import TYPE_CHECKING, Any

from study_room_libcal import RateLimitError

from ..campus_time import as_utc, utc_stamp

if TYPE_CHECKING:
    from study_room_libcal import AvailabilityScraper, Room


SlotKey = tuple[str, str, str]


class LivePollDeferred(RateLimitError):
    """The shared limiter deferred the full discovery read before it began."""


def slot_key(slot: Mapping[str, Any]) -> SlotKey:
    """Identify an application slot by its source room and canonical UTC interval."""
    return str(slot["room_id"]), str(slot["slot_start"]), str(slot["slot_end"])


@dataclass(frozen=True)
class LiveSnapshot:
    rooms: list[dict[str, Any]]
    slots: list[dict[str, Any]]
    source_rooms: tuple[tuple[Room, ...], ...]


@dataclass(frozen=True)
class LiveConfirmation:
    confirmed: frozenset[SlotKey]
    failures: int = 0
    error_code: str | None = None
    unavailable: frozenset[SlotKey] = frozenset()
    withdrawn_room_ids: frozenset[str] = frozenset()
    capacities: Mapping[str, int] = field(default_factory=dict)


def _supports_rooms_parameter(scraper: object) -> bool:
    poll_live = getattr(scraper, "poll_live", None)
    if not callable(poll_live):
        return False
    try:
        signature = inspect.signature(poll_live)
    except (TypeError, ValueError):
        return False
    return "rooms" in signature.parameters or any(
        param.kind is inspect.Parameter.VAR_KEYWORD
        for param in signature.parameters.values()
    )


class LiveAvailabilityReader:
    """Read all configured partitions and confirm once per affected partition."""

    def __init__(
        self,
        sources: Sequence[tuple[AvailabilityScraper, int]],
        *,
        room_cache_ttl_seconds: float = 900.0,
        monotonic_clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._sources = tuple(sources)
        if not self._sources or any(count < 1 for _, count in self._sources):
            raise ValueError("Live availability requires at least one source with expected rooms")
        if (
            isinstance(room_cache_ttl_seconds, bool)
            or not isinstance(room_cache_ttl_seconds, (int, float))
            or not math.isfinite(room_cache_ttl_seconds)
            or room_cache_ttl_seconds < 0
        ):
            raise ValueError("room_cache_ttl_seconds must be a non-negative finite number")
        if not callable(monotonic_clock):
            raise ValueError("monotonic_clock must be callable")
        self.rooms_expected = sum(count for _, count in self._sources)
        self._room_cache_ttl_seconds = float(room_cache_ttl_seconds)
        self._monotonic_clock = monotonic_clock
        self._accepts_rooms = tuple(_supports_rooms_parameter(scraper) for scraper, _ in self._sources)
        self._room_cache: dict[int, tuple[tuple[Room, ...], float]] = {}
        self._confirmation_start = 0

    def _cached_rooms(self, index: int, now: float) -> tuple[Room, ...] | None:
        cached = self._room_cache.get(index)
        if cached is None:
            return None
        rooms, cached_at = cached
        if now - cached_at >= self._room_cache_ttl_seconds:
            self._room_cache.pop(index, None)
            return None
        return rooms

    def _prepare_read(
        self, target_dates: Sequence[date],
    ) -> tuple[tuple[AvailabilityScraper, int, tuple[Room, ...] | None], ...]:
        from study_room_libcal import AvailabilityScraper, RollingRateLimiter

        now = self._monotonic_clock()
        read_plan = tuple(
            (scraper, expected, self._cached_rooms(index, now))
            for index, (scraper, expected) in enumerate(self._sources)
        )
        required: dict[RollingRateLimiter, int] = {}
        for scraper, _, cached_rooms in read_plan:
            if isinstance(scraper, AvailabilityScraper):
                limiter = scraper.limiter
                required[limiter] = required.get(limiter, 0) + scraper.poll_request_count(
                    target_dates, needs_catalogue=cached_rooms is None,
                )
        for limiter, count in required.items():
            try:
                limiter.require_capacity(count)
            except RateLimitError as exc:
                raise LivePollDeferred(str(exc), retry_after_seconds=exc.retry_after_seconds) from exc
        return read_plan

    def preflight(self, target_dates: Sequence[date]) -> None:
        """Check the full read's request budget without contacting any source."""
        self._prepare_read(target_dates)

    def read(self, target_dates: Sequence[date]) -> LiveSnapshot:
        from study_room_libcal import ScraperError, ValidationError

        read_plan = self._prepare_read(target_dates)
        rooms: list[dict[str, Any]] = []
        slots: list[dict[str, Any]] = []
        source_rooms: list[tuple[Room, ...]] = []
        seen_rooms: set[int] = set()
        for idx, (scraper, expected, cached_rooms) in enumerate(read_plan):
            try:
                if cached_rooms is not None:
                    snapshot, _ = scraper.poll_live(target_dates=target_dates, rooms=cached_rooms)
                else:
                    snapshot, _ = scraper.poll_live(target_dates=target_dates)
                cfg = getattr(scraper, "config", None)
                if getattr(cfg, "allow_known_room_toggles", False):
                    max_known = len(getattr(cfg, "expected_room_ids", ())) + len(
                        getattr(cfg, "ignored_room_ids", ())
                    )
                    if not (1 <= len(snapshot.rooms) <= max(expected, max_known)):
                        raise ValidationError("Live inventory count differs from the configured scope")
                elif len(snapshot.rooms) != expected:
                    raise ValidationError("Live inventory count differs from the configured scope")
                room_ids = {room.room_id for room in snapshot.rooms}
                if seen_rooms.intersection(room_ids):
                    raise ValidationError("Live inventory contains a room from multiple sources")
            except ScraperError as exc:
                if not isinstance(exc, RateLimitError) or exc.is_upstream_429:
                    self._room_cache.pop(idx, None)
                raise
            if cached_rooms is None and self._room_cache_ttl_seconds > 0 and self._accepts_rooms[idx]:
                self._room_cache[idx] = (snapshot.rooms, self._monotonic_clock())
            seen_rooms.update(room_ids)
            source_rooms.append(snapshot.rooms)
            payload = snapshot.to_prototype_payload()
            booking_urls = {str(room.room_id): room.booking_url for room in snapshot.rooms}
            rooms.extend(
                {**room, "booking_url": booking_urls[room["source_room_id"]]}
                for room in payload["rooms"]
            )
            for slot in payload["slots"]:
                slots.append({
                    **slot,
                    "slot_start": utc_stamp(slot["slot_start"]),
                    "slot_end": utc_stamp(slot["slot_end"]),
                })
        return LiveSnapshot(rooms, slots, tuple(source_rooms))

    def confirm(self, snapshot: LiveSnapshot, candidates: Collection[SlotKey]) -> LiveConfirmation:
        from study_room_libcal import ScraperError

        confirmed: set[SlotKey] = set()
        unavailable: set[SlotKey] = set()
        withdrawn_room_ids: set[str] = set()
        capacities: dict[str, int] = {}
        failures = 0
        error_code = None
        first_deferred = None
        partitions = tuple(zip(self._sources, snapshot.source_rooms, strict=True))
        for offset in range(len(partitions)):
            idx = (self._confirmation_start + offset) % len(partitions)
            (scraper, _), rooms = partitions[idx]
            partition_ids = {str(room.room_id) for room in rooms}
            keys = {
                (int(room_id), as_utc(start), as_utc(end)): (room_id, start, end)
                for room_id, start, end in candidates
                if room_id in partition_ids
            }
            if not keys:
                continue
            try:
                can_toggle = getattr(getattr(scraper, "config", None), "allow_known_room_toggles", False)
                # A grid row can persist after a room is removed from its catalogue.
                ordered_keys = tuple(sorted(keys))
                if can_toggle:
                    fresh, catalogue = scraper.confirm_slots_live_with_catalogue(ordered_keys)
                    active_capacity = {str(room.room_id): room.capacity for room in catalogue if room.active}
                    capacities.update(active_capacity)
                    withdrawn_room_ids.update(
                        str(room.room_id)
                        for room in rooms
                        if room.active and str(room.room_id) not in active_capacity
                    )
                    if self._room_cache_ttl_seconds > 0 and self._accepts_rooms[idx]:
                        self._room_cache[idx] = (tuple(catalogue), self._monotonic_clock())
                else:
                    fresh = scraper.confirm_slots_live(ordered_keys, rooms=rooms)
            except ScraperError as exc:
                if isinstance(exc, RateLimitError) and not exc.is_upstream_429:
                    if first_deferred is None:
                        first_deferred = idx
                else:
                    self._room_cache.pop(idx, None)
                failures += 1
                error_code = error_code or type(exc).__name__
                continue
            confirmed.update(keys[key] for key in keys.keys() & fresh)
            unavailable.update(keys[key] for key in keys.keys() - fresh)
        if first_deferred is not None:
            # Let the first locally deferred partition use the next cycle's budget first.
            self._confirmation_start = first_deferred
        return LiveConfirmation(
            frozenset(confirmed), failures, error_code,
            unavailable=frozenset(unavailable),
            withdrawn_room_ids=frozenset(withdrawn_room_ids),
            capacities=capacities,
        )
