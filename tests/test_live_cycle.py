"""Exercise saved watches and live cycle persistence against scripted LibCal reads."""

from contextlib import closing, redirect_stdout
from dataclasses import replace
from datetime import datetime, time, timedelta, timezone
from io import StringIO
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from study_room_libcal import (
    AvailabilityScraper,
    AvailabilitySnapshot,
    FetchError,
    HttpResponse,
    LiveSourceConfig,
    RateLimitError,
    RollingRateLimiter,
    Room,
    Slot,
)
from study_room_sniper import create_app
from study_room_sniper.availability.reader import LiveAvailabilityReader, LivePollDeferred
from study_room_sniper.campus_time import CAMPUS_ZONE, utc_stamp
from study_room_sniper.cycles import run_fixture_cycle, run_live_cycle
from study_room_sniper.db import DEFAULT_DB_PATH, Repository, connect, database_path, transaction


class ScriptedScraper:
    def __init__(self, snapshot):
        self.snapshot = snapshot
        self.read_error = None
        self.confirmation_error = None
        self.withdrawn = set()
        self.on_confirm = None
        self.reads = []
        self.confirmations = []

    def poll_live(self, *, target_dates):
        self.reads.append(tuple(target_dates))
        if self.read_error:
            raise self.read_error
        return self.snapshot, ()

    def confirm_slots_live(self, candidates, *, rooms):
        self.confirmations.append((set(candidates), rooms))
        if self.on_confirm:
            self.on_confirm()
        if self.confirmation_error:
            raise self.confirmation_error
        return set(candidates) - self.withdrawn


class RecordingSink:
    def __init__(self):
        self.messages = []

    def send(self, message):
        self.messages.append(message)
        return "simulated"


class LiveCycleTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.repo = Repository(Path(directory.name) / "study-room-sniper.sqlite3")
        self.today = datetime.now(CAMPUS_ZONE).date()
        self.target = self.today + timedelta(days=2)
        self.observed = datetime.now(timezone.utc)
        self.student = self.repo.get_or_create_student("student", "student@example.test")
        self.room = Room(101, "Test Room A", 6, 11, 21, "https://libcal.utdallas.edu/space/101")
        self.other_room = Room(102, "Test Room B", 4, 12, 22, "https://libcal.utdallas.edu/space/102")
        self.slot = self.make_slot(self.room)
        self.other_slot = self.make_slot(self.other_room)
        self.sink = RecordingSink()

    def make_slot(self, room, start=time(14), end=time(14, 30), *, day=None, free=True):
        day = day or self.target
        return Slot(
            room.room_id, room.name, room.capacity,
            datetime.combine(day, start, CAMPUS_ZONE), datetime.combine(day, end, CAMPUS_ZONE),
            free, self.observed, room.booking_url,
        )

    def make_scraper(self, rooms, slots):
        return ScriptedScraper(AvailabilitySnapshot(self.observed, tuple(rooms), tuple(slots)))

    def add_watch(self, *, start="14:00", end="15:00", size=3, student=None):
        return self.repo.create_watch(
            (student or self.student)["id"], self.target.isoformat(), start, end, size,
        )

    def rows(self, sql, parameters=()):
        with closing(connect(self.repo.path)) as conn:
            return [tuple(row) for row in conn.execute(sql, parameters)]

    def test_confirmed_matches_batch_and_deduplicate_after_reopening_the_db(self):
        watch_ids = {self.add_watch()["id"], self.add_watch(end="14:30")["id"]}
        second_student = self.repo.get_or_create_student("other", "other@example.test")
        self.add_watch(size=7, student=second_student)
        busy = self.make_slot(self.room, time(14, 30), time(15), free=False)
        overlap = self.make_slot(self.room, time(13, 50), time(14, 20))
        other_date = self.make_slot(self.room, day=self.today + timedelta(days=1))
        scraper = self.make_scraper(
            (self.room, self.other_room), (self.slot, self.other_slot, busy, overlap, other_date),
        )
        scraper.withdrawn.add(self.other_slot.key)
        reader = LiveAvailabilityReader(((scraper, 2),))

        first = run_live_cycle(self.repo, reader, sink=self.sink)

        self.assertEqual(first["candidate_slots"], 2)
        self.assertEqual(first["confirmed_slots"], 1)
        self.assertEqual(first["watch_slot_items_claimed"], 2)
        self.assertEqual(scraper.reads, [(self.today, self.today + timedelta(days=1), self.target)])
        self.assertEqual(scraper.confirmations, [({self.slot.key, self.other_slot.key}, (self.room, self.other_room))])
        self.assertEqual(len(self.sink.messages), 1)
        self.assertEqual(self.sink.messages[0].recipient, self.student["email"])
        self.assertEqual(self.sink.messages[0].body.count(self.room.name), 1)
        self.assertIn(self.room.booking_url, self.sink.messages[0].body)
        self.assertNotIn(self.other_room.name, self.sink.messages[0].body)
        self.assertEqual(
            set(self.rows("""SELECT watch_id, source_room_id, slot_start, slot_end, state
                             FROM alert_items JOIN rooms ON rooms.id = alert_items.room_id""")),
            {(watch_id, "101", utc_stamp(self.slot.start), utc_stamp(self.slot.end), "claimed") for watch_id in watch_ids},
        )
        self.assertEqual(self.rows("SELECT read_cycle_id, rooms_read FROM live_read_cycles JOIN read_cycles ON id = read_cycle_id"),
                         [(first["cycle_id"], 2)])
        self.assertEqual(self.rows(
            "SELECT is_free FROM availability_slots JOIN rooms ON rooms.id = availability_slots.room_id "
            "WHERE source_room_id = '102'"
        ), [(0,)])

        # Simulate alert records written before the app used canonical UTC timestamps.
        with transaction(self.repo.path) as conn:
            conn.execute("UPDATE alert_items SET slot_start = ?, slot_end = ?", (
                self.slot.start.replace(tzinfo=None).isoformat(), self.slot.end.isoformat(),
            ))
        self.repo = Repository(self.repo.path)
        scraper.withdrawn.clear()
        second = run_live_cycle(self.repo, LiveAvailabilityReader(((scraper, 2),)), sink=self.sink)
        self.assertEqual(scraper.confirmations[-1][0], {self.other_slot.key})
        self.assertEqual(second["watch_slot_items_claimed"], 2)
        self.assertEqual(self.sink.messages[-1].body.count(self.other_room.name), 1)
        self.assertNotIn(self.room.name, self.sink.messages[-1].body)

        third = run_live_cycle(self.repo, reader, sink=self.sink)
        self.assertEqual(third["candidate_slots"], 0)
        self.assertEqual(third["watch_slot_items_claimed"], 0)
        self.assertEqual(len(scraper.confirmations), 2)
        self.assertEqual(self.rows("SELECT COUNT(*) FROM alert_items"), [(4,)])
        self.assertEqual(self.rows("SELECT DISTINCT read_cycle_id FROM availability_slots"), [(third["cycle_id"],)])

    def test_repeated_reads_preserve_content_version_until_displayed_openings_change(self):
        busy = self.make_slot(self.room, time(14, 30), time(15), free=False)
        scraper = self.make_scraper((self.room,), (self.slot, busy))
        reader = LiveAvailabilityReader(((scraper, 1),))
        run_live_cycle(self.repo, reader)
        first = self.repo.latest_availability_revision()
        scraper.snapshot = replace(scraper.snapshot, slots=(self.slot,))
        run_live_cycle(self.repo, reader)
        second = self.repo.latest_availability_revision()
        self.assertNotEqual(first["revision"], second["revision"])
        self.assertTrue(first["content_version"])
        self.assertEqual(first["content_version"], second["content_version"])
        self.assertEqual(self.repo.list_latest_available_slots()["content_version"], second["content_version"])
        scraper.snapshot = replace(scraper.snapshot, slots=())
        run_live_cycle(self.repo, reader)
        changed = self.repo.latest_availability_revision()
        self.assertNotEqual(changed["content_version"], second["content_version"])

    def test_incomplete_discovery_preserves_previous_live_snapshot_and_fixture_history(self):
        self.add_watch()
        with redirect_stdout(StringIO()):
            offline = run_fixture_cycle(self.repo)
        self.assertEqual(self.repo.health_summary()["active_rooms_count"], 17)
        first_source = self.make_scraper((self.room,), (self.slot,))
        second_source = self.make_scraper((self.other_room,), (self.other_slot,))
        reader = LiveAvailabilityReader(((first_source, 1), (second_source, 1)))
        with redirect_stdout(StringIO()) as output:
            initial = run_live_cycle(self.repo, reader)
        self.assertEqual(output.getvalue(), "")
        self.assertEqual(initial["alert_recipients"], 1)
        self.assertEqual(self.repo.health_summary()["active_rooms_count"], 2)
        previous_success = self.repo.health_summary()["last_live_success_at"]
        previous_slots = self.rows("SELECT * FROM availability_slots ORDER BY id")
        revised_room = replace(self.room, name="Revised room name")
        first_source.snapshot = replace(first_source.snapshot, rooms=(revised_room,))
        second_source.read_error = FetchError("Scripted partition outage with private details")

        with self.assertRaises(FetchError):
            run_live_cycle(self.repo, reader, sink=self.sink)

        self.assertEqual(self.rows("SELECT status, rooms_expected, rooms_read, error_code FROM read_cycles ORDER BY id DESC LIMIT 1"),
                         [("failed", 2, 0, "FetchError")])
        self.assertEqual(self.rows("SELECT * FROM availability_slots ORDER BY id"), previous_slots)
        self.assertEqual(self.rows("SELECT name FROM rooms WHERE source_room_id = '101'"), [(self.room.name,)])
        self.assertEqual(self.repo.health_summary()["last_live_success_at"], previous_success)
        self.assertEqual(self.repo.health_summary()["live_failures_last_hour"], 1)
        self.assertEqual(self.sink.messages, [])

        second_source.read_error = None
        recovered = run_live_cycle(self.repo, reader, sink=self.sink)
        self.assertEqual(self.rows("SELECT name FROM rooms WHERE source_room_id = '101'"), [(revised_room.name,)])
        self.assertEqual(self.rows("SELECT DISTINCT read_cycle_id FROM availability_slots ORDER BY 1"),
                         [(offline["cycle_id"],), (recovered["cycle_id"],)])
        self.assertEqual(self.rows("SELECT COUNT(*) FROM live_read_cycles"), [(3,)])
        self.assertEqual(recovered["watch_slot_items_claimed"], 0)

    def test_failed_confirmation_is_recorded_and_leaves_its_slots_eligible_in_a_later_cycle(self):
        self.add_watch()
        first_source = self.make_scraper((self.room,), (self.slot,))
        second_source = self.make_scraper((self.other_room,), (self.other_slot,))
        first_source.confirmation_error = FetchError("Scripted confirmation outage")
        reader = LiveAvailabilityReader(((first_source, 1), (second_source, 1)))

        failed_confirmation = run_live_cycle(self.repo, reader, sink=self.sink)

        self.assertEqual(failed_confirmation["confirmation_failures"], 1)
        self.assertEqual(failed_confirmation["confirmation_error_code"], "FetchError")
        self.assertEqual(self.rows("SELECT status, confirmation_failures, confirmation_error_code "
                                   "FROM live_read_cycles JOIN read_cycles ON id = read_cycle_id"),
                         [("succeeded", 1, "FetchError")])
        self.assertEqual(self.repo.health_summary()["confirmation_failures_last_hour"], 1)
        self.assertEqual(failed_confirmation["watch_slot_items_claimed"], 1)
        self.assertNotIn(self.room.name, self.sink.messages[0].body)
        self.assertIn(self.other_room.name, self.sink.messages[0].body)
        visible_rooms = {slot["source_room_id"] for slot in self.repo.list_latest_available_slots()["slots"]}
        self.assertEqual(visible_rooms, {"101", "102"})

        first_source.confirmation_error = None
        recovered = run_live_cycle(self.repo, reader, sink=self.sink)
        self.assertEqual(recovered["candidate_slots"], 1)
        self.assertEqual(recovered["watch_slot_items_claimed"], 1)
        self.assertEqual(len(second_source.confirmations), 1)
        self.assertIn(self.room.name, self.sink.messages[1].body)
        self.assertNotIn(self.other_room.name, self.sink.messages[1].body)

    def test_locally_rate_limited_partition_confirms_first_on_the_next_cycle(self):
        self.add_watch()
        first_source = self.make_scraper((self.room,), (self.slot,))
        second_source = self.make_scraper((self.other_room,), (self.other_slot,))
        calls = []

        def confirm(label):
            calls.append(label)
            if len(calls) > 1:
                raise RateLimitError("Only one partition fits this cycle")

        first_source.on_confirm = lambda: confirm("first")
        second_source.on_confirm = lambda: confirm("second")
        reader = LiveAvailabilityReader(((first_source, 1), (second_source, 1)))
        first = run_live_cycle(self.repo, reader, sink=self.sink)
        self.assertEqual(calls, ["first", "second"])
        self.assertEqual(first["watch_slot_items_claimed"], 1)
        self.assertIn(self.room.name, self.sink.messages[-1].body)

        calls.clear()
        self.add_watch()
        second = run_live_cycle(self.repo, reader, sink=self.sink)
        self.assertEqual(calls, ["second", "first"])
        self.assertEqual(second["watch_slot_items_claimed"], 2)
        self.assertIn(self.other_room.name, self.sink.messages[-1].body)

    def test_readers_keep_a_complete_snapshot_while_a_new_cycle_commits(self):
        later_slot = self.make_slot(self.room, time(14, 30), time(15))
        first_source = self.make_scraper((self.room,), (self.slot, later_slot))
        next_source = self.make_scraper((self.other_room,), (self.other_slot,))
        first_reader = LiveAvailabilityReader(((first_source, 1),))
        next_reader = LiveAvailabilityReader(((next_source, 1),))
        for read, count_slots in (
            (self.repo.list_latest_available_slots, lambda record: len(record["slots"])),
            (self.repo.health_summary, lambda record: record["free_slots_count"]),
        ):
            with self.subTest(method=read.__name__):
                run_live_cycle(self.repo, first_reader)
                with closing(connect(self.repo.path)) as connection:
                    connection.execute("PRAGMA journal_mode = WAL")
                    committed = []

                    def replace_snapshot_before_slots_are_read(statement):
                        if "FROM availability_slots" in statement:
                            connection.set_trace_callback(None)
                            committed.append(run_live_cycle(self.repo, next_reader))

                    connection.set_trace_callback(replace_snapshot_before_slots_are_read)
                    reader_connections = iter((connection,))

                    def use_reader_connection_once(path):
                        return next(reader_connections, None) or connect(path)

                    with patch("study_room_sniper.db.connect", side_effect=use_reader_connection_once):
                        snapshot = read()

                self.assertEqual(len(committed), 1)
                self.assertEqual(count_slots(snapshot), 2)
                slots = self.repo.list_latest_available_slots()["slots"]
                self.assertEqual([slot["source_room_id"] for slot in slots], ["102"])

    def test_complete_live_inventory_retires_missing_rooms_without_losing_claims(self):
        self.add_watch()
        original = self.make_scraper((self.room, self.other_room), (self.slot,))
        first = run_live_cycle(self.repo, LiveAvailabilityReader(((original, 2),)))
        self.assertEqual(first["watch_slot_items_claimed"], 1)
        original_room_id = self.repo.list_rooms()[0]["id"]
        reduced = self.make_scraper((self.other_room,), ())
        reader = LiveAvailabilityReader(((reduced, 1),))
        reduced.read_error = FetchError("Cannot load the revised catalogue")
        with self.assertRaises(FetchError):
            run_live_cycle(self.repo, reader)
        self.assertEqual(self.repo.health_summary()["active_rooms_count"], 2)

        reduced.read_error = None
        run_live_cycle(self.repo, reader)
        self.assertEqual([room["source_room_id"] for room in self.repo.list_rooms()], ["102"])
        self.assertEqual(self.repo.health_summary()["active_rooms_count"], 1)
        self.assertEqual(self.rows("SELECT id, active FROM rooms WHERE source_room_id = '101'"), [(original_room_id, 0)])
        self.assertEqual(self.rows("SELECT room_id FROM alert_items"), [(original_room_id,)])

        restored = run_live_cycle(self.repo, LiveAvailabilityReader(((original, 2),)))
        self.assertEqual(restored["watch_slot_items_claimed"], 0)
        self.assertEqual(self.repo.list_rooms()[0]["id"], original_room_id)
        self.assertEqual(self.repo.health_summary()["active_rooms_count"], 2)

    def test_cancellation_during_confirmation_prevents_claim_and_dispatch(self):
        watch = self.add_watch()
        scraper = self.make_scraper((self.room,), (self.slot,))
        scraper.on_confirm = lambda: self.repo.cancel_watch(self.student["id"], watch["id"])

        summary = run_live_cycle(self.repo, LiveAvailabilityReader(((scraper, 1),)), sink=self.sink)

        self.assertEqual(summary["confirmed_slots"], 1)
        self.assertEqual(summary["watch_slot_items_claimed"], 0)
        self.assertEqual(self.rows("SELECT status FROM watches"), [("cancelled",)])
        self.assertEqual(self.rows("SELECT COUNT(*) FROM alerts"), [(0,)])
        self.assertEqual(self.sink.messages, [])

    def test_live_slots_must_not_have_started_at_discovery_or_claim(self):
        self.add_watch(start="13:00")
        elapsed = self.make_slot(self.room, time(13, 30), time(14))
        in_progress = self.slot
        nearly_started = self.make_slot(self.room, time(14, 15), time(14, 30))
        upcoming = self.make_slot(self.room, time(14, 30), time(15))
        scraper = self.make_scraper((self.room,), (elapsed, in_progress, nearly_started, upcoming))
        current = datetime.combine(self.target, time(14, 10), CAMPUS_ZONE)

        def advance_past_slot_start():
            nonlocal current
            current += timedelta(minutes=6)

        scraper.on_confirm = advance_past_slot_start
        with patch("study_room_sniper.cycles.datetime") as clock:
            clock.now.side_effect = lambda zone: current.astimezone(zone)
            summary = run_live_cycle(self.repo, LiveAvailabilityReader(((scraper, 1),)), sink=self.sink)

        self.assertEqual(scraper.confirmations[0][0], {nearly_started.key, upcoming.key})
        self.assertEqual(summary["slots_observed"], 4)
        self.assertEqual(summary["watch_slot_items_claimed"], 1)
        self.assertEqual(self.rows("SELECT slot_start, slot_end FROM alert_items"),
                         [(utc_stamp(upcoming.start), utc_stamp(upcoming.end))])
        self.assertEqual(len(self.sink.messages), 1)

    def test_reconciled_15_room_coverage_ignores_hidden_rooms_and_deduplicates(self):
        group_rooms = [
            (25197, "Bluebonnet (MC 3.618)", 6),
            (25203, "Longhorn (MC 3.444)", 4),
            (25204, "Mockingbird (MC 3.620)", 6),
            (25212, "Topaz (MC 3.236)", 4),
            (29701, "Alamo (MC 3.442)", 4),
            (135764, "Pinto (MC 3.614)", 2),
            (135766, "Mesquite (MC 3.708)", 8),
            (150306, "Honeybee (MC 3.710)", 8),
        ]
        smart_rooms = [
            (25196, "Smart Austin Room (MC 3.232)", 10),
            (25198, "Smart Chili Room (MC 3.701)", 4),
            (25206, "Smart Pecan Room (MC 2.514)", 10),
            (25209, "Smart Rio Grande Room (MC 3.706)", 10),
            (26722, "Smart Jalapeno Room (MC 3.602)", 6),
            (26723, "Smart Armadillo Room (MC 2.512)", 10),
        ]
        mindfulness_rooms = [
            (140582, "Mindfulness (MC 2.518)", 2),
        ]

        def make_html(lid: int, gid: int, entries: list[tuple[int, str, int]]) -> bytes:
            pushes = "".join(
                f'resources.push({{eid:{eid},lid:{lid},gid:{gid},capacity:{cap},title:"{name}",url:"/space/{eid}"}});'
                for eid, name, cap in entries
            )
            return f"<html><body><script>{pushes}</script></body></html>".encode("utf-8")

        slot_start_local = datetime.combine(self.target, time(14, 0), CAMPUS_ZONE)
        slot_end_local = datetime.combine(self.target, time(14, 30), CAMPUS_ZONE)
        s_str = slot_start_local.replace(tzinfo=None).strftime("%Y-%m-%d %H:%M:%S")
        e_str = slot_end_local.replace(tzinfo=None).strftime("%Y-%m-%d %H:%M:%S")

        def make_scraper_for_partition(
            page_url: str,
            lid: int,
            gid: int,
            entries: list[tuple[int, str, int]],
            ignored_ids: tuple[int, ...],
        ) -> AvailabilityScraper:
            html_body = make_html(lid, gid, entries)
            grid_slots = [
                {"itemId": eid, "start": s_str, "end": e_str}
                for eid, _, _ in entries
            ]
            # Include hidden temporarily-unavailable rooms with empty className
            for hidden_id in ignored_ids:
                grid_slots.append({"itemId": hidden_id, "start": s_str, "end": e_str, "className": ""})
            grid_body = json.dumps({"slots": grid_slots}).encode("utf-8")

            cfg = LiveSourceConfig(
                enabled=True,
                library_approved=True,
                page_url=page_url,
                slots_url="https://libcal.utdallas.edu/spaces/availability/grid",
                slots_format="libcal-grid",
                expected_room_ids=tuple(eid for eid, _, _ in entries),
                max_requests_per_minute=15,
                grid_naive_local=True,
                ignore_unlisted_grid_rooms=True,
                ignored_room_ids=ignored_ids,
            )
            return AvailabilityScraper(
                cfg,
                campus_tz=CAMPUS_ZONE,
                transport=lambda *_: HttpResponse(200, {"Content-Type": "text/html"}, html_body),
                grid_transport=lambda *_: HttpResponse(200, {"Content-Type": "application/json"}, grid_body),
            )

        s_group = make_scraper_for_partition(
            "https://libcal.utdallas.edu/spaces?lid=3972&gid=6673",
            3972,
            6673,
            group_rooms,
            (25205, 25207),
        )
        s_smart = make_scraper_for_partition(
            "https://libcal.utdallas.edu/spaces?gid=7112&lid=4255",
            4255,
            7112,
            smart_rooms,
            (25199, 25211),
        )
        s_mind = make_scraper_for_partition(
            "https://libcal.utdallas.edu/spaces?lid=16674&gid=35207",
            16674,
            35207,
            mindfulness_rooms,
            (),
        )
        reader = LiveAvailabilityReader(((s_group, 8), (s_smart, 6), (s_mind, 1)))

        # Two watches for the same student: one matches >=10 (4 smart rooms), one matches >=2 (all 15 rooms)
        self.add_watch(start="14:00", end="14:30", size=10)
        self.add_watch(start="14:00", end="14:30", size=2)

        first = run_live_cycle(self.repo, reader, sink=self.sink)
        self.assertEqual(first["rooms_read"], 15)
        self.assertEqual(first["slots_observed"], 15)
        self.assertEqual(first["confirmed_slots"], 15)
        self.assertEqual(first["alert_recipients"], 1)
        # 4 claims for size>=10 + 15 claims for size>=2 = 19 claimed items, batched into 1 email
        self.assertEqual(first["watch_slot_items_claimed"], 19)
        self.assertEqual(len(self.sink.messages), 1)
        for hidden_id in ("25205", "25207", "25199", "25211"):
            self.assertNotIn(hidden_id, self.sink.messages[0].body)
        self.assertEqual(
            self.rows("SELECT COUNT(*) FROM rooms WHERE source_room_id IN ('25205', '25207', '25199', '25211')"),
            [(0,)],
        )
        self.assertEqual(self.rows("SELECT COUNT(*) FROM rooms WHERE active = 1"), [(15,)])

        # Second cycle against the same availability produces zero duplicate claims/emails
        second = run_live_cycle(self.repo, reader, sink=self.sink)
        self.assertEqual(second["candidate_slots"], 0)
        self.assertEqual(second["watch_slot_items_claimed"], 0)
        self.assertEqual(second["alert_recipients"], 0)
        self.assertEqual(len(self.sink.messages), 1)

    def test_strict_srs_database_isolation_from_fixture_cycle(self):
        with TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            live_db = root / "live.sqlite3"
            fixture_db = root / "fixture.sqlite3"
            env_db = root / "env.sqlite3"

            # Verify database_path() precedence: explicit > SRS_DATABASE > STUDY_ROOM_SNIPER_DB > DEFAULT_DB_PATH
            with patch.dict(os.environ, {"SRS_DATABASE": str(live_db), "STUDY_ROOM_SNIPER_DB": str(env_db)}, clear=False):
                self.assertEqual(database_path(), str(live_db))
                self.assertEqual(database_path(fixture_db), str(fixture_db))
            with patch.dict(os.environ, {"SRS_DATABASE": "", "STUDY_ROOM_SNIPER_DB": str(env_db)}, clear=False):
                self.assertEqual(database_path(), str(env_db))
            with patch.dict(os.environ, {"SRS_DATABASE": "", "STUDY_ROOM_SNIPER_DB": ""}, clear=False):
                self.assertEqual(database_path(), str(DEFAULT_DB_PATH))

            # Set up a student & watch in the LIVE database for room 25197 tomorrow 14:00-14:30
            tomorrow = self.today + timedelta(days=1)
            slot_start = datetime.combine(tomorrow, time(14, 0), CAMPUS_ZONE)
            slot_end = datetime.combine(tomorrow, time(14, 30), CAMPUS_ZONE)

            with patch.dict(os.environ, {"SRS_DATABASE": str(live_db)}, clear=False):
                live_repo = Repository()
                self.assertEqual(live_repo.path, str(live_db))
                live_student = live_repo.get_or_create_student("liveuser", "live@example.test")
                live_repo.create_watch(live_student["id"], tomorrow.isoformat(), "14:00", "14:30", 4)

            # Run fixture-cycle via Flask CLI with SRS_DATABASE pointing to fixture_db
            # using the SAME room ID (25197) and slot window.
            fixture_payload = json.dumps({
                "rooms": [
                    {"source_room_id": "25197", "name": "Bluebonnet (MC 3.618)", "capacity": 6, "active": True}
                ],
                "slots": [
                    {
                        "room_id": "25197",
                        "slot_start": slot_start.isoformat(),
                        "slot_end": slot_end.isoformat(),
                        "is_free": True,
                    }
                ],
            })
            with patch.dict(os.environ, {"SRS_DATABASE": str(fixture_db)}, clear=False):
                app = create_app({"TESTING": True})
                runner = app.test_cli_runner()
                fixture_res = runner.invoke(
                    args=["fixture-cycle", "--snapshot", "-"],
                    input=fixture_payload,
                )
                self.assertEqual(fixture_res.exit_code, 0, fixture_res.output)

                # Also seed a matching watch in fixture_db and re-run fixture-cycle so fixture_db creates claims
                fx_repo = Repository()
                fx_student = fx_repo.get_or_create_student("fxuser", "fx@example.test")
                fx_repo.create_watch(fx_student["id"], tomorrow.isoformat(), "14:00", "14:30", 4)
                fixture_res2 = runner.invoke(
                    args=["fixture-cycle", "--snapshot", "-"],
                    input=fixture_payload,
                )
                self.assertEqual(fixture_res2.exit_code, 0, fixture_res2.output)
                self.assertIn("Subject: Sample study room opening: 1 match", fixture_res2.output)
                self.assertIn("These sample openings match your watch", fixture_res2.output)
                self.assertEqual(json.loads(fixture_res2.output.split("--- END SIMULATED EMAIL ---")[-1])["watch_slot_items_claimed"], 1)

            # Live database MUST have zero alerts, zero alert_items, and zero read_cycles from fixture-cycle!
            with closing(connect(live_db)) as conn:
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM alert_items").fetchone()[0], 0)
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM alerts").fetchone()[0], 0)
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM read_cycles").fetchone()[0], 0)

            # Running a live cycle against live_db still claims the slot and sends the live alert!
            live_room = Room(25197, "Bluebonnet (MC 3.618)", 6, 3972, 6673, "https://libcal.utdallas.edu/space/25197")
            live_slot = Slot(
                25197, "Bluebonnet (MC 3.618)", 6, slot_start, slot_end, True,
                self.observed, "https://libcal.utdallas.edu/space/25197",
            )
            scraper = ScriptedScraper(AvailabilitySnapshot(self.observed, (live_room,), (live_slot,)))
            live_sink = RecordingSink()
            live_summary = run_live_cycle(
                Repository(live_db), LiveAvailabilityReader(((scraper, 1),)), sink=live_sink
            )
            self.assertEqual(live_summary["watch_slot_items_claimed"], 1)
            self.assertEqual(len(live_sink.messages), 1)
            self.assertEqual(live_sink.messages[0].recipient, "live@example.test")

    def test_completed_at_mixed_precision_z_ordering_and_seven_day_target_clamp(self):
        fut_start = (datetime.now(timezone.utc) + timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%S.000000Z")
        fut_end = (datetime.now(timezone.utc) + timedelta(hours=3)).strftime("%Y-%m-%dT%H:%M:%S.000000Z")
        with transaction(self.repo.path) as conn:
            conn.execute(
                "INSERT INTO rooms (id, source_room_id, name, capacity, active) VALUES (1, '25197', 'Bluebonnet (MC 3.618)', 6, 1)"
            )
            # Cycle 1 has 3-digit fractional seconds earlier than Cycle 2's 6-digit fractional seconds
            conn.execute(
                "INSERT INTO read_cycles (id, started_at, completed_at, status, rooms_expected, rooms_read) "
                "VALUES (1, '2026-12-09T10:00:00.000Z', '2026-12-09T10:00:01.123Z', 'succeeded', 1, 1)"
            )
            conn.execute(
                "INSERT INTO read_cycles (id, started_at, completed_at, status, rooms_expected, rooms_read) "
                "VALUES (2, '2026-12-09T10:00:00.000000Z', '2026-12-09T10:00:01.123456Z', 'succeeded', 1, 1)"
            )
            conn.execute(
                "INSERT INTO availability_slots (read_cycle_id, room_id, slot_start, slot_end, is_free) "
                "VALUES (2, 1, ?, ?, 1)",
                (fut_start, fut_end),
            )
        latest = self.repo.list_latest_available_slots()
        health = self.repo.health_summary()
        self.assertEqual(latest["checked_at"], "2026-12-09T10:00:01.123456Z")
        self.assertEqual(len(latest["slots"]), 1)
        self.assertEqual(health["latest_snapshot_at"], "2026-12-09T10:00:01.123456Z")

        # Out-of-horizon active watch (> 7 days) is clamped to today..today+7
        with transaction(self.repo.path) as conn:
            conn.execute(
                "INSERT INTO watches (student_id, target_date, start_time, end_time, min_group_size, status) "
                "VALUES (?, ?, '14:00', '15:00', 2, 'active')",
                (self.student["id"], (self.today + timedelta(days=10)).isoformat()),
            )
        scraper = self.make_scraper((self.room,), ())
        run_live_cycle(self.repo, LiveAvailabilityReader(((scraper, 1),)))
        self.assertEqual(len(scraper.reads), 1)
        self.assertEqual(scraper.reads[0][0], self.today)
        self.assertEqual(scraper.reads[0][-1], self.today + timedelta(days=7))
        self.assertEqual(len(scraper.reads[0]), 8)

    def test_complete_sweep_preflight_uses_the_shared_budget_without_charging_requests(self):
        now = 100.0
        limiter = RollingRateLimiter(6, clock=lambda: now)
        requests = []

        def scraper_for(room_id):
            def catalogue(*_):
                requests.append((room_id, "catalogue"))
                script = (
                    f'<script>resources.push({{eid:{room_id},lid:11,gid:{room_id},'
                    f'capacity:6,title:"Room {room_id}",url:"/space/{room_id}"}});</script>'
                )
                return HttpResponse(200, {"Content-Type": "text/html"}, script.encode())

            def grid(*_):
                requests.append((room_id, "grid"))
                return HttpResponse(200, {"Content-Type": "application/json"}, b'{"slots":[]}')

            return AvailabilityScraper(
                LiveSourceConfig(
                    enabled=True,
                    library_approved=True,
                    page_url=f"https://libcal.utdallas.edu/spaces?lid=11&gid={room_id}",
                    slots_url="https://libcal.utdallas.edu/spaces/availability/grid",
                    slots_format="libcal-grid",
                    expected_room_ids=(room_id,),
                    max_requests_per_minute=6,
                ),
                limiter=limiter, campus_tz=CAMPUS_ZONE, transport=catalogue, grid_transport=grid,
            )

        scraper_a, scraper_b = scraper_for(101), scraper_for(102)
        reader = LiveAvailabilityReader(
            ((scraper_a, 1), (scraper_b, 1)),
            room_cache_ttl_seconds=120,
            monotonic_clock=lambda: now,
        )
        all_dates = (self.target, self.target + timedelta(days=7))

        limiter.acquire_or_raise()
        for attempt in (reader.preflight, reader.read):
            with self.assertRaises(LivePollDeferred) as raised:
                attempt(all_dates)
            self.assertEqual(raised.exception.retry_after_seconds, 60)
        self.assertEqual(requests, [])
        self.assertEqual(limiter.current_count(), 1)

        now += 60
        reader.preflight(all_dates)
        self.assertEqual(limiter.current_count(), 0)
        reader.read(all_dates)
        self.assertEqual(requests, [
            (101, "catalogue"), (101, "grid"), (101, "grid"),
            (102, "catalogue"), (102, "grid"), (102, "grid"),
        ])

        now += 60
        requests.clear()
        reader.read(all_dates)
        reader.read((self.target,))
        self.assertEqual(requests, [
            (101, "grid"), (101, "grid"), (102, "grid"), (102, "grid"),
            (101, "grid"), (102, "grid"),
        ])
        self.assertEqual(limiter.current_count(), 6)

        limiter.apply_cooldown(120.0)
        now += 60
        with self.assertRaises(LivePollDeferred) as raised:
            reader.read((self.target,))
        self.assertEqual(raised.exception.retry_after_seconds, 60)
        self.assertEqual(len(requests), 6)
        self.assertEqual(limiter.current_count(), 0)

    def test_live_availability_reader_room_cache_hits_and_invalidates_on_errors(self):
        get_calls = 0
        post_calls = 0
        fail_grid = False
        fail_confirm = False
        now_mono = 100.0
        html_body = (
            b'<script>resources.push({eid:25197,lid:3972,gid:6673,'
            b'capacity:6,title:"Bluebonnet (MC 3.618)",url:"/space/25197"});</script>'
        )
        slot_start = datetime.combine(self.target, time(14, 0), CAMPUS_ZONE)
        slot_end = datetime.combine(self.target, time(14, 30), CAMPUS_ZONE)
        grid_body = json.dumps({
            "slots": [{
                "itemId": 25197,
                "start": slot_start.replace(tzinfo=None).strftime("%Y-%m-%d %H:%M:%S"),
                "end": slot_end.replace(tzinfo=None).strftime("%Y-%m-%d %H:%M:%S"),
            }]
        }).encode("utf-8")

        def transport(*_):
            nonlocal get_calls
            get_calls += 1
            return HttpResponse(200, {"Content-Type": "text/html"}, html_body)

        def grid_transport(url, timeout, headers, body):
            nonlocal post_calls
            post_calls += 1
            if fail_grid:
                return HttpResponse(500, {}, b"grid err")
            if fail_confirm and post_calls >= 4:
                return HttpResponse(500, {}, b"confirm err")
            return HttpResponse(200, {"Content-Type": "application/json"}, grid_body)

        cfg = LiveSourceConfig(
            enabled=True,
            library_approved=True,
            page_url="https://libcal.utdallas.edu/spaces?lid=3972&gid=6673",
            slots_url="https://libcal.utdallas.edu/spaces/availability/grid",
            slots_format="libcal-grid",
            expected_room_ids=(25197,),
            grid_naive_local=True,
        )
        scraper = AvailabilityScraper(
            cfg, campus_tz=CAMPUS_ZONE, transport=transport, grid_transport=grid_transport
        )
        reader = LiveAvailabilityReader(
            ((scraper, 1),), room_cache_ttl_seconds=900.0, monotonic_clock=lambda: now_mono
        )

        # Cycle 1: cache miss -> 1 HTML GET + 1 grid POST
        snap1 = reader.read((self.target,))
        self.assertEqual((get_calls, post_calls), (1, 1))

        # Cycle 2 within TTL: cache hit -> skips HTML GET
        now_mono += 100.0
        snap2 = reader.read((self.target,))
        self.assertEqual((get_calls, post_calls), (1, 2))

        # Read error invalidates cache -> next read re-fetches HTML GET
        fail_grid = True
        with self.assertRaises(FetchError):
            reader.read((self.target,))
        fail_grid = False
        now_mono += 10.0
        snap3 = reader.read((self.target,))
        self.assertEqual(get_calls, 2)

        # Confirm error invalidates cache -> next read re-fetches HTML GET
        fail_confirm = True
        post_calls = 3
        key = (
            "25197",
            utc_stamp(slot_start),
            utc_stamp(slot_end),
        )
        conf = reader.confirm(snap3, (key,))
        self.assertEqual(conf.failures, 1)
        fail_confirm = False
        now_mono += 10.0
        reader.read((self.target,))
        self.assertEqual(get_calls, 3)

        # After TTL expires -> re-fetches HTML GET
        now_mono += 901.0
        reader.read((self.target,))
        self.assertEqual(get_calls, 4)

    def test_known_room_toggle_retires_and_restores_database_room_without_cycle_failure(self):
        self.add_watch(start="14:00", end="14:30", size=4)
        s_local = datetime.combine(self.target, time(14, 0), CAMPUS_ZONE).replace(tzinfo=None)
        e_local = datetime.combine(self.target, time(14, 30), CAMPUS_ZONE).replace(tzinfo=None)
        s_str = s_local.strftime("%Y-%m-%d %H:%M:%S")
        e_str = e_local.strftime("%Y-%m-%d %H:%M:%S")

        published = [
            (25197, "Bluebonnet (MC 3.618) (Capacity 6)", 6),
            (25207, "Prickly Pear (MC 2.520) (Capacity 4)", 4),
        ]

        def render_html() -> bytes:
            pushes = "".join(
                f'resources.push({{eid:{eid},lid:3972,gid:6673,capacity:{cap},title:"{title}",url:"/space/{eid}"}});'
                for eid, title, cap in published
            )
            return f"<script>var resources=[];{pushes}</script>".encode("utf-8")

        def render_grid() -> bytes:
            active_ids = {eid for eid, _, _ in published}
            slots = []
            for eid in (25197, 25207, 25205, 25199):
                entry = {"itemId": eid, "start": s_str, "end": e_str}
                if eid not in active_ids:
                    entry["className"] = "s-lc-eq-checkout"
                slots.append(entry)
            return json.dumps({"slots": slots}).encode("utf-8")

        cfg = LiveSourceConfig(
            enabled=True,
            library_approved=True,
            page_url="https://libcal.utdallas.edu/spaces?lid=3972&gid=6673",
            slots_url="https://libcal.utdallas.edu/spaces/availability/grid",
            slots_format="libcal-grid",
            expected_room_ids=(25197, 25207),
            ignored_room_ids=(25205, 25199),
            grid_naive_local=True,
            allow_known_room_toggles=True,
        )
        scraper = AvailabilityScraper(
            cfg,
            campus_tz=CAMPUS_ZONE,
            transport=lambda *_: HttpResponse(200, {"Content-Type": "text/html"}, render_html()),
            grid_transport=lambda *_: HttpResponse(200, {"Content-Type": "application/json"}, render_grid()),
        )
        reader = LiveAvailabilityReader(((scraper, 2),), room_cache_ttl_seconds=0.0)

        # Cycle 1: 25197 and 25207 online -> 2 rooms read, 2 claims, email strips trailing '(Capacity N)'
        c1 = run_live_cycle(self.repo, reader, sink=self.sink)
        self.assertEqual(c1["rooms_read"], 2)
        self.assertEqual(c1["watch_slot_items_claimed"], 2)
        self.assertIn("Bluebonnet (MC 3.618)", self.sink.messages[-1].body)
        self.assertIn("Prickly Pear (MC 2.520)", self.sink.messages[-1].body)
        self.assertNotIn("(Capacity 6)", self.sink.messages[-1].body)
        self.assertNotIn("(Capacity 4)", self.sink.messages[-1].body)
        self.assertEqual(
            self.rows("SELECT source_room_id, active FROM rooms ORDER BY source_room_id"),
            [("25197", 1), ("25207", 1)],
        )

        # Cycle 2: 25207 taken offline -> cycle succeeds with 1 room, 25207 marked active=0
        published[:] = [(25197, "Bluebonnet (MC 3.618) (Capacity 6)", 6)]
        c2 = run_live_cycle(self.repo, reader, sink=self.sink)
        self.assertEqual(c2["rooms_read"], 1)
        self.assertEqual(
            self.rows("SELECT source_room_id, active FROM rooms ORDER BY source_room_id"),
            [("25197", 1), ("25207", 0)],
        )

        # Monarch and Prickly Pear return. The published One Button Studio stays out of scope.
        published[:] = [
            (25197, "Bluebonnet (MC 3.618) (Capacity 6)", 6),
            (25205, "Monarch (MC 3.606) (Capacity 4)", 4),
            (25207, "Prickly Pear (MC 2.520) (Capacity 4)", 4),
            (25199, "Purple Sage One Button Studio", 4),
        ]
        c3 = run_live_cycle(self.repo, reader, sink=self.sink)
        self.assertEqual(c3["rooms_read"], 3)
        self.assertEqual(c3["watch_slot_items_claimed"], 1)
        self.assertNotIn("Purple Sage", self.sink.messages[-1].body)
        self.assertEqual(
            self.rows("SELECT source_room_id, active FROM rooms ORDER BY source_room_id"),
            [("25197", 1), ("25205", 1), ("25207", 1)],
        )

    def test_confirmed_grid_slot_respects_the_fresh_room_capacity(self):
        self.add_watch(size=5)
        capacity = 6
        catalogue_reads = []
        slot_body = json.dumps({"slots": [{
            "itemId": self.room.room_id,
            "start": self.slot.start.isoformat(),
            "end": self.slot.end.isoformat(),
        }]}).encode()

        def catalogue(*_):
            catalogue_reads.append(capacity)
            body = (
                f'<script>resources.push({{eid:101,lid:11,gid:21,capacity:{capacity},'
                'title:"Test Room A",url:"/space/101"});</script>'
            ).encode()
            return HttpResponse(200, {"Content-Type": "text/html"}, body)

        def grid(*_):
            nonlocal capacity
            capacity = 2
            return HttpResponse(200, {"Content-Type": "application/json"}, slot_body)

        scraper = AvailabilityScraper(
            LiveSourceConfig(
                enabled=True,
                library_approved=True,
                page_url="https://libcal.utdallas.edu/spaces?lid=11&gid=21",
                slots_url="https://libcal.utdallas.edu/spaces/availability/grid",
                slots_format="libcal-grid",
                expected_room_ids=(101,),
                allow_known_room_toggles=True,
            ),
            campus_tz=CAMPUS_ZONE, transport=catalogue, grid_transport=grid,
        )
        reader = LiveAvailabilityReader(((scraper, 1),))
        result = run_live_cycle(self.repo, reader, sink=self.sink)

        self.assertEqual(result["candidate_slots"], 1)
        self.assertEqual(result["confirmed_slots"], 1)
        self.assertEqual(result["watch_slot_items_claimed"], 0)
        self.assertEqual(self.sink.messages, [])
        self.assertEqual([slot["capacity"] for slot in self.repo.list_latest_available_slots()["slots"]], [2])
        self.assertEqual(self.repo.list_latest_available_slots(min_capacity=5)["slots"], [])

        next_result = run_live_cycle(self.repo, reader, sink=self.sink)
        self.assertEqual(next_result["candidate_slots"], 0)
        self.assertEqual(catalogue_reads, [6, 2])

    def test_toggle_confirmation_discards_unpublished_room_with_free_grid_row(self):
        self.add_watch()
        rooms = (self.room, replace(self.other_room, lid=self.room.lid, gid=self.room.gid))
        published = list(rooms)
        uncandidate = self.make_slot(self.room, time(15, 30), time(16))
        catalogue_reads = []

        def catalogue(*_):
            catalogue_reads.append(len(published))
            resources = "".join(
                f'resources.push({{eid:{room.room_id},lid:{room.lid},gid:{room.gid},'
                f'capacity:{room.capacity},title:"{room.name}",url:"/space/{room.room_id}"}});'
                for room in published
            )
            return HttpResponse(200, {"Content-Type": "text/html"}, f"<script>{resources}</script>".encode())

        def grid(*_):
            # The room disappears after discovery, but the grid still lists its slot.
            published[:] = [rooms[1]]
            return HttpResponse(
                200,
                {"Content-Type": "application/json"},
                json.dumps({"slots": [
                    {"itemId": slot.room_id, "start": slot.start.isoformat(), "end": slot.end.isoformat()}
                    for slot in (self.slot, uncandidate)
                ]}).encode(),
            )

        scraper = AvailabilityScraper(
            LiveSourceConfig(
                enabled=True,
                library_approved=True,
                page_url="https://libcal.utdallas.edu/spaces?lid=11&gid=21",
                slots_url="https://libcal.utdallas.edu/spaces/availability/grid",
                slots_format="libcal-grid",
                expected_room_ids=(101, 102),
                allow_known_room_toggles=True,
            ),
            campus_tz=CAMPUS_ZONE,
            transport=catalogue,
            grid_transport=grid,
        )
        reader = LiveAvailabilityReader(((scraper, 2),))
        result = run_live_cycle(self.repo, reader, sink=self.sink)
        self.assertEqual(result["candidate_slots"], 1)
        self.assertEqual(result["confirmed_slots"], 0)
        self.assertEqual(result["watch_slot_items_claimed"], 0)
        self.assertEqual(result["rooms_read"], 1)
        self.assertEqual(self.sink.messages, [])
        self.assertEqual(self.repo.list_latest_available_slots()["slots"], [])
        self.assertEqual([room["source_room_id"] for room in self.repo.list_rooms()], ["102"])

        next_result = run_live_cycle(self.repo, reader, sink=self.sink)
        self.assertEqual(next_result["candidate_slots"], 0)
        self.assertEqual(catalogue_reads, [2, 1])
