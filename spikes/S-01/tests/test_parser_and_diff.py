"""Deterministic unit tests for S-01 models, static parser, and conservative differ."""

from __future__ import annotations

import json
import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

from study_room_libcal.diff import diff_snapshots
from study_room_libcal.models import (
    AvailabilitySnapshot,
    ConfirmationResult,
    LiveSourceConfig,
    MAX_DEFAULT_RETRY_AFTER_SECONDS,
    MAX_RESPONSE_BYTES_LIMIT,
    MAX_TIMEOUT_SECONDS,
    ParseError,
    RateLimitError,
    Room,
    ScraperError,
    Slot,
    SlotOpening,
    ValidationError,
)
from study_room_libcal.parser import (
    DEFAULT_BASE_URL,
    parse_public_sample,
    parse_rooms_html,
    parse_slots_json,
)

SPIKE_DIR = Path(__file__).resolve().parent.parent
FIXTURES_DIR = SPIKE_DIR / "fixtures"
CST = timezone(timedelta(hours=-6))


def _load_fixture_text(name: str) -> str:
    return (FIXTURES_DIR / name).read_text(encoding="utf-8")


def _wrap_script(js_body: str) -> str:
    return f"<!DOCTYPE html><html><body><script>{js_body}</script></body></html>"


class TestStaticRoomsParser(unittest.TestCase):
    """Static parsing of LibCal public HTML `resources.push({...})` entries."""

    def test_parses_representative_fixture_rooms_statically(self) -> None:
        html = _load_fixture_text("public_rooms_page.html")
        rooms = parse_rooms_html(html)

        self.assertEqual([r.room_id for r in rooms], [24501, 24502, 26810])

        room1, room2, room3 = rooms
        self.assertEqual(
            room1,
            Room(
                room_id=24501,
                name='MC 2.404 \u2014 "Quiet" Group Study (Floor 2/North)',
                capacity=6,
                lid=3972,
                gid=6673,
                booking_url="https://libcal.utdallas.edu/space/24501",
                active=True,
            ),
        )
        self.assertEqual(
            room2,
            Room(
                room_id=24502,
                name="MC 3.210 (Group Study / Whiteboard)",
                capacity=4,
                lid=3972,
                gid=6673,
                booking_url="https://libcal.utdallas.edu/space/24502",
                active=True,
            ),
        )
        self.assertEqual(
            room3,
            Room(
                room_id=26810,
                name="MC 4.412 \u2014 Smart Room (A/V & Display)",
                capacity=8,
                lid=4255,
                gid=7102,
                booking_url="https://libcal.utdallas.edu/space/26810",
                active=True,
            ),
        )

    def test_ignores_html_comments_and_non_script_text_and_never_executes_js(self) -> None:
        html = """<!DOCTYPE html><html><body>
        <!-- resources.push({eid: 111, lid: 1, gid: 1, capacity: 4, title: "Comment", url: "/space/111"}); -->
        <p>resources.push({eid: 222, lid: 1, gid: 1, capacity: 4, title: "Body", url: "/space/222"});</p>
        <script>
          __import__("os").system("echo should_never_run");
          throw new Error("must not execute");
          // resources.push({eid: 444, lid: 1, gid: 1, capacity: 4, title: "Line Comment", url: "/space/444"});
          /* resources.push({eid: 555, lid: 1, gid: 1, capacity: 4, title: "Block Comment", url: "/space/555"}); */
          var decoy = "resources.push({eid: 666, lid: 1, gid: 1, capacity: 4, title: 'In String', url: '/space/666'})";
          resources.push({
            /* block comment */
            eid: 333,
            lid: 3972,
            gid: 0, // gid=0 is allowed
            capacity: 2,
            title: "MC \\"Test\\" \\/ Room \\u2013 1",
            url: "/space/333",
            nested: { a: [1, { b: "}" }], c: "literal } brace" },
          });
        </script>
        </body></html>"""
        rooms = parse_rooms_html(html)
        self.assertEqual(len(rooms), 1)
        self.assertEqual(rooms[0].room_id, 333)
        self.assertEqual(rooms[0].gid, 0)
        self.assertEqual(rooms[0].name, 'MC "Test" / Room \u2013 1')
        self.assertEqual(rooms[0].booking_url, f"{DEFAULT_BASE_URL}/space/333")

    def test_sorts_rooms_deterministically_by_room_id(self) -> None:
        html = _wrap_script(
            """
            resources.push({eid: 500, lid: 1, gid: 2, capacity: 4, title: "Room B", url: "/space/500"});
            resources.push({eid: 100, lid: 1, gid: 2, capacity: 6, title: "Room A", url: "/space/100"});
            """
        )
        rooms = parse_rooms_html(html)
        self.assertEqual([r.room_id for r in rooms], [100, 500])

    def test_rejects_zero_rooms(self) -> None:
        html = "<html><body><script>var x = 1;</script></body></html>"
        with self.assertRaises((ParseError, ValidationError)):
            parse_rooms_html(html)

    def test_malformed_html_declaration_is_a_parse_error(self) -> None:
        with self.assertRaises(ParseError):
            parse_rooms_html("<![invalid]>")

    def test_rejects_duplicate_eid(self) -> None:
        html = _wrap_script(
            """
            resources.push({eid: 24501, lid: 3972, gid: 6673, capacity: 6, title: "Room 1", url: "/space/24501"});
            resources.push({eid: 24501, lid: 3972, gid: 6673, capacity: 6, title: "Room 1 Dup", url: "/space/24501"});
            """
        )
        with self.assertRaises((ParseError, ValidationError)):
            parse_rooms_html(html)

    def test_rejects_malformed_or_unterminated_resources_push(self) -> None:
        cases = [
            'resources.push({eid: 24501, lid: 3972, gid: 6673, capacity: 6, title: "Unclosed", url: "/space/24501"',
            "resources.push((function(){ return {eid: 1}; })());",
            "resources.push(123);",
        ]
        for js in cases:
            with self.subTest(js=js):
                with self.assertRaises((ParseError, ValidationError)):
                    parse_rooms_html(_wrap_script(js))

        with self.assertRaises(ValidationError):
            parse_rooms_html(
                _load_fixture_text("public_rooms_page.html"),
                base_url="https://evil.example.com",
            )

    def test_rejects_invalid_numeric_fields_and_booleans(self) -> None:
        bad_objects = [
            '{eid: true, lid: 3972, gid: 6673, capacity: 4, title: "R", url: "/space/1"}',
            '{eid: 0, lid: 3972, gid: 6673, capacity: 4, title: "R", url: "/space/0"}',
            '{eid: -5, lid: 3972, gid: 6673, capacity: 4, title: "R", url: "/space/-5"}',
            '{eid: "24501", lid: 3972, gid: 6673, capacity: 4, title: "R", url: "/space/24501"}',
            '{eid: 24501.5, lid: 3972, gid: 6673, capacity: 4, title: "R", url: "/space/24501"}',
            '{eid: 24501, lid: false, gid: 6673, capacity: 4, title: "R", url: "/space/24501"}',
            '{eid: 24501, lid: 0, gid: 6673, capacity: 4, title: "R", url: "/space/24501"}',
            '{eid: 24501, lid: 3972, gid: -1, capacity: 4, title: "R", url: "/space/24501"}',
            '{eid: 24501, lid: 3972, gid: true, capacity: 4, title: "R", url: "/space/24501"}',
            '{eid: 24501, lid: 3972, gid: 6673, capacity: 0, title: "R", url: "/space/24501"}',
            '{eid: 24501, lid: 3972, gid: 6673, capacity: -4, title: "R", url: "/space/24501"}',
            '{eid: 24501, lid: 3972, gid: 6673, capacity: true, title: "R", url: "/space/24501"}',
            '{eid: 24501, lid: 3972, gid: 6673, capacity: 4, title: "   ", url: "/space/24501"}',
        ]
        for obj in bad_objects:
            with self.subTest(obj=obj):
                with self.assertRaises((ParseError, ValidationError)):
                    parse_rooms_html(_wrap_script(f"resources.push({obj});"))

    def test_booking_url_canonicalization_and_rejection(self) -> None:
        bad_urls = [
            "https://evil.example.com/space/24501",
            "http://libcal.utdallas.edu/space/24501",
            "javascript:alert(1)",
            "https://user:pass@libcal.utdallas.edu/space/24501",
            "https://libcal.utdallas.edu/space/24501?inject=1",
            "/space/24501#fragment",
            "/space/99999",
            "/reserve/24501",
            "//evil.example.com/space/24501",
        ]
        for url in bad_urls:
            with self.subTest(url=url):
                js = (
                    f'resources.push({{eid: 24501, lid: 3972, gid: 6673, capacity: 4, '
                    f'title: "MC 2.404", url: "{url}"}});'
                )
                with self.assertRaises((ParseError, ValidationError)):
                    parse_rooms_html(_wrap_script(js))

        with self.assertRaises(ValidationError):
            parse_rooms_html(
                _load_fixture_text("public_rooms_page.html"),
                base_url="https://evil.example.com",
            )


