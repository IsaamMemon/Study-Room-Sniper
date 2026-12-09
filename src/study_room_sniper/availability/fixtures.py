"""Deterministic synthetic rooms and availability for the local prototype."""

from datetime import date, datetime, time, timedelta
import json
import re
from typing import TextIO

from ..campus_time import CAMPUS_ZONE, utc_stamp


INVALID_TEXT = re.compile(r"[\x00-\x1f\x7f\ud800-\udfff]")


def _has_safe_text(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip()) and INVALID_TEXT.search(value) is None


def load_fixture(target_date: date | None = None) -> tuple[list[dict], list[dict]]:
    """Return a small synthetic snapshot covering the 17 in-scope room count.

    The fixture date defaults to tomorrow, so it falls inside the seven-day
    watch horizon. Synthetic timestamps without an offset use Dallas time.

    A few slots intentionally fail one match condition so a caller can
    demonstrate time containment, capacity, and free-status filtering.
    """
    target_date = target_date or (datetime.now(CAMPUS_ZONE).date() + timedelta(days=1))
    rooms = [
        {
            "source_room_id": f"fixture-room-{index:02d}",
            "name": f"Fixture Study Room {index:02d}",
            "capacity": (4, 6, 8)[(index - 1) % 3],
            "active": True,
        }
        for index in range(1, 18)
    ]

    def slot(room_index: int, start: time, end: time, is_free: bool = True) -> dict:
        room = rooms[room_index - 1]
        return {
            # Before persistence, this key refers to rooms.source_room_id.
            # The cycle coordinator maps it to the database room_id.
            "room_id": room["source_room_id"],
            "slot_start": datetime.combine(target_date, start).isoformat(),
            "slot_end": datetime.combine(target_date, end).isoformat(),
            "is_free": is_free,
        }

    slots = [
        slot(1, time(14, 0), time(15, 0)),       # Fits a 4-person 14:00-16:00 watch.
        slot(2, time(14, 0), time(15, 0)),       # Fits only if group size <= 6.
        slot(3, time(15, 30), time(16, 30)),     # Extends past a 14:00-16:00 watch.
        slot(4, time(13, 30), time(14, 30)),     # Starts before a 14:00-16:00 watch.
        slot(5, time(14, 0), time(15, 0), False),  # Not free.
    ]
    return rooms, slots


def load_cycle_snapshot(snapshot: TextIO | None) -> tuple[list[dict], list[dict]]:
    """Load the built-in fixture or a saved S-01 export and validate its records."""
    if snapshot is None:
        rooms, slots = load_fixture()
    else:
        try:
            payload = json.load(snapshot)
        except RecursionError as exc:
            raise ValueError("snapshot JSON is nested too deeply") from exc
        if not isinstance(payload, dict):
            raise ValueError("snapshot must be a JSON object")
        rooms, slots = payload.get("rooms"), payload.get("slots")
    if not isinstance(rooms, list) or not rooms or not isinstance(slots, list):
        raise ValueError("snapshot requires a nonempty rooms array and a slots array")

    room_ids = set()
    for room in rooms:
        if not isinstance(room, dict):
            raise ValueError("each room must be an object")
        room_id = room.get("source_room_id")
        if not _has_safe_text(room_id) or room_id in room_ids:
            raise ValueError("rooms require distinct nonempty source_room_id strings")
        if not _has_safe_text(room.get("name")):
            raise ValueError("room name must be nonempty text without control characters")
        if type(room.get("active")) is not bool:
            raise ValueError("room active must be a boolean")
        capacity = room.get("capacity")
        if type(capacity) is not int or not 1 <= capacity <= 2**63 - 1:
            raise ValueError("room capacity must be a positive SQLite integer")
        room_ids.add(room_id)

    normalized = []
    seen = set()
    for slot in slots:
        if not isinstance(slot, dict):
            raise ValueError("each slot must be an object")
        room_id = slot.get("room_id")
        if not isinstance(room_id, str) or room_id not in room_ids:
            raise ValueError("each slot must reference a room from this snapshot")
        if type(slot.get("is_free")) is not bool:
            raise ValueError("slot is_free must be a boolean")
        start = utc_stamp(slot.get("slot_start"))
        end = utc_stamp(slot.get("slot_end"))
        key = (room_id, start, end)
        if end <= start or key in seen:
            raise ValueError("each slot needs a distinct interval ending after its start")
        seen.add(key)
        normalized.append({**slot, "slot_start": start, "slot_end": end})
    return rooms, normalized
