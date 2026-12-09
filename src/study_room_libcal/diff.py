"""Conservative snapshot differ for McDermott LibCal room availability.

A ``SlotOpening`` is emitted when both snapshots come from the same source,
the room is active in both, and the same slot ``(room_id, start, end)``
changes from unavailable to bookable.

Missing rows, newly appearing slots/rooms, inactive rooms, already-open slots,
``None`` baselines, read failures, or inferred no-shows NEVER emit an opening.
"""

from __future__ import annotations

from .models import AvailabilitySnapshot, SlotOpening, ValidationError


def diff_snapshots(
    previous: AvailabilitySnapshot | None,
    current: AvailabilitySnapshot | None,
) -> tuple[SlotOpening, ...]:
    """Compute conservative ``unavailable -> available`` slot openings."""
    if previous is not None and not isinstance(previous, AvailabilitySnapshot):
        raise ValidationError(
            f"previous must be AvailabilitySnapshot or None, got {type(previous).__name__}"
        )
    if current is not None and not isinstance(current, AvailabilitySnapshot):
        raise ValidationError(
            f"current must be AvailabilitySnapshot or None, got {type(current).__name__}"
        )
    if previous is None or current is None:
        return ()
    if previous.source_id != current.source_id:
        return ()
    if current.checked_at < previous.checked_at:
        raise ValidationError(
            "current.checked_at must not precede previous.checked_at"
        )

    previous_slots = previous.slot_map()
    previous_rooms = previous.room_map()
    current_rooms = current.room_map()
    openings: list[SlotOpening] = []

    for key, curr_slot in current.slot_map().items():
        prev_slot = previous_slots.get(key)
        if prev_slot is None:
            continue
        if not (previous_rooms[curr_slot.room_id].active and current_rooms[curr_slot.room_id].active):
            continue
        if prev_slot.bookable is False and curr_slot.bookable is True:
            openings.append(
                SlotOpening(
                    room_id=curr_slot.room_id,
                    room_name=curr_slot.room_name,
                    capacity=curr_slot.capacity,
                    start=curr_slot.start,
                    end=curr_slot.end,
                    booking_url=curr_slot.booking_url,
                    observed_at=current.checked_at,
                    previous_checked_at=previous.checked_at,
                )
            )

    openings.sort(key=lambda opening: (opening.start, opening.room_id, opening.end))
    return tuple(openings)