class TestSlotsParserAndPrototypePayload(unittest.TestCase):
    """Strict `{slots:[...]}` parsing, timezone normalization, and cycle-import payload."""

    def setUp(self) -> None:
        self.rooms = parse_rooms_html(_load_fixture_text("public_rooms_page.html"))
        self.checked_at = datetime(2026, 11, 10, 9, 55, 0, tzinfo=CST)

    def test_parses_cycle_fixtures_and_classname_semantics(self) -> None:
        snap1 = parse_slots_json(
            _load_fixture_text("slots_cycle_1.json"),
            self.rooms,
            checked_at=self.checked_at,
            source_id="cycle-1",
        )
        self.assertEqual(snap1.source_id, "cycle-1")
        self.assertEqual(snap1.checked_at, self.checked_at)
        self.assertEqual(len(snap1.slots), 5)

        by_key = snap1.slot_map()
        s_checkout = by_key[
            (
                24501,
                datetime(2026, 11, 10, 10, 0, tzinfo=CST),
                datetime(2026, 11, 10, 10, 30, tzinfo=CST),
            )
        ]
        self.assertFalse(s_checkout.bookable)
        self.assertEqual(s_checkout.raw_class_name, "s-lc-eq-checkout")
        self.assertEqual(s_checkout.booking_url, "https://libcal.utdallas.edu/space/24501")
        self.assertEqual(s_checkout.checked_at, self.checked_at)

        s_empty_class = by_key[
            (
                24501,
                datetime(2026, 11, 10, 10, 30, tzinfo=CST),
                datetime(2026, 11, 10, 11, 0, tzinfo=CST),
            )
        ]
        self.assertTrue(s_empty_class.bookable)

        s_absent_class = by_key[
            (
                26810,
                datetime(2026, 11, 10, 13, 30, tzinfo=CST),
                datetime(2026, 11, 10, 14, 0, tzinfo=CST),
            )
        ]
        self.assertTrue(s_absent_class.bookable)

    def test_classname_null_and_bytes_input_supported(self) -> None:
        payload = json.dumps(
            {
                "slots": [
                    {
                        "itemId": 24501,
                        "start": "2026-11-10T10:00:00-06:00",
                        "end": "2026-11-10T10:30:00-06:00",
                        "className": None,
                    }
                ]
            }
        ).encode("utf-8")
        snap = parse_slots_json(payload, self.rooms, checked_at=self.checked_at)
        self.assertEqual(len(snap.slots), 1)
        self.assertTrue(snap.slots[0].bookable)

    def test_rejects_malformed_fixture_and_bad_classnames(self) -> None:
        with self.assertRaises((ParseError, ValidationError)):
            parse_slots_json(
                _load_fixture_text("malformed_slots.json"),
                self.rooms,
                checked_at=self.checked_at,
            )

        for bad_class in ("   ", "\t\n", 123, True, [], {}):
            with self.subTest(bad_class=bad_class):
                payload = json.dumps(
                    {
                        "slots": [
                            {
                                "itemId": 24501,
                                "start": "2026-11-10T10:00:00-06:00",
                                "end": "2026-11-10T10:30:00-06:00",
                                "className": bad_class,
                            }
                        ]
                    }
                )
                with self.assertRaises(ValidationError):
                    parse_slots_json(payload, self.rooms, checked_at=self.checked_at)

    def test_rejects_unknown_room_invalid_ranges_and_non_int_itemid(self) -> None:
        cases = [
            {"itemId": 99999, "start": "2026-11-10T10:00:00-06:00", "end": "2026-11-10T10:30:00-06:00"},
            {"itemId": True, "start": "2026-11-10T10:00:00-06:00", "end": "2026-11-10T10:30:00-06:00"},
            {"itemId": "24501", "start": "2026-11-10T10:00:00-06:00", "end": "2026-11-10T10:30:00-06:00"},
            {"itemId": 24501, "start": "2026-11-10T10:30:00-06:00", "end": "2026-11-10T10:30:00-06:00"},
            {"itemId": 24501, "start": "2026-11-10T11:00:00-06:00", "end": "2026-11-10T10:30:00-06:00"},
        ]
        for slot in cases:
            with self.subTest(slot=slot):
                with self.assertRaises(ValidationError):
                    parse_slots_json(
                        json.dumps({"slots": [slot]}),
                        self.rooms,
                        checked_at=self.checked_at,
                    )

    def test_naive_timestamps_fail_closed_unless_default_tz_provided(self) -> None:
        payload = json.dumps(
            {
                "slots": [
                    {
                        "itemId": 24501,
                        "start": "2026-11-10T10:00:00",
                        "end": "2026-11-10T10:30:00",
                    }
                ]
            }
        )
        with self.assertRaises(ValidationError):
            parse_slots_json(payload, self.rooms, checked_at=self.checked_at)

        snap = parse_slots_json(
            payload,
            self.rooms,
            checked_at=self.checked_at,
            default_tz=CST,
        )
        self.assertEqual(snap.slots[0].start, datetime(2026, 11, 10, 10, 0, tzinfo=CST))
        self.assertEqual(snap.slots[0].end, datetime(2026, 11, 10, 10, 30, tzinfo=CST))

    def test_rejects_naive_checked_at(self) -> None:
        with self.assertRaises(ValidationError):
            parse_slots_json(
                _load_fixture_text("slots_cycle_1.json"),
                self.rooms,
                checked_at=datetime(2026, 11, 10, 9, 55, 0),
            )

    def test_rejects_offsets_with_out_of_range_minutes(self) -> None:
        for offset in ("-05:90", "+0560"):
            with self.subTest(offset=offset):
                slot = {
                    "itemId": 24501,
                    "start": f"2026-11-10T10:00:00{offset}",
                    "end": f"2026-11-10T10:30:00{offset}",
                }
                with self.assertRaises(ValidationError):
                    parse_slots_json(
                        json.dumps({"slots": [slot]}), self.rooms, checked_at=self.checked_at
                    )

    def test_rejects_nan_infinity_and_duplicate_slot_keys(self) -> None:
        for bad_json in (
            '{"slots": [{"itemId": NaN, "start": "2026-11-10T10:00:00-06:00", "end": "2026-11-10T10:30:00-06:00"}]}',
            '{"slots": [{"itemId": Infinity, "start": "2026-11-10T10:00:00-06:00", "end": "2026-11-10T10:30:00-06:00"}]}',
            '{"slots": [{"itemId": -Infinity, "start": "2026-11-10T10:00:00-06:00", "end": "2026-11-10T10:30:00-06:00"}]}',
            '{"slots": [], "slots": []}',
            '{"slots": "not-a-list"}',
            "[]",
            "{invalid json",
        ):
            with self.subTest(bad_json=bad_json):
                with self.assertRaises((ParseError, ValidationError)):
                    parse_slots_json(bad_json, self.rooms, checked_at=self.checked_at)

        # Duplicate keys — including equivalent instant in different timezone offset (-06:00 vs Z)
        dup_payload = json.dumps(
            {
                "slots": [
                    {
                        "itemId": 24501,
                        "start": "2026-11-10T10:00:00-06:00",
                        "end": "2026-11-10T10:30:00-06:00",
                    },
                    {
                        "itemId": 24501,
                        "start": "2026-11-10T16:00:00Z",
                        "end": "2026-11-10T16:30:00Z",
                        "className": "s-lc-eq-checkout",
                    },
                ]
            }
        )
        with self.assertRaises(ValidationError):
            parse_slots_json(dup_payload, self.rooms, checked_at=self.checked_at)

    def test_watch_service_cycle_payload_contract(self) -> None:
        snap = parse_public_sample(
            _load_fixture_text("public_rooms_page.html"),
            _load_fixture_text("slots_cycle_2.json"),
            checked_at=self.checked_at,
        )
        payload = snap.to_prototype_payload()
        self.assertEqual(set(payload.keys()), {"rooms", "slots"})
        self.assertEqual(len(payload["rooms"]), 3)
        self.assertEqual(len(payload["slots"]), 5)

        for room in payload["rooms"]:
            self.assertEqual(set(room.keys()), {"source_room_id", "name", "capacity", "active"})
            self.assertIsInstance(room["source_room_id"], str)
            self.assertIsInstance(room["name"], str)
            self.assertIsInstance(room["capacity"], int)
            self.assertNotIsInstance(room["capacity"], bool)
            self.assertIsInstance(room["active"], bool)

        for slot in payload["slots"]:
            self.assertEqual(set(slot.keys()), {"room_id", "slot_start", "slot_end", "is_free"})
            self.assertIsInstance(slot["room_id"], str)
            self.assertIsInstance(slot["slot_start"], str)
            self.assertIsInstance(slot["slot_end"], str)
            self.assertIsInstance(slot["is_free"], bool)

        # Verify exact values and JSON round-trip
        self.assertEqual(payload["rooms"][0]["source_room_id"], "24501")
        self.assertEqual(payload["rooms"][0]["capacity"], 6)
        self.assertEqual(payload["slots"][0]["room_id"], "24501")
        self.assertEqual(payload["slots"][0]["slot_start"], "2026-11-10T10:00:00-06:00")
        self.assertEqual(payload["slots"][0]["slot_end"], "2026-11-10T10:30:00-06:00")
        self.assertTrue(payload["slots"][0]["is_free"])
        self.assertEqual(json.loads(json.dumps(payload)), payload)


