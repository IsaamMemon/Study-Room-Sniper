"""Pure room-watch matching rules for fixture and live readers."""

from collections.abc import Iterable, Mapping
from datetime import date, datetime, time

from ..campus_time import CAMPUS_ZONE, as_utc


def _as_date(value: object) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return date.fromisoformat(str(value))


def _as_time(value: object) -> time:
    if isinstance(value, datetime):
        return value.time()
    if isinstance(value, time):
        return value
    return time.fromisoformat(str(value))


def _is_free(value: object) -> bool:
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "free", "available"}
    return bool(value)


def matches_watch(
    watch: Mapping[str, object],
    slot: Mapping[str, object],
    room: Mapping[str, object],
) -> bool:
    """Return whether one free slot satisfies one active watch.

    A slot must be on the requested date, start no earlier than the watch,
    end no later than the watch, and fit the requested group in listed room
    capacity. Watches use Dallas calendar dates and wall times.
    """
    if str(watch.get("status", "active")).lower() != "active":
        return False
    if not _is_free(room.get("active", True)) or not _is_free(slot.get("is_free", False)):
        return False

    target_date = _as_date(watch["target_date"])
    watch_start = _as_time(watch["start_time"])
    watch_end = _as_time(watch["end_time"])
    start = as_utc(slot["slot_start"])
    end = as_utc(slot["slot_end"])
    slot_start = start.astimezone(CAMPUS_ZONE)
    slot_end = end.astimezone(CAMPUS_ZONE)

    if slot_start.date() != target_date or slot_end.date() != target_date:
        return False
    if not (watch_start <= slot_start.time() <= watch_end and watch_start <= slot_end.time() <= watch_end):
        return False
    if end <= start:
        return False

    try:
        capacity = int(room["capacity"])
        group_size = int(watch["min_group_size"])
    except (KeyError, TypeError, ValueError):
        return False
    return capacity > 0 and group_size > 0 and capacity >= group_size


def find_matches(
    watch: Mapping[str, object],
    slots: Iterable[Mapping[str, object]],
    rooms: Iterable[Mapping[str, object]],
) -> list[dict]:
    """Return matching room/slot records for a single watch.

    ``slot.room_id`` is matched against ``room.source_room_id`` when present,
    or ``room.id`` for rows loaded from a database. Output records contain the
    original slot fields plus the room's source ID, name, and capacity.
    """
    room_by_id: dict[object, Mapping[str, object]] = {}
    for room in rooms:
        key = room.get("source_room_id", room.get("id"))
        if key is not None:
            room_by_id[key] = room

    matches: list[dict] = []
    for slot in slots:
        room = room_by_id.get(slot.get("room_id"))
        if room is None or not matches_watch(watch, slot, room):
            continue
        matches.append({
            **dict(slot),
            "room_source_id": room.get("source_room_id", room.get("id")),
            "room_name": room.get("name"),
            "room_capacity": int(room["capacity"]),
            "room_booking_url": room.get("booking_url"),
        })
    return matches
