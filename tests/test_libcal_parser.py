from __future__ import annotations

from datetime import datetime, timezone
import json
import unittest
from zoneinfo import ZoneInfo

from study_room_libcal import Room, ValidationError, parse_slots_json


CHICAGO = ZoneInfo("America/Chicago")
ROOM = Room(101, "Room A", 4, 1, 2, "https://libcal.utdallas.edu/space/101")


def _payload(*slots: tuple[int, str, str]) -> str:
    return json.dumps(
        {"slots": [{"itemId": item, "start": start, "end": end} for item, start, end in slots]}
    )


class GridDstTests(unittest.TestCase):
    def parse(self, payload: str, **kwargs):
        return parse_slots_json(
            payload,
            [ROOM],
            checked_at=datetime(2026, 10, 30, tzinfo=timezone.utc),
            default_tz=CHICAGO,
            **kwargs,
        )

    def test_ambiguous_fall_back_slot_is_dropped_not_fatal(self) -> None:
        snapshot = self.parse(
            _payload(
                (101, "2026-11-01 00:30:00", "2026-11-01 01:00:00"),
                (101, "2026-11-01 14:00:00", "2026-11-01 14:30:00"),
            ),
            grid_response=True,
        )
        self.assertEqual(
            [slot.start.astimezone(CHICAGO).hour for slot in snapshot.slots], [14]
        )

    def test_ignored_room_at_ambiguous_time_does_not_fail_read(self) -> None:
        snapshot = self.parse(
            _payload(
                (101, "2026-11-01 14:00:00", "2026-11-01 14:30:00"),
                (999, "2026-11-01 01:00:00", "2026-11-01 01:30:00"),
            ),
            grid_response=True,
            ignored_room_ids=(999,),
        )
        self.assertEqual(len(snapshot.slots), 1)

    def test_non_grid_payload_still_rejects_ambiguous_time(self) -> None:
        with self.assertRaises(ValidationError):
            self.parse(_payload((101, "2026-11-01 01:00:00", "2026-11-01 01:30:00")))


if __name__ == "__main__":
    unittest.main()