class TestConservativeSnapshotDiff(unittest.TestCase):
    """Conservative diffing: ONLY observed `unavailable -> available` emits an opening."""

    def setUp(self) -> None:
        self.html = _load_fixture_text("public_rooms_page.html")
        self.t1 = datetime(2026, 11, 10, 9, 55, 0, tzinfo=CST)
        self.t2 = datetime(2026, 11, 10, 9, 57, 0, tzinfo=CST)
        self.snap1 = parse_public_sample(
            self.html,
            _load_fixture_text("slots_cycle_1.json"),
            checked_at=self.t1,
        )
        self.snap2 = parse_public_sample(
            self.html,
            _load_fixture_text("slots_cycle_2.json"),
            checked_at=self.t2,
        )

    def test_fixture_cycle_1_to_cycle_2_emits_only_observed_reopening(self) -> None:
        openings = diff_snapshots(self.snap1, self.snap2)
        self.assertEqual(len(openings), 1)
        self.assertEqual(
            openings[0],
            SlotOpening(
                room_id=24501,
                room_name='MC 2.404 \u2014 "Quiet" Group Study (Floor 2/North)',
                capacity=6,
                start=datetime(2026, 11, 10, 10, 0, tzinfo=CST),
                end=datetime(2026, 11, 10, 10, 30, tzinfo=CST),
                booking_url="https://libcal.utdallas.edu/space/24501",
                observed_at=self.t2,
                previous_checked_at=self.t1,
            ),
        )

    def test_none_baseline_or_missing_current_never_emits(self) -> None:
        self.assertEqual(diff_snapshots(None, self.snap1), ())
        self.assertEqual(diff_snapshots(None, self.snap2), ())
        self.assertEqual(diff_snapshots(self.snap1, None), ())
        self.assertEqual(diff_snapshots(None, None), ())

    def test_new_source_starts_a_fresh_baseline(self) -> None:
        other_source = replace(self.snap2, source_id="independent-reader")
        self.assertEqual(diff_snapshots(self.snap1, other_source), ())
        self.assertEqual(diff_snapshots(other_source, self.snap1), ())

    def test_reactivated_room_starts_a_fresh_baseline(self) -> None:
        rooms = (replace(self.snap1.rooms[0], active=False), *self.snap1.rooms[1:])
        inactive_snapshot = parse_slots_json(
            _load_fixture_text("slots_cycle_2.json"),
            rooms,
            checked_at=self.t1,
        )
        self.assertEqual(diff_snapshots(inactive_snapshot, self.snap2), ())

    def test_equivalent_timezone_offsets_match_same_instant(self) -> None:
        rooms = self.snap1.rooms
        prev = parse_slots_json(
            json.dumps(
                {
                    "slots": [
                        {
                            "itemId": 24501,
                            "start": "2026-11-10T10:00:00-06:00",
                            "end": "2026-11-10T10:30:00-06:00",
                            "className": "s-lc-eq-checkout",
                        }
                    ]
                }
            ),
            rooms,
            checked_at=self.t1,
        )
        curr = parse_slots_json(
            json.dumps(
                {
                    "slots": [
                        {
                            "itemId": 24501,
                            "start": "2026-11-10T16:00:00Z",
                            "end": "2026-11-10T16:30:00Z",
                        }
                    ]
                }
            ),
            rooms,
            checked_at=self.t2,
        )
        openings = diff_snapshots(prev, curr)
        self.assertEqual(len(openings), 1)
        self.assertEqual(openings[0].room_id, 24501)
        self.assertEqual(openings[0].start, datetime(2026, 11, 10, 16, 0, tzinfo=timezone.utc))

    def test_multiple_openings_sorted_and_new_room_never_emits(self) -> None:
        rooms = self.snap1.rooms
        prev = parse_slots_json(
            json.dumps(
                {
                    "slots": [
                        {
                            "itemId": 24502,
                            "start": "2026-11-10T10:00:00-06:00",
                            "end": "2026-11-10T10:30:00-06:00",
                            "className": "s-lc-eq-checkout",
                        },
                        {
                            "itemId": 24501,
                            "start": "2026-11-10T10:00:00-06:00",
                            "end": "2026-11-10T10:30:00-06:00",
                            "className": "s-lc-eq-checkout",
                        },
                    ]
                }
            ),
            rooms[:2],
            checked_at=self.t1,
        )
        curr = parse_slots_json(
            json.dumps(
                {
                    "slots": [
                        {
                            "itemId": 24502,
                            "start": "2026-11-10T10:00:00-06:00",
                            "end": "2026-11-10T10:30:00-06:00",
                        },
                        {
                            "itemId": 24501,
                            "start": "2026-11-10T10:00:00-06:00",
                            "end": "2026-11-10T10:30:00-06:00",
                        },
                        {
                            "itemId": 26810,
                            "start": "2026-11-10T09:00:00-06:00",
                            "end": "2026-11-10T09:30:00-06:00",
                        },
                    ]
                }
            ),
            rooms,
            checked_at=self.t2,
        )
        openings = diff_snapshots(prev, curr)
        # Room 26810 is newly added in cycle 2 -> must NOT emit; 24501 sorted before 24502
        self.assertEqual([o.room_id for o in openings], [24501, 24502])


