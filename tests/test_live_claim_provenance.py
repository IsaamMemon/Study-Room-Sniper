"""Verify sample claims cannot suppress or replace a confirmed live claim."""

from contextlib import closing, redirect_stdout
from datetime import datetime, time, timedelta, timezone
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from study_room_libcal import AvailabilitySnapshot, Room, Slot
from study_room_sniper.availability.fixtures import load_fixture
from study_room_sniper.availability.reader import LiveAvailabilityReader
from study_room_sniper.campus_time import CAMPUS_ZONE
from study_room_sniper.cycles import run_fixture_cycle, run_live_cycle
from study_room_sniper.db import Repository, connect, transaction
from tests.test_live_cycle import RecordingSink, ScriptedScraper


class LiveClaimProvenanceTests(unittest.TestCase):
    def test_confirmed_live_claim_promotes_a_legacy_sample_claim_once(self):
        with TemporaryDirectory() as directory:
            repo = Repository(Path(directory) / "availability.sqlite3")
            student = repo.get_or_create_student("student", "student@example.test")
            target_date = datetime.now(CAMPUS_ZONE).date() + timedelta(days=1)
            watch = repo.create_watch(student["id"], target_date.isoformat(), "14:00", "15:00", 4)
            room = Room(101, "Test Room", 6, 11, 21, "https://libcal.utdallas.edu/space/101")
            start = datetime.combine(target_date, time(14), CAMPUS_ZONE)
            end = start + timedelta(minutes=30)
            observed = datetime.now(timezone.utc)
            slot = Slot(room.room_id, room.name, room.capacity, start, end, True, observed, room.booking_url)
            snapshot = AvailabilitySnapshot(observed, (room,), (slot,))
            sample = json.dumps(snapshot.to_prototype_payload())
            scraper = ScriptedScraper(snapshot)
            reader = LiveAvailabilityReader(((scraper, 1),))
            sink = RecordingSink()

            with redirect_stdout(StringIO()):
                first = run_fixture_cycle(repo, snapshot=StringIO(sample))
            self.assertEqual(first["watch_slot_items_claimed"], 1)
            with transaction(repo.path) as conn:
                item_id = conn.execute("SELECT id FROM alert_items").fetchone()[0]
                conn.execute(
                    "UPDATE alert_items SET slot_start = ?, slot_end = ? WHERE id = ?",
                    (start.replace(tzinfo=None).isoformat(), end.isoformat(), item_id),
                )

            scraper.withdrawn.add(slot.key)
            unavailable = run_live_cycle(repo, reader, sink=sink)
            self.assertEqual(unavailable["candidate_slots"], 1)
            self.assertEqual(unavailable["watch_slot_items_claimed"], 0)
            self.assertFalse(repo.list_watch_alerts(student["id"])[watch["id"]][0]["is_live"])
            self.assertEqual(sink.messages, [])

            scraper.withdrawn.clear()
            confirmed = run_live_cycle(repo, reader, sink=sink)
            self.assertEqual(confirmed["watch_slot_items_claimed"], 1)
            self.assertEqual(len(sink.messages), 1)
            self.assertTrue(repo.list_watch_alerts(student["id"])[watch["id"]][0]["is_live"])

            with redirect_stdout(StringIO()):
                sample_again = run_fixture_cycle(repo, snapshot=StringIO(sample))
            live_again = run_live_cycle(repo, reader, sink=sink)
            self.assertEqual(sample_again["watch_slot_items_claimed"], 0)
            self.assertEqual(live_again["candidate_slots"], 0)
            self.assertEqual(len(sink.messages), 1)
            with closing(connect(repo.path)) as conn:
                self.assertEqual(
                    [tuple(row) for row in conn.execute(
                        """SELECT ai.id, a.read_cycle_id FROM alert_items ai
                           JOIN alerts a ON a.id = ai.alert_id"""
                    )],
                    [(item_id, confirmed["cycle_id"])],
                )

    def test_builtin_fixture_skips_started_slots_but_saved_replay_can_claim_them(self):
        today = datetime.now(CAMPUS_ZONE).date()
        afternoon = datetime.combine(today, time(14, 15), CAMPUS_ZONE)
        rooms, slots = load_fixture(today)
        sample = StringIO(json.dumps({"rooms": rooms, "slots": slots}))

        class AfternoonClock(datetime):
            @classmethod
            def now(cls, tz=None):
                return afternoon.astimezone(tz)

        with (
            TemporaryDirectory() as directory,
            patch("study_room_sniper.availability.fixtures.load_fixture", return_value=(rooms, slots)),
            patch("study_room_sniper.cycles.datetime", AfternoonClock),
            patch("study_room_sniper.db.datetime", AfternoonClock),
            redirect_stdout(StringIO()),
        ):
            repo = Repository(Path(directory) / "availability.sqlite3")
            student = repo.get_or_create_student("student", "student@example.test")
            watch = repo.create_watch(student["id"], today.isoformat(), "14:00", "16:30", 6)
            built_in = run_fixture_cycle(repo)
            first_alerts = repo.list_watch_alerts(student["id"])[watch["id"]]
            saved = run_fixture_cycle(repo, snapshot=sample)
            alerts = repo.list_watch_alerts(student["id"])[watch["id"]]

        self.assertEqual(built_in["watch_slot_items_claimed"], 1)
        self.assertEqual([alert["source_room_id"] for alert in first_alerts], ["fixture-room-03"])
        self.assertEqual(saved["watch_slot_items_claimed"], 1)
        self.assertEqual({alert["source_room_id"] for alert in alerts}, {
            "fixture-room-02", "fixture-room-03",
        })