class TestLiveSourceConfigValidation(unittest.TestCase):
    """Config defaults to live OFF and rejects invalid bounds."""

    def test_defaults_are_safe_and_live_off(self) -> None:
        cfg = LiveSourceConfig()
        self.assertFalse(cfg.enabled)
        self.assertFalse(cfg.library_approved)
        self.assertEqual(cfg.max_requests_per_minute, 20)
        self.assertEqual(cfg.allowed_hosts, ("libcal.utdallas.edu",))

    def test_rejects_invalid_config_values(self) -> None:
        bad_kwargs = [
            {"max_requests_per_minute": 21},
            {"max_requests_per_minute": 0},
            {"max_requests_per_minute": -1},
            {"max_requests_per_minute": True},
            {"timeout_seconds": 0},
            {"timeout_seconds": -1.0},
            {"max_response_bytes": 0},
            {"default_retry_after_seconds": 0},
            {"allowed_hosts": ()},
            {"slots_format": "booking"},
            {"expected_room_ids": (1, 1)},
            {"expected_room_ids": (True,)},
            {"grid_naive_local": "false"},
        ]
        for kwargs in bad_kwargs:
            with self.subTest(kwargs=kwargs):
                with self.assertRaises((ValidationError, ValueError, ScraperError)):
                    LiveSourceConfig(**kwargs)

    def test_grid_rejects_precreated_booking_data(self) -> None:
        rooms = parse_rooms_html(_load_fixture_text("public_rooms_page.html"))
        checked_at = datetime(2026, 11, 10, 16, 0, tzinfo=timezone.utc)
        for unexpected in ({"isPreCreatedBooking": True}, {"bookings": [{"id": 1}]}):
            with self.subTest(unexpected=unexpected):
                with self.assertRaises(ParseError):
                    parse_slots_json(
                        json.dumps({"slots": [], **unexpected}), rooms, checked_at=checked_at,
                        grid_response=True,
                    )


class TestParserModelAndDiffBoundaryRegressions(unittest.TestCase):
    """Boundary and invariant regression checks for domain models, parser, and snapshot differ."""

    def setUp(self) -> None:
        self.t1 = datetime(2026, 11, 10, 9, 55, 0, tzinfo=CST)
        self.t2 = datetime(2026, 11, 10, 9, 57, 0, tzinfo=CST)

    def test_models_invariants_bounds_surrogates_and_rate_limit_flag(self) -> None:
        err = RateLimitError("429", retry_after_seconds=12.5, is_upstream_429=True)
        self.assertTrue(err.is_upstream_429)
        self.assertEqual(err.retry_after_seconds, 12.5)
        with self.assertRaises(ValidationError):
            RateLimitError("bad", is_upstream_429=1)  # type: ignore[arg-type]
        with self.assertRaises(ValidationError):
            RateLimitError("bad", retry_after_seconds=-1.0)

        # LiveSourceConfig upper bounds and strict ASCII LDH hostnames
        for bad_cfg in (
            {"timeout_seconds": MAX_TIMEOUT_SECONDS + 1.0},
            {"max_response_bytes": MAX_RESPONSE_BYTES_LIMIT + 1},
            {"default_retry_after_seconds": MAX_DEFAULT_RETRY_AFTER_SECONDS + 1.0},
            {"allowed_hosts": ("libcal.utdallas.edu\u00a0",)},
            {"allowed_hosts": ("libcal;evil.edu",)},
            {"allowed_hosts": ("libcal.utdallas.edu\n",)},
            {"allowed_hosts": ("[::1]",)},
            {"allowed_hosts": ("bücher.example.edu",)},
            {"allowed_hosts": ("-bad.utdallas.edu",)},
        ):
            with self.subTest(bad_cfg=bad_cfg):
                with self.assertRaises(ValidationError):
                    LiveSourceConfig(**bad_cfg)  # type: ignore[arg-type]

        # Room: lone surrogates, control chars, and non-HTTPS / unsafe booking_url
        for bad_name in ("MC \ud800 Room", "MC \udfff Room", "MC\x00Room", "MC\nRoom", "MC\x7fRoom"):
            with self.subTest(bad_name=repr(bad_name)):
                with self.assertRaises(ValidationError):
                    Room(1, bad_name, 4, 3972, 6673, "https://libcal.utdallas.edu/space/1")
        for bad_url in (
            "http://libcal.utdallas.edu/space/1",
            "https://user:pass@libcal.utdallas.edu/space/1",
            "https://libcal.utdallas.edu/space/1?q=1",
            "https://libcal.utdallas.edu/space/1#frag",
            "https://[invalid/space/1",
        ):
            with self.subTest(bad_url=bad_url):
                with self.assertRaises(ValidationError):
                    Room(1, "MC 2.404", 4, 3972, 6673, bad_url)

        # Slot: raw_class_name <-> bookable consistency and https booking_url
        start = datetime(2026, 11, 10, 10, 0, tzinfo=CST)
        end = datetime(2026, 11, 10, 10, 30, tzinfo=CST)
        with self.assertRaises(ValidationError):
            Slot(
                1,
                "MC 2.404",
                4,
                start,
                end,
                True,
                self.t1,
                "https://libcal.utdallas.edu/space/1",
                raw_class_name="s-lc-eq-checkout",
            )
        with self.assertRaises(ValidationError):
            Slot(1, "MC\x002.404", 4, start, end, True, self.t1, "https://libcal.utdallas.edu/space/1")

        # AvailabilitySnapshot: every slot.room_id must exist in rooms
        room1 = Room(1, "MC 2.404", 4, 3972, 6673, "https://libcal.utdallas.edu/space/1")
        orphan_slot = Slot(2, "MC 2.405", 4, start, end, True, self.t1, "https://libcal.utdallas.edu/space/2")
        with self.assertRaises(ValidationError):
            AvailabilitySnapshot(checked_at=self.t1, rooms=(room1,), slots=(orphan_slot,))

        # SlotOpening: observed_at >= previous_checked_at and https booking_url
        with self.assertRaises(ValidationError):
            SlotOpening(
                1,
                "MC 2.404",
                4,
                start,
                end,
                "https://libcal.utdallas.edu/space/1",
                observed_at=self.t1,
                previous_checked_at=self.t2,
            )

        # ConfirmationResult invariant
        with self.assertRaises(ValidationError):
            ConfirmationResult(1, start, end, confirmed_bookable=True, status="missing")

    def test_custom_allowed_hosts_supported_in_parser(self) -> None:
        html = _wrap_script(
            'resources.push({eid: 700, lid: 10, gid: 20, capacity: 4, '
            'title: "Custom Host Room", url: "https://libcal.staging.utdallas.edu/space/700"});'
        )
        rooms = parse_rooms_html(
            html,
            base_url="https://libcal.staging.utdallas.edu",
            allowed_hosts=("libcal.staging.utdallas.edu",),
        )
        self.assertEqual(len(rooms), 1)
        self.assertEqual(rooms[0].booking_url, "https://libcal.staging.utdallas.edu/space/700")

        slots_json = json.dumps(
            {
                "slots": [
                    {
                        "itemId": 700,
                        "start": "2026-11-10T10:00:00-06:00",
                        "end": "2026-11-10T10:30:00-06:00",
                    }
                ]
            }
        )
        snap = parse_public_sample(
            html,
            slots_json,
            checked_at=self.t1,
            base_url="https://libcal.staging.utdallas.edu",
            allowed_hosts=("libcal.staging.utdallas.edu",),
        )
        self.assertEqual(snap.slots[0].booking_url, "https://libcal.staging.utdallas.edu/space/700")

    def test_malformed_ports_huge_ints_and_deep_nesting_fail_as_scraper_error(self) -> None:
        # Malformed ports raise ValidationError (never raw ValueError)
        for bad_url in (
            "https://libcal.utdallas.edu:bad/space/1",
            "https://libcal.utdallas.edu:99999/space/1",
            "https://[invalid/space/1",
        ):
            with self.subTest(bad_url=bad_url):
                with self.assertRaises(ValidationError):
                    parse_rooms_html(
                        _wrap_script(
                            'resources.push({eid: 1, lid: 1, gid: 1, capacity: 4, title: "R", url: "/space/1"});'
                        ),
                        base_url=bad_url,
                    )
                with self.assertRaises(ValidationError):
                    parse_rooms_html(
                        _wrap_script(
                            f'resources.push({{eid: 1, lid: 1, gid: 1, capacity: 4, title: "R", url: "{bad_url}"}});'
                        )
                    )

        # >4300-digit integer in JS and JSON raises ParseError (never raw ValueError)
        huge = "9" * 5000
        with self.assertRaises(ParseError):
            parse_rooms_html(
                _wrap_script(
                    f'resources.push({{eid: {huge}, lid: 1, gid: 1, capacity: 4, title: "R", url: "/space/1"}});'
                )
            )
        rooms = parse_rooms_html(_load_fixture_text("public_rooms_page.html"))
        with self.assertRaises(ParseError):
            parse_slots_json(f'{{"slots": [{{"itemId": {huge}}}]}}', rooms, checked_at=self.t1)

        # Deeply nested template literal & JSON raise ParseError (never raw RecursionError)
        deep_template = "`" + ("${`" * 120) + "x" + ("`}" * 120) + "`"
        with self.assertRaises(ParseError):
            parse_rooms_html(_wrap_script(f"var s = {deep_template};"))

        deep_json = ("[" * 1200) + ("]" * 1200)
        with self.assertRaises(ParseError):
            parse_slots_json(deep_json, rooms, checked_at=self.t1)

    def test_inert_html_containers_empty_src_duplicate_type_and_script_slash(self) -> None:
        real_script = (
            '<script>resources.push({eid: 24501, lid: 3972, gid: 6673, capacity: 6, '
            'title: "Real Room", url: "/space/24501"});</script>'
        )
        inert_tags = ("textarea", "title", "noscript", "template", "xmp", "iframe", "noembed", "noframes")
        decoy_blocks = []
        for idx, tag in enumerate(inert_tags, start=9001):
            decoy_blocks.append(
                f"<{tag}><script>"
                f'resources.push({{eid: {idx}, lid: 1, gid: 1, capacity: 4, title: "Inert {tag}", url: "/space/{idx}"}});'
                f"</script></{tag}>"
            )
        # Empty/whitespace src attribute MUST be skipped; duplicate type uses first-wins
        decoy_blocks.append(
            '<script src="">resources.push({eid: 9101, lid: 1, gid: 1, capacity: 4, title: "EmptySrc", url: "/space/9101"});</script>'
        )
        decoy_blocks.append(
            '<script src="   ">resources.push({eid: 9102, lid: 1, gid: 1, capacity: 4, title: "SpaceSrc", url: "/space/9102"});</script>'
        )
        decoy_blocks.append(
            '<script type="text/plain" type="text/javascript">'
            'resources.push({eid: 9103, lid: 1, gid: 1, capacity: 4, title: "FirstWinsSkip", url: "/space/9103"});'
            "</script>"
        )
        # Sticky <plaintext> at end swallows everything after it
        plaintext_tail = (
            "<plaintext><script>"
            'resources.push({eid: 9199, lid: 1, gid: 1, capacity: 4, title: "Plaintext", url: "/space/9199"});'
            "</script>"
        )

        html = "<!DOCTYPE html><html><body>" + "".join(decoy_blocks) + real_script + plaintext_tail + "</body></html>"
        rooms = parse_rooms_html(html)
        self.assertEqual([r.room_id for r in rooms], [24501])

        # First-wins valid type="text/javascript" followed by duplicate type="text/plain" IS parsed
        html_first_valid = (
            '<html><body><script type="text/javascript" type="text/plain">'
            'resources.push({eid: 24502, lid: 3972, gid: 6673, capacity: 4, title: "FirstValid", url: "/space/24502"});'
            "</script></body></html>"
        )
        self.assertEqual([r.room_id for r in parse_rooms_html(html_first_valid)], [24502])

        # HTML5 <script/> is NOT self-closing -> fails closed as unterminated script
        with self.assertRaises(ParseError):
            parse_rooms_html("<html><body><script/><div>trailing</div></body></html>")

    def test_js_scanner_minified_member_division_trailing_dot_regex_and_line_terminators(self) -> None:
        js = (
            'var badOuter = "\\07 \\ud800";\n'
            "var r1 = obj.in / 2;\n"
            'resources.push({eid: 101, lid: 3972, gid: 6673, capacity: 4, title: "After Member Div", url: "/space/101"});\n'
            "var r2 = x / 3;\n"
            "var num = 1.\n"
            'resources.push({eid: 102, lid: 3972, gid: 6673, capacity: 4, title: "After Trailing Dot", url: "/space/102"});\n'
            'if (cond) /not"a"string/g;\n'
            '{ doWork(); } /block"regex/i;\n'
            'function f() { return\n/asi"regex/; }\n'
            'var tpl = `${/tpl"regex/.test("x")}`;\n'
            "i++\n/postinc\"regex/;\n"
            '// comment with line sep\u2028resources.push({eid: 103, lid: 3972, gid: 6673, capacity: 4, title: "Line\\\u2029Sep", url: "/space/103"});\n'
        )
        rooms = parse_rooms_html(_wrap_script(js))
        self.assertEqual([r.room_id for r in rooms], [101, 102, 103])
        self.assertEqual(rooms[2].name, "LineSep")

        # Lone surrogates and control chars INSIDE resources.push(...) still fail closed
        for bad_title in ('"Bad \\u{D800}"', '"Bad \ud800"', '"Bad\\x00Null"'):
            with self.subTest(bad_title=bad_title):
                with self.assertRaises((ParseError, ValidationError)):
                    parse_rooms_html(
                        _wrap_script(
                            f'resources.push({{eid: 201, lid: 1, gid: 1, capacity: 4, title: {bad_title}, url: "/space/201"}});'
                        )
                    )

    def test_slots_empty_rooms_inactive_room_lowercase_z_and_diff_guards(self) -> None:
        # Empty rooms sequence rejected
        with self.assertRaises(ValidationError):
            parse_slots_json('{"slots": []}', (), checked_at=self.t1)

        # Inactive room is never bookable and never emits an opening
        html_inactive = _wrap_script(
            'resources.push({eid: 301, lid: 3972, gid: 6673, capacity: 4, '
            'title: "Closed Room", url: "/space/301", active: false});'
        )
        inactive_rooms = parse_rooms_html(html_inactive)
        self.assertFalse(inactive_rooms[0].active)

        snap_inactive = parse_slots_json(
            json.dumps(
                {
                    "slots": [
                        {
                            "itemId": 301,
                            "start": "2026-11-10T16:00:00z",
                            "end": "2026-11-10T16:30:00z",
                        }
                    ]
                }
            ),
            inactive_rooms,
            checked_at=self.t2,
        )
        self.assertEqual(snap_inactive.slots[0].start, datetime(2026, 11, 10, 16, 0, tzinfo=timezone.utc))
        self.assertFalse(snap_inactive.slots[0].bookable)

        # Even if a snapshot manually had an inactive room with a free slot, diff suppresses openings
        active_room = Room(301, "Closed Room", 4, 3972, 6673, "https://libcal.utdallas.edu/space/301", active=True)
        inactive_room = Room(301, "Closed Room", 4, 3972, 6673, "https://libcal.utdallas.edu/space/301", active=False)
        s_start = datetime(2026, 11, 10, 10, 0, tzinfo=CST)
        s_end = datetime(2026, 11, 10, 10, 30, tzinfo=CST)
        prev_snap = AvailabilitySnapshot(
            checked_at=self.t1,
            rooms=(active_room,),
            slots=(Slot(301, active_room.name, 4, s_start, s_end, False, self.t1, active_room.booking_url, "s-lc-eq-checkout"),),
        )
        curr_snap_inactive = AvailabilitySnapshot(
            checked_at=self.t2,
            rooms=(inactive_room,),
            slots=(Slot(301, inactive_room.name, 4, s_start, s_end, True, self.t2, inactive_room.booking_url),),
        )
        self.assertEqual(diff_snapshots(prev_snap, curr_snap_inactive), ())

        # Non-ASCII digits in ISO timestamps rejected
        with self.assertRaises(ValidationError):
            parse_slots_json(
                json.dumps(
                    {
                        "slots": [
                            {
                                "itemId": 301,
                                "start": "\u0662\u0660\u0662\u0666-11-10T10:00:00-06:00",
                                "end": "2026-11-10T10:30:00-06:00",
                            }
                        ]
                    }
                ),
                (active_room,),
                checked_at=self.t1,
            )

        # diff_snapshots validates types BEFORE None short-circuit and rejects regressive checked_at
        with self.assertRaises(ValidationError):
            diff_snapshots("bad", None)  # type: ignore[arg-type]
        with self.assertRaises(ValidationError):
            diff_snapshots(None, "bad")  # type: ignore[arg-type]
        with self.assertRaises(ValidationError):
            diff_snapshots(curr_snap_inactive, prev_snap)


if __name__ == "__main__":
    unittest.main()
